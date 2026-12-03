"""用假 SDK 验证 openai 官方 SDK 接入：不打真网。"""
from __future__ import annotations

import re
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
from app.client import ApiError, ChatOptions, OpenAIClient  # noqa: E402
from app.pipeline import DEFAULT_OPTIONS  # noqa: E402
from app.settings import Endpoint  # noqa: E402


def make_endpoint(api_key: str = "unit-key") -> Endpoint:
    return Endpoint(
        base_url="https://unit.invalid/v1",
        model_name="unit-model",
        api_key=api_key,
        api_key_env=None,
    )


class FakeSDK:
    def __init__(self, chat_impl=None, transcribe_impl=None):
        self.chat_kwargs: list[dict] = []
        self.transcribe_kwargs: list[dict] = []
        self.timeouts: list[float | None] = []
        self.chat_impl = chat_impl
        self.transcribe_impl = transcribe_impl
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat_create))
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self._transcribe_create))

    def with_options(self, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        return self

    def _chat_create(self, **kwargs):
        self.chat_kwargs.append(kwargs)
        if self.chat_impl:
            return self.chat_impl(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))])

    def _transcribe_create(self, **kwargs):
        self.transcribe_kwargs.append(kwargs)
        if self.transcribe_impl:
            return self.transcribe_impl(kwargs)
        return SimpleNamespace(text="转写文本")


@contextmanager
def fake_openai(factory):
    original = app_client.OpenAI
    app_client.OpenAI = factory
    try:
        yield
    finally:
        app_client.OpenAI = original


def test_sdk_constructor_receives_endpoint_values() -> None:
    captured: dict = {}

    def factory(**kwargs):
        captured.update(kwargs)
        return FakeSDK()

    with fake_openai(factory):
        OpenAIClient(make_endpoint(), timeout=7.5)

    assert captured["base_url"] == "https://unit.invalid/v1"
    assert captured["api_key"] == "unit-key"
    assert captured["timeout"] == 7.5
    assert captured["max_retries"] == 0


def test_chat_json_passes_model_format_and_options() -> None:
    sdk = FakeSDK()
    with fake_openai(lambda **_: sdk):
        client = OpenAIClient(make_endpoint())
        data = client.chat_json("sys", "user", ChatOptions(temperature=0.7, max_tokens=321, max_retries=0))

    assert data == {"ok": True}
    kwargs = sdk.chat_kwargs[0]
    assert kwargs["model"] == "unit-model"
    assert kwargs["response_format"] == {"type": "json_object"}
    assert kwargs["temperature"] == 0.7
    assert kwargs["max_tokens"] == 321


def test_api_status_error_maps_to_api_error() -> None:
    request = httpx.Request("POST", "https://unit.invalid/v1/chat/completions")
    response = httpx.Response(503, request=request)
    error = openai.APIStatusError("boom", response=response, body="oops")

    def boom(_):
        raise error

    with fake_openai(lambda **_: FakeSDK(chat_impl=boom)):
        try:
            OpenAIClient(make_endpoint()).chat([{"role": "user", "content": "hi"}])
        except ApiError as exc:
            assert exc.status == 503
            assert "oops" in exc.body
        else:
            raise AssertionError("APIStatusError 应映射为 ApiError")


def test_api_connection_error_maps_to_api_error_zero() -> None:
    request = httpx.Request("POST", "https://unit.invalid/v1/chat/completions")
    error = openai.APIConnectionError(message="down", request=request)

    def boom(_):
        raise error

    with fake_openai(lambda **_: FakeSDK(chat_impl=boom)):
        try:
            OpenAIClient(make_endpoint()).chat([{"role": "user", "content": "hi"}])
        except ApiError as exc:
            assert exc.status == 0
            assert "down" in exc.body
        else:
            raise AssertionError("APIConnectionError 应映射为 ApiError")


def test_transcribe_passes_file_object_and_language() -> None:
    sdk = FakeSDK()
    with fake_openai(lambda **_: sdk):
        client = OpenAIClient(make_endpoint())
        with tempfile.TemporaryDirectory() as directory:
            wav = Path(directory) / "chunk.wav"
            wav.write_bytes(b"RIFF")
            text = client.transcribe_chunk(wav)

    assert text == "转写文本"
    kwargs = sdk.transcribe_kwargs[0]
    assert kwargs["model"] == "unit-model"
    assert kwargs["language"] == "zh"
    assert hasattr(kwargs["file"], "read")
    assert "prompt" not in kwargs

    with fake_openai(lambda **_: sdk):
        client = OpenAIClient(make_endpoint())
        with tempfile.TemporaryDirectory() as directory:
            wav = Path(directory) / "chunk2.wav"
            wav.write_bytes(b"RIFF")
            client.transcribe_chunk(wav, prompt="顶点式 对称轴")
    assert sdk.transcribe_kwargs[1]["prompt"] == "顶点式 对称轴"


def test_timeout_overrides_by_purpose() -> None:
    sdk = FakeSDK()
    with fake_openai(lambda **_: sdk):
        client = OpenAIClient(make_endpoint())
        for purpose in ("recon", "rag", "cards"):
            client.chat([{"role": "user", "content": "hi"}], DEFAULT_OPTIONS[purpose])

    assert DEFAULT_OPTIONS["recon"].timeout_sec == 20.0
    assert DEFAULT_OPTIONS["rag"].timeout_sec == 20.0
    assert DEFAULT_OPTIONS["cards"].timeout_sec == 120.0
    assert sdk.timeouts == [20.0, 20.0, 120.0]


def test_openai_import_only_in_client() -> None:
    pattern = re.compile(r"^\s*(?:from\s+openai\b|import\s+openai\b)", re.M)
    hits = []
    for path in sorted((ROOT / "app").glob("*.py")):
        count = len(pattern.findall(path.read_text(encoding="utf-8")))
        if count:
            hits.append((path.name, count))
    assert hits == [("client.py", 1)], f"openai import 位置异常: {hits}"


def test_response_format_is_dropped_when_server_rejects_it() -> None:
    """服务端不认 response_format 时，自动剔除该参数重发一次。"""
    sdk = FakeSDK()

    def chat_impl(kwargs):
        if "response_format" in kwargs:
            request = httpx.Request("POST", "https://unit.invalid/v1/chat/completions")
            response = httpx.Response(400, request=request, json={"error": "unknown field"})
            raise openai.APIStatusError("unknown field response_format", response=response, body={"error": "unknown"})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"a": 1}'))])

    sdk.chat_impl = chat_impl
    with fake_openai(lambda **kwargs: sdk):
        client = OpenAIClient(make_endpoint())
        result = client.chat_json("sys", "user")

    assert result == {"a": 1}
    assert len(sdk.chat_kwargs) == 2, "应恰好重发一次"
    assert "response_format" in sdk.chat_kwargs[0]
    assert "response_format" not in sdk.chat_kwargs[1]


def test_response_format_degrade_only_once() -> None:
    """降级后仍失败，必须抛 ApiError，不许无限重试。"""
    sdk = FakeSDK()

    def chat_impl(kwargs):
        request = httpx.Request("POST", "https://unit.invalid/v1/chat/completions")
        response = httpx.Response(400, request=request, json={"error": "bad"})
        raise openai.APIStatusError("bad request", response=response, body={"error": "bad"})

    sdk.chat_impl = chat_impl
    with fake_openai(lambda **kwargs: sdk):
        client = OpenAIClient(make_endpoint())
        try:
            client.chat_json("sys", "user")
        except ApiError as exc:
            assert exc.status == 400
        else:
            raise AssertionError("应抛 ApiError")

    assert len(sdk.chat_kwargs) == 2, "两次尝试后停止"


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