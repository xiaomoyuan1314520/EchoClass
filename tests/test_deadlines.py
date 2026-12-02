"""实时链路总预算（deadline）与停机时限验收测试（A7）。"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import client as app_client  # noqa: E402
from app import pipeline  # noqa: E402
from app.audio_source import AudioChunk  # noqa: E402
from app.client import OpenAIClient  # noqa: E402
from app.service import build_service  # noqa: E402
from app.settings import Endpoint, Settings  # noqa: E402


class _TimeoutSDK:
    """模拟永远超时的底层 SDK：严格按 with_options(timeout=...) 阻塞并抛 APITimeoutError。"""

    def __init__(self, timeout: float = 20.0, shared: dict | None = None) -> None:
        self._timeout = timeout
        self.shared = shared if shared is not None else {"calls": 0, "timeouts": []}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=lambda **_: SimpleNamespace(text="")))

    def with_options(self, **kwargs):
        return _TimeoutSDK(timeout=kwargs.get("timeout", self._timeout), shared=self.shared)

    def _create(self, **_):
        self.shared["calls"] += 1
        self.shared["timeouts"].append(self._timeout)
        time.sleep(max(0.0, self._timeout))
        request = httpx.Request("POST", "https://unit.invalid/v1/chat/completions")
        raise openai.APITimeoutError(request)


def _make_client_with_sdk(sdk_factory):
    orig = app_client.OpenAI
    app_client.OpenAI = lambda **_: sdk_factory()
    try:
        endpoint = Endpoint("https://unit.invalid/v1", "unit-model", "unit-key", None)
        return OpenAIClient(endpoint)
    finally:
        app_client.OpenAI = orig


def test_recon_forever_timeout_capped_by_budget() -> None:
    shared = {"calls": 0, "timeouts": []}
    client = _make_client_with_sdk(lambda: _TimeoutSDK(shared=shared))
    budget = 0.5
    t0 = time.monotonic()
    result = pipeline.recon_window(
        client, 0.0, 5.0,
        [{"start_ts": 0.0, "end_ts": 5.0, "speaker": "", "text": "二次函数顶点式"}],
        max_attempts=2, budget_sec=budget,
    )
    elapsed = time.monotonic() - t0
    assert not result.ok and result.reason == "api_error"
    assert elapsed <= budget + 1.0, f"recon 超出预算上限: elapsed={elapsed:.2f}s budget={budget}s"
    assert shared["calls"] == 1, f"超时耗尽预算后不应继续重试，实际 calls={shared['calls']}"


def test_rag_forever_timeout_capped_by_budget() -> None:
    shared = {"calls": 0, "timeouts": []}
    client = _make_client_with_sdk(lambda: _TimeoutSDK(shared=shared))
    budget = 0.5
    t0 = time.monotonic()
    result = pipeline.answer_question(
        client, "a 决定什么？", {},
        [{"id": "S1", "start_ts": 0.0, "end_ts": 5.0, "speaker": "", "text": "a 决定开口方向"}],
        max_attempts=2, budget_sec=budget,
    )
    elapsed = time.monotonic() - t0
    assert not result.ok and result.reason == "api_error"
    assert elapsed <= budget + 1.0, f"rag 超出预算上限: elapsed={elapsed:.2f}s budget={budget}s"
    assert shared["calls"] == 1


def test_json_and_validation_retries_share_single_deadline() -> None:
    """内层 chat_json 非 JSON 重试与外层校验重试必须共享同一个 deadline。"""
    shared = {"calls": 0, "timeouts": []}

    class _SlowBadJsonSDK:
        def __init__(self, timeout: float = 20.0) -> None:
            self._timeout = timeout
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
            self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=lambda **_: SimpleNamespace(text="")))

        def with_options(self, **kwargs):
            return _SlowBadJsonSDK(timeout=kwargs.get("timeout", self._timeout))

        def _create(self, **_):
            shared["calls"] += 1
            shared["timeouts"].append(self._timeout)
            time.sleep(0.28)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not json"))])

    client = _make_client_with_sdk(_SlowBadJsonSDK)
    budget = 0.5
    t0 = time.monotonic()
    result = pipeline.recon_window(
        client, 0.0, 5.0,
        [{"start_ts": 0.0, "end_ts": 5.0, "speaker": "", "text": "二次函数顶点式"}],
        max_attempts=2, budget_sec=budget,
    )
    elapsed = time.monotonic() - t0
    assert not result.ok
    assert elapsed <= budget + 1.0, f"总耗时超限: {elapsed:.2f}s"
    assert len(shared["timeouts"]) == 2
    assert shared["timeouts"][1] < shared["timeouts"][0], "二次重试的 timeout 必须按剩余预算递减"


def test_service_stop_blocks_retries_and_finishes_within_budget() -> None:
    """慢响应期间调用 stop：不发起新尝试（跳过校验重试与新窗），停机耗时 ≤ RECON_BUDGET + 1s。"""

    class _SlowInvalidClient:
        def __init__(self) -> None:
            self.in_call = threading.Event()
            self.chat_json_calls = 0

        def chat(self, messages, opts=None) -> str:
            return "pong"

        def chat_json(self, system_prompt, user_content, opts=None) -> dict:
            self.chat_json_calls += 1
            self.in_call.set()
            time.sleep(0.35)
            # 返回缺必填字段的无效对象，正常情况会触发第 2 次校验重试
            return {"schema_version": "1.0"}

        def transcribe_chunk(self, wav_path, language="zh") -> str:
            return "二次函数顶点式"

    class _OneChunkSource:
        def __init__(self, directory: str) -> None:
            path = Path(directory) / "c1.wav"
            path.write_bytes(b"RIFF")
            self.chunk = AudioChunk("c0001", 0.0, 2.0, "", path)
            self.sent = False

        def push(self, _frame: bytes) -> list[AudioChunk]:
            if self.sent:
                return []
            self.sent = True
            return [self.chunk]

        def close(self) -> None:
            return None

    with tempfile.TemporaryDirectory() as directory:
        endpoint = Endpoint("https://unit.invalid/v1", "m", "k", None)
        settings = Settings("test", asr=endpoint, llm=endpoint)
        fake_llm = _SlowInvalidClient()
        service = build_service(
            settings, llm_client=fake_llm, asr_client=fake_llm,
            source=_OneChunkSource(directory),
            first_window_min_segments=1,
            first_window_min_seconds=0.0,
            first_window_max_wait=0.0,
        )
        service.start()
        service.feed_pcm(b"pcm")
        assert fake_llm.in_call.wait(3.0), "未进入在飞 LLM 调用"

        t0 = time.monotonic()
        service.stop()
        stop_elapsed = time.monotonic() - t0

        assert stop_elapsed <= pipeline.RECON_BUDGET + 1.0, f"stop 超时: {stop_elapsed:.2f}s"
        assert not any(thread.is_alive() for thread in service._threads)
        calls_after_stop = fake_llm.chat_json_calls
        assert calls_after_stop == 1, f"stop 后不应发起重试或新请求，实际 calls={calls_after_stop}"
        time.sleep(0.15)
        assert fake_llm.chat_json_calls == calls_after_stop


def test_default_budgets_are_twenty_seconds() -> None:
    assert pipeline.RECON_BUDGET == 20.0
    assert pipeline.RAG_BUDGET == 20.0
    seen_opts = []

    class _InspectClient:
        def chat_json(self, system_prompt, user_content, opts=None) -> dict:
            seen_opts.append(opts)
            raise app_client.ApiError(0, "boom")

    pipeline.recon_window(_InspectClient(), 0.0, 5.0, [{"start_ts": 0.0, "end_ts": 5.0, "speaker": "", "text": "x"}])
    pipeline.answer_question(_InspectClient(), "q?", {}, [{"id": "S1", "start_ts": 0.0, "end_ts": 5.0, "speaker": "", "text": "x"}])
    assert len(seen_opts) == 2
    for opts in seen_opts:
        assert opts.deadline is not None
        assert 0 < opts.timeout_sec <= 20.0


def _sample_three_notes() -> dict:
    return {
        "key_points": [
            {"id": "kp_01", "text": "二次函数顶点式可以直观读取顶点坐标位置", "evidence": "二次函数顶点式可以直观读取顶点坐标", "start_ts": 0.0, "end_ts": 4.0},
            {"id": "kp_02", "text": "系数a的正负直接决定抛物线的开口朝向", "evidence": "系数a决定抛物线的开口方向", "start_ts": 4.0, "end_ts": 8.0},
            {"id": "kp_03", "text": "对称轴为直线x等于h穿过抛物线的顶点", "evidence": "对称轴为直线x等于h", "start_ts": 8.0, "end_ts": 12.0},
        ]
    }


def test_cards_budget_caps_total_time_and_top_up() -> None:
    assert pipeline.CARDS_BUDGET == 120.0
    notes = _sample_three_notes()

    class _SlowBatchClient:
        def __init__(self) -> None:
            self.calls = 0

        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            self.calls += 1
            time.sleep(0.18)
            cards = []
            for item in notes["key_points"]:
                if f'"{item["id"]}"' in user_content:
                    cards.append({
                        "id": "c01",
                        "type": "formula",
                        "front": f"{item['id']}对应的关键数学结论是什么？",
                        "back": item["text"],
                        "difficulty": "medium",
                        "note_ref": item["id"],
                        "evidence": item["evidence"],
                        "start_ts": item["start_ts"],
                        "end_ts": item["end_ts"],
                    })
            return {
                "schema_version": "1.0",
                "card_count": len(cards),
                "cards": cards,
                "coverage": {"sufficient": False, "covered_refs": [c["note_ref"] for c in cards], "uncovered_refs": [], "shortfall_reason": "分批"},
            }

    client = _SlowBatchClient()
    t0 = time.monotonic()
    # 第一批 (kp_01, kp_02) 耗时 0.18s，第二批 (kp_03) 耗时 0.18s，总耗时已超过 budget_sec=0.25s，应跳过 top_up 并记录超时警告
    result = pipeline.build_cards(client, notes, batch_size=2, budget_sec=0.25)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"卡片总预算未封顶 top_up，elapsed={elapsed:.2f}s"
    assert client.calls <= 2, f"预算耗尽后不应继续 top_up，实际 calls={client.calls}"
    assert any("cards_budget_exhausted" in msg for msg in result.report.warning_summary())


def test_cards_stop_event_cancels_build() -> None:
    notes = _sample_three_notes()
    stop = threading.Event()
    stop.set()

    class _FailIfCalledClient:
        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            raise AssertionError("stop_event 已置位，不应发起卡片调用")

    res = pipeline.build_cards(_FailIfCalledClient(), notes, stop_event=stop)
    assert not res.ok and res.attempts == 0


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
