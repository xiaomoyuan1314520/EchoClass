"""FastAPI 网关与课程生命周期单元测试（不启动 socketpair/TestClient，兼容 Windows 沙箱）。"""
from __future__ import annotations

import json
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import validators  # noqa: E402
from app.asr import ASRStats, Segment  # noqa: E402
from app.client import DegradedMode  # noqa: E402
from app.metrics import MetricsRecorder  # noqa: E402
from app.settings import Endpoint, Settings  # noqa: E402
from app.store import LessonStore  # noqa: E402
from app.web import (  # noqa: E402
    AskQuestionRequest,
    CreateLessonRequest,
    LessonManager,
    SuggestGlossaryRequest,
    create_app,
    parse_glossary,
)

FIX = ROOT / "tests" / "fixtures"


def _make_settings(*, llm_key: str = "unit-key", asr_key: str = "unit-key") -> Settings:
    return Settings(
        profile="test",
        llm=Endpoint("https://unit.invalid/v1", "unit-llm", llm_key, None if llm_key else "ECHOCLASS_TEST_LLM_KEY"),
        asr=Endpoint("https://unit.invalid/v1", "unit-asr", asr_key, None if asr_key else "ECHOCLASS_TEST_ASR_KEY"),
    )


class _FakeLLMClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        self.calls.append(user_content)
        if "QUESTION:" in user_content:
            return {
                "schema_version": "1.0",
                "status": "answered",
                "answer_type": "definition",
                "answer": "二次函数顶点式可以写成 y=a(x-h)^2+k，它的顶点坐标可以直接从式子里的 (h, k) 读出来。",
                "citations": [
                    {
                        "slice_id": "S1",
                        "start_ts": 0.0,
                        "end_ts": 5.0,
                        "time_label": "00:00:00~00:00:05",
                        "quote": "今天来看二次函数顶点式",
                        "relation": "direct",
                    }
                ],
                "missing": None,
                "conflict": False,
                "followups": ["系数 a 如何影响开口方向？"],
            }
        # cards 单条目或批量返回
        if "kp_01" in user_content:
            return {
                "schema_version": "1.0",
                "card_count": 1,
                "cards": [
                    {
                        "id": "c01",
                        "type": "definition",
                        "front": "二次函数顶点式的标准表达式是什么？",
                        "back": "顶点式表达式为 y=a(x-h)^2+k，顶点坐标是 (h,k)。",
                        "difficulty": "easy",
                        "note_ref": "kp_01",
                        "evidence": "二次函数顶点式能直接读出顶点",
                        "start_ts": 0.0,
                        "end_ts": 10.0,
                    }
                ],
                "coverage": {
                    "sufficient": False,
                    "covered_refs": ["kp_01"],
                    "uncovered_refs": [],
                    "shortfall_reason": "测试仅有 1 条笔记",
                },
            }
        return json.loads((FIX / "notes_a.output.json").read_text(encoding="utf-8-sig"))


class _FakeService:
    def __init__(self, push_callback) -> None:
        self.push_callback = push_callback
        self.started = False
        self.stopped_flush = None
        self.reconnected = False
        self.pcm_frames: list[bytes] = []
        self.metrics = MetricsRecorder()
        self._segments = [
            Segment(seq=1, chunk_id="c0001", start_ts=0.0, end_ts=5.0, speaker="", text="今天来看二次函数顶点式", fingerprint="今天来看二次函数顶点式", raw_text="今天来看二次函数顶点是")
        ]

    def start(self) -> None:
        self.started = True

    def stop(self, timeout=None, *, flush: bool = False) -> None:
        self.stopped_flush = flush

    def feed_pcm(self, frame: bytes) -> None:
        self.pcm_frames.append(frame)

    def reconnect_audio(self) -> None:
        self.reconnected = True

    def segments(self) -> list[Segment]:
        return list(self._segments)

    def asr_stats(self) -> ASRStats:
        return ASRStats(received=1, emitted=1)

    def healthz(self) -> dict:
        return {"degraded": False, "reason": None, "threads": {"capture": True}, "watermark": 1, "queued_views": 0, "warmup_state": "ready", "warmup_warning": None}

    def emit_sample_window(self) -> None:
        self.push_callback({
            "window_start": 0.0,
            "window_end": 10.0,
            "seq_range": [1, 1],
            "data": {
                "schema_version": "1.0",
                "window_start_ts": 0.0,
                "window_end_ts": 10.0,
                "coverage": "full",
                "key_points": [
                    {
                        "id": "kp_01",
                        "text": "二次函数顶点式能直接读出顶点",
                        "evidence": "二次函数顶点式能直接读出顶点",
                        "keywords": ["二次函数", "顶点式"],
                        "start_ts": 0.0,
                        "end_ts": 10.0,
                    }
                ],
                "definitions": [],
                "emphasis": [],
                "todos": [],
                "prequestion": [],
            },
            "banners": [],
        })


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


def test_static_web_dir_mounts_index_and_worklet() -> None:
    web_dir = ROOT / "web"
    assert (web_dir / "index.html").exists()
    assert (web_dir / "audio-processor.js").exists()
    assert (web_dir / "styles.css").exists()
    assert (web_dir / "app.js").exists()

    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "static.db")
        manager = LessonManager(_make_settings(), store)
        app = create_app(_make_settings(), static_dir=web_dir, manager=manager)
        routes = _route_map(app)
        resp = routes[("GET", "/")]()
        assert Path(resp.path) == web_dir / "index.html"


def test_parse_glossary_variants() -> None:
    assert parse_glossary("二次函数|顶点式\n对称轴，开口方向,二次函数") == [
        "二次函数", "顶点式", "对称轴", "开口方向"
    ]
    assert parse_glossary([" a ", "b", "a"]) == ["a", "b"]


def test_lesson_lifecycle_ask_cards_and_anki_download() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "test.db")
        created_services: list[_FakeService] = []

        def factory(_settings, **kwargs):
            svc = _FakeService(kwargs["push_callback"])
            created_services.append(svc)
            return svc

        manager = LessonManager(
            _make_settings(),
            store,
            llm_client=_FakeLLMClient(),
            asr_client=_FakeLLMClient(),
            service_factory=factory,
        )
        app = create_app(_make_settings(), manager=manager)
        routes = _route_map(app)

        events: list[dict] = []
        created = routes[("POST", "/api/lessons")](
            CreateLessonRequest(title="函数课", glossary="顶点式|对称轴", enable_correction=True)
        )
        lid = created["lesson"]["lesson_id"]
        unsub = manager.subscribe(lid, events.append)
        try:
            svc = created_services[0]
            assert svc.started is True
            assert manager.feed_pcm(lid, b"\x01\x02" * 100) is True
            assert manager.reconnect_audio(lid) is True
            assert svc.reconnected is True

            svc.emit_sample_window()
            assert len(events) == 1 and events[0]["type"] == "window"

            stopped = routes[("POST", "/api/lessons/{lesson_id}/stop")](lid)
            assert stopped["lesson"]["status"] == "ended"
            assert svc.stopped_flush is True

            detail = routes[("GET", "/api/lessons/{lesson_id}")](lid)
            assert len(detail["window_views"]) == 1
            assert detail["segments"][0]["text"] == "今天来看二次函数顶点式"

            qa = routes[("POST", "/api/lessons/{lesson_id}/ask")](
                lid, AskQuestionRequest(question="顶点式是什么？")
            )
            assert qa["ok"] is True
            assert qa["data"]["status"] == "answered"

            # 同步执行卡片生成，验证阻塞模式写库与 Anki .apkg 导出
            card_state = manager.start_cards_job(lid, blocking=True)
            assert card_state["job"]["status"] == "done"
            resp = routes[("GET", "/api/lessons/{lesson_id}/anki")](lid)
            assert resp.status_code == 200
            assert resp.body[:4] == b"PK\x03\x04", "apkg 应为合法 ZIP 压缩包"
            assert "echoclass_" in resp.headers["content-disposition"]

            health = routes[("GET", "/healthz")]()
            assert health["degraded"] is False
            metrics_resp = routes[("GET", "/metrics")]()
            assert metrics_resp.status_code == 200
            assert b"windows_total" in metrics_resp.body

            # 清空问答与删除课程接口
            cleared = routes[("DELETE", "/api/lessons/{lesson_id}/qa")](lid)
            assert cleared["cleared"] == 1
            deleted = routes[("DELETE", "/api/lessons/{lesson_id}")](lid)
            assert deleted["deleted"] is True
            assert store.get_lesson(lid) is None
        finally:
            unsub()


def test_fast_segment_broadcast_cards_reconstruct_and_empty_job_shape() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "fast.db")

        class _ReconAndCardsLLM:
            def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
                if "WINDOW:" in user_content:
                    bounds = validators.parse_window(user_content)
                    assert bounds is not None
                    return {
                        "schema_version": "1.0",
                        "window_start_ts": bounds[0],
                        "window_end_ts": bounds[1],
                        "coverage": "full",
                        "key_points": [
                            {
                                "id": "kp_01",
                                "text": "二次函数的对称轴公式可以计算顶点横坐标",
                                "evidence": "今天我们讲二次函数的对称轴公式",
                                "keywords": ["对称轴", "二次函数"],
                                "start_ts": bounds[0],
                                "end_ts": bounds[1],
                            }
                        ],
                        "definitions": [],
                        "emphasis": [],
                        "todos": [],
                        "prequestion": [],
                    }
                return {
                    "schema_version": "1.0",
                    "card_count": 1,
                    "cards": [
                        {
                            "id": "c01",
                            "type": "definition",
                            "front": "课堂上讲到的用于计算抛物线左右居中位置的公式有何用途？",
                            "back": "利用课上提及的公式，可以直接算得图像顶点的横坐标位置。",
                            "difficulty": "easy",
                            "note_ref": "kp_01",
                            "evidence": "二次函数的对称轴公式可以计算顶点横坐标",
                            "start_ts": 0.0,
                            "end_ts": 5.0,
                        }
                    ],
                    "coverage": {
                        "sufficient": False,
                        "covered_refs": ["kp_01"],
                        "uncovered_refs": [],
                        "shortfall_reason": "测试仅有 1 条笔记",
                    },
                }

        manager = LessonManager(
            _make_settings(), store,
            llm_client=_ReconAndCardsLLM(), asr_client=_ReconAndCardsLLM(),
        )
        # 无任何片段时 start_cards_job 必须返回统一 {"job", "cards"} 结构且含提示
        empty_lesson = store.create_lesson("空课程")
        empty_res = manager.start_cards_job(empty_lesson["lesson_id"])
        assert "job" in empty_res and empty_res["job"]["status"] == "error"
        assert "无转写片段" in empty_res["job"]["message"]

        # 快轨单段推送应立即广播 {"type": "segment"}
        lesson = store.create_lesson("有字幕无笔记")
        lid = lesson["lesson_id"]
        events: list[dict] = []
        unsub = manager.subscribe(lid, events.append)
        try:
            seg = Segment(seq=1, chunk_id="c1", start_ts=0.0, end_ts=5.0, speaker="", text="今天我们讲二次函数的对称轴公式", fingerprint="今天我们讲二次函数的对称轴公式")
            manager._handle_segment(lid, seg)
            assert len(events) == 1 and events[0]["type"] == "segment"
            assert events[0]["segment"]["text"] == "今天我们讲二次函数的对称轴公式"

            # 无笔记但有字幕时，卡片任务自动先补全笔记再成功生成卡片
            state = manager.start_cards_job(lid, blocking=True)
            assert state["job"]["status"] == "done"
            assert state["cards"]["data"]["card_count"] == 1
            assert len(store.get_window_views(lid)) == 1

            # 重复执行 reconstruct_lesson 应原子替换而不产生重复窗口
            recon_again = manager.reconstruct_lesson(lid)
            assert recon_again["ok"] is True
            assert len(store.get_window_views(lid)) == 1
        finally:
            unsub()


def test_missing_key_healthz_and_ask_degrade_cleanly() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "degraded.db")
        manager = LessonManager(_make_settings(llm_key="", asr_key="unit-key"), store)
        app = create_app(_make_settings(llm_key="", asr_key="unit-key"), manager=manager)
        routes = _route_map(app)

        health = routes[("GET", "/healthz")]()
        assert health["degraded"] is True
        assert "ECHOCLASS_TEST_LLM_KEY" in (health["reason"] or "")

        lesson = store.create_lesson("降级测试课")
        lid = lesson["lesson_id"]
        store.upsert_segments(lid, [Segment(seq=1, chunk_id="c1", start_ts=0.0, end_ts=4.0, speaker="", text="有字幕文本", fingerprint="有字幕文本")])
        qa = routes[("POST", "/api/lessons/{lesson_id}/ask")](lid, AskQuestionRequest(question="讲了什么"))
        assert qa["ok"] is False
        assert "暂不可用" in (qa["message"] or "")

        bad_anki = routes[("GET", "/api/lessons/{lesson_id}/anki")](lid)
        assert bad_anki.status_code == 400


def test_mindmap_endpoint_caches_and_deletes_cleanly() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "mindmap.db")

        class _MindmapLLM:
            def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
                assert "TRANSCRIPT:" in user_content
                return {
                    "title": "函数单调性与凹凸性",
                    "branches": [
                        {
                            "label": "定理一：单调性判定",
                            "kind": "theorem",
                            "start_ts": 0.0,
                            "end_ts": 10.0,
                            "children": [
                                {
                                    "label": "闭区间连续、开区间可导且导数非负则递增",
                                    "start_ts": 0.0,
                                    "end_ts": 10.0,
                                    "children": [{"label": "等号仅在有限点处成立", "start_ts": 5.0, "end_ts": 10.0}],
                                }
                            ],
                        }
                    ],
                }

        manager = LessonManager(
            _make_settings(),
            store,
            llm_client=_MindmapLLM(),
            asr_client=_MindmapLLM(),
        )
        app = create_app(_make_settings(), manager=manager)
        routes = _route_map(app)

        events: list[dict] = []
        lesson = store.create_lesson("高数测试", glossary=["函数极限"])
        lid = lesson["lesson_id"]
        unsub = manager.subscribe(lid, events.append)
        try:
            store.upsert_segments(lid, [
                Segment(seq=1, chunk_id="c1", start_ts=0.0, end_ts=5.0, speaker="", text="设函数在闭区间连续且可导", fingerprint="seg1"),
                Segment(seq=2, chunk_id="c2", start_ts=5.0, end_ts=10.0, speaker="", text="导数大于等于零且仅有限点为零", fingerprint="seg2"),
            ])
            resp = routes[("POST", "/api/lessons/{lesson_id}/mindmap")](lid)
            assert resp["ok"] is True and resp["reason"] == "ok"
            assert resp["mindmap"]["segment_count"] == 2
            assert resp["mindmap"]["data"]["branches"][0]["kind"] == "theorem"
            assert any(ev.get("type") == "mindmap" for ev in events)

            detail = routes[("GET", "/api/lessons/{lesson_id}")](lid)
            assert detail["mindmap"]["data"]["title"] == "函数单调性与凹凸性"

            deleted = routes[("DELETE", "/api/lessons/{lesson_id}")](lid)
            assert deleted["deleted"] is True
            assert store.get_mindmap(lid) is None
        finally:
            unsub()


def test_suggest_glossary_returns_deduped_terms_and_degrades_without_key() -> None:
    class _GlossaryLLM:
        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            assert "定积分" in user_content
            return {
                "terms": ["定积分", "牛顿-莱布尼茨公式", "定积分", "原函数|被积函数", " ", "x" * 30],
            }

    class _DegradedLLM:
        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            raise DegradedMode("缺少测试 API Key")

    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "glossary.db")
        manager_ok = LessonManager(_make_settings(), store, llm_client=_GlossaryLLM(), asr_client=_GlossaryLLM())
        routes_ok = _route_map(create_app(_make_settings(), manager=manager_ok))
        res_ok = routes_ok[("POST", "/api/glossary/suggest")](SuggestGlossaryRequest(title="定积分与微积分基本定理"))
        assert res_ok["ok"] is True
        assert res_ok["terms"] == ["定积分", "牛顿-莱布尼茨公式", "原函数", "被积函数"]
        assert res_ok["glossary_text"] == "定积分|牛顿-莱布尼茨公式|原函数|被积函数"

        manager_deg = LessonManager(_make_settings(llm_key=""), store, llm_client=_DegradedLLM(), asr_client=_DegradedLLM())
        routes_deg = _route_map(create_app(_make_settings(llm_key=""), manager=manager_deg))
        res_deg = routes_deg[("POST", "/api/glossary/suggest")](SuggestGlossaryRequest(title="定积分"))
        assert res_deg["ok"] is False
        assert "缺少测试 API Key" in res_deg["message"]


def test_polish_endpoint_preserves_raw_text_and_survives_upsert() -> None:
    class _PolishWebLLM:
        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            return {"items": [{"seq": 1, "text": "我们来看三角函数 sin x 的积分"}]}

    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "polish.db")
        manager = LessonManager(_make_settings(), store, llm_client=_PolishWebLLM(), asr_client=_PolishWebLLM())
        routes = _route_map(create_app(_make_settings(), manager=manager))
        lesson = store.create_lesson("定积分", glossary=["三角函数", "sin(x)"])
        lid = lesson["lesson_id"]
        events: list[dict] = []
        unsub = manager.subscribe(lid, events.append)
        try:
            seg1 = Segment(seq=1, chunk_id="c1", start_ts=0.0, end_ts=4.0, speaker="", text="我们来看三小函数散音x的积分", fingerprint="p1")
            store.upsert_segments(lid, [seg1])

            res = routes[("POST", "/api/lessons/{lesson_id}/polish")](lid, after_seq=0)
            assert res["ok"] is True and res["last_seq"] == 1
            assert len(res["updated"]) == 1
            assert res["updated"][0]["text"] == "我们来看三角函数 sin x 的积分"
            assert res["updated"][0]["raw_text"] == "我们来看三小函数散音x的积分"
            assert any(ev.get("type") == "segments_polished" for ev in events)

            # 后续若服务同步以 text == raw_text 回写 upsert_segments，不得覆盖已润色文本
            store.upsert_segments(lid, [seg1])
            saved_rows = store.get_segments(lid)
            assert saved_rows[0]["text"] == "我们来看三角函数 sin x 的积分"
            assert saved_rows[0]["raw_text"] == "我们来看三小函数散音x的积分"
        finally:
            unsub()


def test_index_page_sets_no_store_cache_control() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "static.db")
        manager = LessonManager(_make_settings(), store)
        web_dir = Path(__file__).resolve().parent.parent / "web"
        app = create_app(_make_settings(), manager=manager, static_dir=web_dir)
        routes = _route_map(app)
        resp = routes[("GET", "/")]()
        assert "no-store" in (resp.headers.get("Cache-Control") or "")
        assert Path(resp.path).name == "index.html"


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
