"""模型设置 API、热更新客户端与外置预设单元测试（不打真网）。"""
from __future__ import annotations

import ast
import json
import sys
import tempfile
import traceback
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import client as app_client  # noqa: E402
from app.asr import Segment  # noqa: E402
from app.client import ChatOptions, OpenAIClient  # noqa: E402
from app.metrics import MetricsRecorder  # noqa: E402
from app.settings import (  # noqa: E402
    Endpoint,
    Settings,
    apply_user_overrides,
    load_asr_presets,
    load_presets,
    load_settings,
    load_user_overrides,
    mask_api_key,
    save_user_overrides,
)
from app.store import LessonStore  # noqa: E402
from app.web import (  # noqa: E402
    DetectLocalRequest,
    LessonManager,
    TestSettingsRequest,
    UpdateSettingsRequest,
    _is_local_endpoint,
    create_app,
)


def _route_map(app) -> dict[tuple[str, str], object]:
    mapping: dict[tuple[str, str], object] = {}
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        endpoint = getattr(route, "endpoint", None)
        if methods and path and endpoint:
            for method in methods:
                mapping[(method, path)] = endpoint
    return mapping


class _ProbeFakeSDK:
    def __init__(self, *, models=None, chat_error=None, models_error=None) -> None:
        self._models = list(models or [])
        self._chat_error = chat_error
        self._models_error = models_error
        self.chat_calls: list[dict] = []
        self.list_calls: int = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat_create))
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=lambda **_: SimpleNamespace(text="")))
        self.models = SimpleNamespace(list=self._models_list)

    def with_options(self, **_kwargs):
        return self

    def _chat_create(self, **kwargs):
        self.chat_calls.append(kwargs)
        if self._chat_error is not None:
            raise self._chat_error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    def _models_list(self):
        self.list_calls += 1
        if self._models_error is not None:
            raise self._models_error
        return SimpleNamespace(data=[SimpleNamespace(id=m) for m in self._models])


@contextmanager
def _fake_openai(factory):
    orig = app_client.OpenAI
    app_client.OpenAI = factory
    try:
        yield
    finally:
        app_client.OpenAI = orig


def test_presets_and_no_hardcoded_vendor_in_app() -> None:
    presets = load_presets()
    assert len(presets) >= 5, f"期望至少 5 个预设，实际 {len(presets)}"
    assert presets[0]["id"] == "deepseek"
    local_presets = [p for p in presets if p.get("local") is True]
    assert len(local_presets) == 1 and local_presets[0]["requires_key"] is False
    assert any(p.get("id") == "custom" for p in presets)

    forbidden = ("dashscope", "deepseek", "bigmodel", "siliconflow", "127.0.0.1", "localhost", "qwen-")
    for py_path in sorted((ROOT / "app").glob("*.py")):
        if py_path.name == "prompts.py":
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=py_path.name)
        for idx, node in enumerate(tree.body):
            # 允许保留原有模块头 docstring 说明，其余代码字符串字面量严禁含硬编码厂商/地址/模型名
            if idx == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                continue
            for child in ast.walk(node):
                if isinstance(child, ast.Constant) and isinstance(child.value, str):
                    lowered = child.value.lower()
                    hits = [w for w in forbidden if w in lowered]
                    assert not hits, f"{py_path.name} 代码字面量出现硬编码词 {hits}: {child.value!r}"


def test_user_overrides_roundtrip_and_masking() -> None:
    assert mask_api_key("") == ""
    assert mask_api_key("EMPTY") == "EMPTY"
    assert mask_api_key("short") == "****"
    assert mask_api_key("sk-1234567890abcd") == "sk-1...abcd"

    base = load_settings("mixed")
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = Path(tmp) / "nested" / "user_settings.json"
        assert load_user_overrides(cfg_path) is None
        save_user_overrides(
            cfg_path,
            {
                "preset": "deepseek",
                "llm": {
                    "base_url": "https://api.deepseek.com/v1/",
                    "model_name": "deepseek-chat",
                    "api_key": "sk-test-1234567890",
                },
            },
        )
        loaded = load_user_overrides(cfg_path)
        assert loaded is not None
        merged = apply_user_overrides(base, loaded)
        assert merged.llm.base_url == "https://api.deepseek.com/v1"
        assert merged.llm.model_name == "deepseek-chat"
        assert merged.llm.api_key == "sk-test-1234567890"
        assert merged.asr == base.asr


def test_client_reconfigure_list_models_and_probe() -> None:
    created_sdks: list[tuple[dict, _ProbeFakeSDK]] = []

    def factory(**kwargs):
        sdk = _ProbeFakeSDK(models=["qwen2.5:7b-instruct", "llama3.1:8b"])
        created_sdks.append((kwargs, sdk))
        return sdk

    with _fake_openai(factory):
        client = OpenAIClient(Endpoint("https://old.invalid/v1", "old-model", "", "TEST_KEY"))
        client.reconfigure(Endpoint("https://new.invalid/v1", "new-model", "sk-new-9999", None))
        assert created_sdks[1][0]["base_url"] == "https://new.invalid/v1"
        assert created_sdks[1][0]["api_key"] == "sk-new-9999"

        models = client.list_models(timeout_sec=2.0)
        assert models == ["qwen2.5:7b-instruct", "llama3.1:8b"]

        probe = client.probe_connection(timeout_sec=5.0)
        assert probe["ok"] is True
        assert probe["model"] == "new-model"
        assert created_sdks[1][1].chat_calls[0]["model"] == "new-model"


def test_web_settings_api_redaction_hot_reload_and_degraded_recovery() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = LessonStore(tmp_path / "settings.db")
        user_cfg = tmp_path / "user_settings.json"
        settings = Settings(
            profile="mixed",
            llm=Endpoint("https://api.deepseek.com/v1", "deepseek-chat", "", "DASHSCOPE_API_KEY"),
            asr=Endpoint("http://127.0.0.1:8000/v1", "paraformer-zh", "EMPTY", None),
        )

        class _FakeService:
            def __init__(self, llm_client, asr_client) -> None:
                self._llm = llm_client
                self._asr = asr_client
                self.metrics = MetricsRecorder()

            def start(self) -> None:
                return None

            def stop(self, timeout=None, *, flush: bool = False) -> None:
                return None

            def segments(self) -> list[Segment]:
                return []

            def asr_stats(self):
                from app.asr import ASRStats

                return ASRStats()

            def healthz(self) -> dict:
                degraded = not self._llm.endpoint.has_key
                return {
                    "degraded": degraded,
                    "reason": "LLM 缺少访问凭据" if degraded else None,
                    "threads": {"capture": True},
                    "watermark": 0,
                    "queued_views": 0,
                    "warmup_state": "ready",
                    "warmup_warning": None,
                }

        def sdk_factory(**kwargs):
            url = kwargs.get("base_url", "")
            if "11434" in url:
                return _ProbeFakeSDK(models=["qwen2.5:7b-instruct", "gemma2:9b"])
            if "bad.invalid" in url:
                req = httpx.Request("POST", url)
                return _ProbeFakeSDK(chat_error=openai.APIConnectionError(message="unreachable", request=req))
            return _ProbeFakeSDK(models=["deepseek-chat"])

        with _fake_openai(sdk_factory):
            manager = LessonManager(
                settings,
                store,
                service_factory=lambda _s, **kw: _FakeService(kw["llm_client"], kw["asr_client"]),
                user_config_path=user_cfg,
                current_preset="deepseek",
            )
            app = create_app(settings, manager=manager)
            routes = _route_map(app)

            manager.start_lesson("导数测试课")
            initial_health = routes[("GET", "/healthz")]()
            assert initial_health["degraded"] is True
            assert initial_health["llm_has_key"] is False

            initial_view = routes[("GET", "/api/settings")]()
            assert initial_view["llm"]["has_key"] is False
            assert "api_key" not in initial_view["llm"]
            assert initial_view["presets"][0]["id"] == "deepseek"

            # 无效 URL 返回 400
            try:
                routes[("PUT", "/api/settings")](
                    UpdateSettingsRequest(
                        preset="custom",
                        base_url="ftp://invalid.example.com",
                        model_name="m",
                        api_key="sk-abc123456789",
                    )
                )
            except Exception as exc:  # noqa: BLE001
                assert getattr(exc, "status_code", None) == 400
            else:
                raise AssertionError("非法 URL 应抛 400")

            # 保存新 API Key → 脱敏回显、持久化、客户端热更新、healthz 实时恢复
            saved = routes[("PUT", "/api/settings")](
                UpdateSettingsRequest(
                    preset="deepseek",
                    base_url="https://api.deepseek.com/v1/",
                    model_name="deepseek-chat",
                    api_key="sk-live-secret-9876",
                    keep_existing_key=True,
                )
            )
            assert saved["ok"] is True
            llm_view = saved["settings"]["llm"]
            assert llm_view["has_key"] is True
            assert llm_view["api_key_masked"] == "sk-l...9876"
            assert "sk-live-secret-9876" not in json.dumps(saved, ensure_ascii=False)
            assert user_cfg.exists()

            recovered_health = routes[("GET", "/healthz")]()
            assert recovered_health["degraded"] is False
            assert recovered_health["llm_has_key"] is True
            assert recovered_health["llm_model"] == "deepseek-chat"

            # 留空 api_key 且 keep_existing_key=True 应保留旧密钥
            kept = routes[("PUT", "/api/settings")](
                UpdateSettingsRequest(
                    preset="deepseek",
                    base_url="https://api.deepseek.com/v1",
                    model_name="deepseek-reasoner",
                    api_key=None,
                    keep_existing_key=True,
                )
            )
            assert kept["settings"]["llm"]["api_key_masked"] == "sk-l...9876"

            # 测试连接成功 & 失败场景
            ok_test = routes[("POST", "/api/settings/test")](
                TestSettingsRequest(
                    preset="deepseek",
                    base_url="https://api.deepseek.com/v1",
                    model_name="deepseek-chat",
                    api_key=None,
                    keep_existing_key=True,
                )
            )
            assert ok_test["ok"] is True and ok_test["model"] == "deepseek-chat"

            bad_test = routes[("POST", "/api/settings/test")](
                TestSettingsRequest(
                    preset="custom",
                    base_url="https://bad.invalid/v1",
                    model_name="m",
                    api_key="sk-tmp-00001111",
                    keep_existing_key=False,
                )
            )
            assert bad_test["ok"] is False
            assert "sk-tmp-00001111" not in json.dumps(bad_test, ensure_ascii=False)

            # 本机模型探测
            detected = routes[("POST", "/api/settings/detect-local")](DetectLocalRequest())
            assert detected["ok"] is True
            assert detected["recommended"] == "qwen2.5:7b-instruct"


def test_local_endpoint_probe_uses_extended_timeout_and_clear_message() -> None:
    assert _is_local_endpoint(Endpoint("http://127.0.0.1:11434/v1", "qwen2.5:7b-instruct", "EMPTY", None), "ollama") is True
    assert _is_local_endpoint(Endpoint("http://127.0.0.1:8000/v1", "custom-local", "EMPTY", None), "custom") is True
    assert _is_local_endpoint(Endpoint("http://[::1]:11434/v1", "m", "EMPTY", None), "") is True
    assert _is_local_endpoint(Endpoint("https://api.deepseek.com/v1", "deepseek-chat", "sk-123", None), "deepseek") is False

    observed_timeouts: list[tuple[str, float | None]] = []

    class _TimeoutRecordingSDK(_ProbeFakeSDK):
        def __init__(self, base_url: str, **kwargs) -> None:
            super().__init__(**kwargs)
            self._base_url = base_url

        def with_options(self, **kwargs):
            if "timeout" in kwargs:
                observed_timeouts.append((self._base_url, kwargs["timeout"]))
            return self

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = LessonStore(tmp_path / "timeout.db")
        settings = Settings(
            profile="mixed",
            llm=Endpoint("http://127.0.0.1:11434/v1", "qwen2.5:7b-instruct", "EMPTY", None),
            asr=Endpoint("http://127.0.0.1:8000/v1", "paraformer-zh", "EMPTY", None),
        )

        def sdk_factory(**kwargs):
            url = kwargs.get("base_url", "")
            req = httpx.Request("POST", url)
            if "timeout.local" in url or "11434" in url:
                return _TimeoutRecordingSDK(url, chat_error=openai.APITimeoutError(request=req))
            return _TimeoutRecordingSDK(url, chat_error=openai.APITimeoutError(request=req))

        with _fake_openai(sdk_factory):
            manager = LessonManager(settings, store, user_config_path=tmp_path / "u.json")
            res_local = manager.test_llm_settings(
                TestSettingsRequest(
                    preset="ollama",
                    base_url="http://127.0.0.1:11434/v1",
                    model_name="qwen2.5:7b-instruct",
                    api_key="EMPTY",
                    keep_existing_key=False,
                )
            )
            assert res_local["ok"] is False
            assert "冷加载超时" in res_local["message"] and "60s" in res_local["message"]
            assert any(url.startswith("http://127.0.0.1:11434") and to == 60.0 for url, to in observed_timeouts)

            res_cloud = manager.test_llm_settings(
                TestSettingsRequest(
                    preset="custom",
                    base_url="https://cloud.timeout.invalid/v1",
                    model_name="m",
                    api_key="sk-test-1234",
                    keep_existing_key=False,
                )
            )
            assert res_cloud["ok"] is False
            assert "请求超时" in res_cloud["message"]
            assert any("cloud.timeout.invalid" in url and to == 15.0 for url, to in observed_timeouts)


def test_asr_preset_switching_persists_and_restores_local_endpoint() -> None:
    asr_presets = load_asr_presets()
    assert len(asr_presets) >= 3
    assert asr_presets[0]["local"] is True and asr_presets[0]["requires_key"] is False
    assert any(p.get("id") == "siliconflow_sensevoice" for p in asr_presets)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = LessonStore(tmp_path / "asr_switch.db")
        user_cfg = tmp_path / "user_settings.json"
        local_asr = Endpoint("http://127.0.0.1:18000/v1", "paraformer-zh", "EMPTY", None)
        settings = Settings(
            profile="mixed",
            llm=Endpoint("https://api.deepseek.com/v1", "deepseek-chat", "sk-llm-12345678", None),
            asr=local_asr,
        )

        with _fake_openai(lambda **_: _ProbeFakeSDK(models=["deepseek-chat"])):
            manager = LessonManager(settings, store, user_config_path=user_cfg, default_asr=local_asr)
            routes = _route_map(create_app(settings, manager=manager))
            view0 = routes[("GET", "/api/settings")]()
            assert view0["current_asr_preset"] == "local_funasr"
            assert view0["asr"]["is_local"] is True

            # 切换为云端高精度语音识别
            saved_cloud = routes[("PUT", "/api/settings")](
                UpdateSettingsRequest(
                    preset="deepseek",
                    base_url="https://api.deepseek.com/v1",
                    model_name="deepseek-chat",
                    api_key=None,
                    keep_existing_key=True,
                    asr_preset="siliconflow_sensevoice",
                    asr_base_url="https://api.siliconflow.cn/v1",
                    asr_model_name="FunAudioLLM/SenseVoiceSmall",
                    asr_api_key="sk-asr-secret-9999",
                    asr_keep_existing_key=False,
                )
            )
            assert saved_cloud["ok"] is True
            asr_view = saved_cloud["settings"]["asr"]
            assert asr_view["is_local"] is False
            assert asr_view["model_name"] == "FunAudioLLM/SenseVoiceSmall"
            assert asr_view["api_key_masked"] == "sk-a...9999"
            assert "sk-asr-secret-9999" not in json.dumps(saved_cloud, ensure_ascii=False)
            assert manager._asr_client.endpoint.base_url == "https://api.siliconflow.cn/v1"

            # 重启后加载覆盖配置应自动继承云端 ASR，切回本机内置预设时恢复原动态本地端口
            reloaded = apply_user_overrides(settings, load_user_overrides(user_cfg))
            assert reloaded.asr.base_url == "https://api.siliconflow.cn/v1"
            assert reloaded.asr.model_name == "FunAudioLLM/SenseVoiceSmall"

            restored = routes[("PUT", "/api/settings")](
                UpdateSettingsRequest(
                    preset="deepseek",
                    base_url="https://api.deepseek.com/v1",
                    model_name="deepseek-chat",
                    api_key=None,
                    keep_existing_key=True,
                    asr_preset="local_funasr",
                )
            )
            assert restored["settings"]["asr"]["is_local"] is True
            assert manager._asr_client.endpoint.base_url == "http://127.0.0.1:18000/v1"
            assert routes[("GET", "/healthz")]()["asr_model"] == "paraformer-zh"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failures = 0
    for name, fn in tests:
        try:
            fn()
        except Exception:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            print(f"ok   {name}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
