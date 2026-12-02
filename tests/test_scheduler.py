"""窗口调度测试：节拍、预算选段、水位线、强制推进与降级可见。

运行： python tests/test_scheduler.py
"""
from __future__ import annotations

import copy
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import payload, validators  # noqa: E402
from app.asr import Segment, SegmentQueue  # noqa: E402
from app.client import ApiError, DegradedMode  # noqa: E402
from app.scheduler import (DEFAULT_FIRST_WINDOW_MAX_WAIT,  # noqa: E402
                           DEFAULT_FIRST_WINDOW_MIN_SECONDS,
                           DEFAULT_FIRST_WINDOW_MIN_SEGMENTS,
                           FORCE_ADVANCE_AFTER_FAILURES,
                           FORCE_ADVANCE_CHAR_FACTOR, HOP_SECONDS,
                           MAX_LOG_ENTRIES, WINDOW_CHAR_BUDGET, WINDOW_SECONDS,
                           SchedulerStats, WindowScheduler)

FIX = Path(__file__).resolve().parent / "fixtures"
CONSTANTS = (
    "WINDOW_SECONDS", "WINDOW_CHAR_BUDGET", "HOP_SECONDS",
    "FORCE_ADVANCE_CHAR_FACTOR", "FORCE_ADVANCE_AFTER_FAILURES", "MAX_LOG_ENTRIES",
)


def load_json(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8-sig"))


def load_text(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def seg(seq: int, start: float, end: float, text: str = "短句内容") -> Segment:
    return Segment(seq, f"c{seq:04d}", start, end, "", text, text)


def empty_notes(start: float, end: float) -> dict:
    return {
        "schema_version": "1.0",
        "window_start_ts": start,
        "window_end_ts": end,
        "coverage": "empty",
        "key_points": [],
        "definitions": [],
        "emphasis": [],
        "todos": [],
        "prequestion": [],
    }


class RecordingClient:
    def __init__(self, output: dict | None = None, exc: Exception | None = None):
        self.output = output
        self.exc = exc
        self.calls: list[str] = []

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        self.calls.append(user_content)
        if self.exc is not None:
            raise self.exc
        if self.output is not None:
            return copy.deepcopy(self.output)
        bounds = validators.parse_window(user_content)
        assert bounds is not None, f"窗口输入缺少 WINDOW 头: {user_content[:80]}"
        return empty_notes(*bounds)


def bad_notes() -> dict:
    obj = load_json("notes_a.output.json")
    obj["key_points"] = None
    return obj


# ---------------------------------------------------------------- 水位线
def test_watermark_consumes_each_seq_once() -> None:
    queue = SegmentQueue()
    for seq in range(1, 4):
        queue.append(seg(seq, (seq - 1) * 2, seq * 2, f"片段{seq}内容"))
    client = RecordingClient()
    scheduler = WindowScheduler(client, queue)

    first = scheduler.tick(0.0, force=True)
    assert first is not None and first.pipeline is not None and first.pipeline.ok
    assert first.seq_range == (1, 3)
    assert scheduler.watermark == 3

    for seq in range(4, 7):
        queue.append(seg(seq, (seq - 1) * 2, seq * 2, f"片段{seq}内容"))
    second = scheduler.tick(30.0, force=True)
    assert second is not None and second.seq_range == (4, 6)
    assert scheduler.watermark == 6
    assert len(client.calls) == 2
    joined = "\n".join(client.calls)
    for seq in range(1, 7):
        assert joined.count(f"片段{seq}内容") == 1


# ---------------------------------------------------------------- 端到端
def test_end_to_end_with_notes_fixture() -> None:
    raw_fixture = load_text("notes_a.input.txt")
    parsed = validators.parse_segments(raw_fixture)
    assert len(parsed) == 7
    queue = SegmentQueue()
    for index, (start, end, text) in enumerate(parsed, start=1):
        queue.append(seg(index, start, end, text))

    client = RecordingClient(output=load_json("notes_a.output.json"))
    scheduler = WindowScheduler(client, queue)
    result = scheduler.tick(0.0, force=True)

    assert result is not None and result.pipeline is not None
    assert result.pipeline.ok, result.pipeline.errors
    raw = client.calls[0]
    assert validators.parse_window(raw) == (128.0, 158.0)
    assert len(validators.parse_segments(raw)) == 7
    assert result.window_start == 128.0
    assert result.window_end == 158.0
    assert result.seq_range == (1, 7)


# ---------------------------------------------------------------- 强制推进
def test_failure_cap_forces_watermark_and_counts_drops() -> None:
    queue = SegmentQueue()
    client = RecordingClient(output=bad_notes())
    scheduler = WindowScheduler(client, queue)
    seq = 1
    results = []
    for batch in range(3):
        for offset in range(31):
            start = batch * 31 + offset
            queue.append(seg(seq, start, start + 1, "甲" * 40))
            seq += 1
        result = scheduler.tick(batch * 30.0, force=True)
        assert result is not None
        results.append(result)

    assert all(item.pipeline is not None and not item.pipeline.ok for item in results)
    assert results[0].seq_range == (1, 30)
    assert results[0].dropped_segments == ()
    assert results[1].dropped_segments == ()
    assert results[-1].seq_range == (1, 30)
    assert len(results[-1].dropped_segments) == 63
    assert results[-1].dropped_segments[0].seq == 1
    assert results[-1].dropped_segments[-1].seq == 63
    assert scheduler.watermark == 63
    stats = scheduler.stats()
    assert stats.windows_failed == 3
    assert stats.segments_dropped == 63
    assert stats.forced_advances == 1
    assert any(banner.level == "dropped" for banner in results[-1].banners)


def test_normal_backlog_survives_first_failure() -> None:
    queue = SegmentQueue()
    for seq in range(1, 121):
        queue.append(seg(seq, seq - 1, seq, "甲" * 42))
    client = RecordingClient(output=bad_notes())
    scheduler = WindowScheduler(client, queue)

    results = []
    for attempt in range(3):
        result = scheduler.tick(attempt * 30.0, force=True)
        assert result is not None
        results.append(result)
        if attempt < 2:
            assert result.dropped_segments == ()
            assert scheduler.watermark == 0
            assert scheduler.stats().segments_dropped == 0
            assert scheduler.stats().forced_advances == 0

    assert len(results[2].dropped_segments) == 92
    assert results[2].dropped_segments[-1].seq == 92
    assert scheduler.watermark == 92
    assert scheduler.stats().segments_dropped == 92
    assert scheduler.stats().forced_advances == 1


# ---------------------------------------------------------------- 空窗口
def test_empty_window_skips_model_call() -> None:
    client = RecordingClient()
    scheduler = WindowScheduler(client, SegmentQueue())
    result = scheduler.tick(0.0, force=True)

    assert result is not None
    assert result.pipeline is None
    assert result.banners == ()
    assert client.calls == []
    assert scheduler.stats() == SchedulerStats()
    assert scheduler.watermark == 0


def test_empty_tick_does_not_consume_first_beat() -> None:
    queue = SegmentQueue()
    client = RecordingClient()
    scheduler = WindowScheduler(client, queue)

    empty = scheduler.tick(0.0)
    assert empty is not None and empty.pipeline is None
    assert client.calls == []

    queue.append(seg(1, 0.0, 2.0))
    result = scheduler.tick(5.0)
    assert result is not None and result.pipeline is not None
    assert result.pipeline.ok, result.pipeline.errors
    assert result.window_start == 0.0
    assert result.window_end == 2.0
    assert len(client.calls) == 1


# ---------------------------------------------------------------- 降级可见
def test_failure_creates_banner_and_error_log() -> None:
    queue = SegmentQueue()
    queue.append(seg(1, 0.0, 2.0))
    client = RecordingClient(output=bad_notes())
    scheduler = WindowScheduler(client, queue)
    result = scheduler.tick(0.0, force=True)

    assert result is not None and result.pipeline is not None
    assert not result.pipeline.ok
    assert result.banners[0].level == "error"
    assert result.banners[0].message == result.pipeline.message
    assert result.logs[0].errors == result.pipeline.report.log_summary()
    assert len(result.logs[0].errors) == len(result.pipeline.errors)
    assert result.logs[0].errors
    assert scheduler.logs() == result.logs


def test_degraded_mode_creates_banner_without_errors() -> None:
    queue = SegmentQueue()
    queue.append(seg(1, 0.0, 2.0))
    client = RecordingClient(exc=DegradedMode("语音服务暂不可用"))
    scheduler = WindowScheduler(client, queue)
    result = scheduler.tick(0.0, force=True)

    assert result is not None and result.pipeline is not None
    assert result.banners[0].level == "degraded"
    assert result.banners[0].message == result.pipeline.message
    assert result.logs[0].errors == ()


def test_failure_reasons_map_to_banner_levels() -> None:
    cases = [
        (DegradedMode("语音服务暂不可用"), "degraded", "degraded"),
        (ApiError(500, "busy"), "api_error", "error"),
        (bad_notes(), "invalid", "error"),
    ]
    for source, reason, level in cases:
        queue = SegmentQueue()
        queue.append(seg(1, 0.0, 2.0))
        client = RecordingClient(
            output=source if isinstance(source, dict) else None,
            exc=source if isinstance(source, Exception) else None,
        )
        result = WindowScheduler(client, queue).tick(0.0, force=True)
        assert result is not None and result.pipeline is not None
        assert result.pipeline.reason == reason
        assert result.banners[0].level == level


# ---------------------------------------------------------------- 顺手修
def test_rag_payload_omits_missing_speaker() -> None:
    missing = payload.compose_rag_input("问题", {}, [
        {"id": "S1", "start_ts": 1.0, "end_ts": 2.0, "speaker": "", "text": "内容"},
    ])
    assert "[S1] 1.0-2.0 内容" in missing
    assert "未知:" not in missing

    known = payload.compose_rag_input("问题", {}, [
        {"id": "S1", "start_ts": 1.0, "end_ts": 2.0, "speaker": "老师", "text": "内容"},
    ])
    assert "老师: 内容" in known


# ---------------------------------------------------------------- 可迁移性
def test_window_literal_lives_only_in_scheduler() -> None:
    for path in sorted((ROOT / "app").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()

        def defines(name: str) -> bool:
            return any(line.startswith(f"{name} =") for line in lines)

        if path.name == "scheduler.py":
            for name in CONSTANTS:
                assert defines(name), f"scheduler.py 缺少常量 {name}"
            assert "30.0" in text
        else:
            for name in CONSTANTS:
                assert not defines(name), f"{path.name} 含调度常量 {name}"
            assert "30.0" not in text, f"{path.name} 含窗口秒数字面量"


# ---------------------------------------------------------------- 积压与节拍
def test_backlog_drains_in_budget_windows() -> None:
    queue = SegmentQueue()
    for seq in range(1, 201):
        queue.append(seg(seq, seq - 1, seq, "字" * 30))
    client = RecordingClient()
    scheduler = WindowScheduler(client, queue)

    consumed: list[int] = []
    results = []
    for index in range(7):
        result = scheduler.tick(index * 30.0, force=True)
        assert result is not None and result.pipeline is not None and result.pipeline.ok
        results.append(result)
        raw = client.calls[-1]
        start, end = validators.parse_window(raw)
        assert end - start <= WINDOW_SECONDS + 1e-9
        char_count = sum(len(text) for _, _, text in validators.parse_segments(raw))
        assert char_count <= WINDOW_CHAR_BUDGET
        consumed.extend(range(result.seq_range[0], result.seq_range[1] + 1))

    assert 3 <= len(results) <= 7
    assert consumed == list(range(1, 201))
    assert scheduler.watermark == 200
    assert scheduler.stats().segments_consumed == 200
    assert scheduler.stats().segments_dropped == 0


def test_hop_suppresses_intermediate_ticks() -> None:
    queue = SegmentQueue()
    queue.append(seg(1, 0.0, 2.0))
    client = RecordingClient()
    scheduler = WindowScheduler(client, queue)

    for now in (0.0, 5.0, 10.0, 15.0, 20.0, 25.0):
        result = scheduler.tick(now)
        if now == 0.0:
            assert result is not None
        else:
            assert result is None

    assert HOP_SECONDS == 30.0
    assert len(client.calls) == 1
    assert scheduler.stats().segments_consumed == 1


def test_sparse_long_span_does_not_force_advance() -> None:
    queue = SegmentQueue()
    for index, (start, end) in enumerate(((0.0, 40.0), (40.0, 80.0), (80.0, 120.0)), start=1):
        queue.append(seg(index, start, end, "短句"))

    client = RecordingClient(output=bad_notes())
    scheduler = WindowScheduler(client, queue)
    for batch in range(3):
        result = scheduler.tick(batch * 30.0, force=True)
        assert result is not None and not result.pipeline.ok

    assert FORCE_ADVANCE_CHAR_FACTOR == 3
    assert scheduler.watermark == 0
    assert scheduler.stats().segments_dropped == 0
    assert scheduler.stats().forced_advances == 0


def test_logs_are_bounded() -> None:
    queue = SegmentQueue()
    queue.append(seg(1, 0.0, 2.0))
    client = RecordingClient(output=bad_notes())
    scheduler = WindowScheduler(client, queue)

    for now in range(250):
        assert scheduler.tick(float(now), force=True) is not None

    assert MAX_LOG_ENTRIES == 200
    assert len(scheduler.logs()) == 200


def test_scheduler_logs_concurrent_reads() -> None:
    import threading

    queue = SegmentQueue()
    queue.append(seg(1, 0.0, 2.0))
    client = RecordingClient(output=bad_notes())
    scheduler = WindowScheduler(client, queue)
    errors: list[Exception] = []
    done = threading.Event()

    def writer() -> None:
        try:
            for now in range(250):
                scheduler.tick(float(now), force=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    def reader() -> None:
        try:
            while not done.is_set():
                snap = scheduler.logs()
                assert isinstance(snap, tuple)
                assert len(snap) <= MAX_LOG_ENTRIES
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t_w = threading.Thread(target=writer)
    t_r = threading.Thread(target=reader)
    t_w.start()
    t_r.start()
    t_w.join(15)
    t_r.join(15)

    assert not errors, f"日志并发读取异常: {errors}"
    assert len(scheduler.logs()) == MAX_LOG_ENTRIES


def test_first_window_gate_prevents_fragment_burst() -> None:
    queue = SegmentQueue()
    client = RecordingClient()
    scheduler = WindowScheduler(
        client, queue,
        first_window_min_segments=DEFAULT_FIRST_WINDOW_MIN_SEGMENTS,
        first_window_min_seconds=DEFAULT_FIRST_WINDOW_MIN_SECONDS,
        first_window_max_wait=DEFAULT_FIRST_WINDOW_MAX_WAIT,
    )
    # 单条 2s 短段到达：未达门槛，不应抢发，也不占用首拍
    queue.append(seg(1, 0.0, 2.0, "单条短段"))
    held = scheduler.tick(2.0)
    assert held is not None and held.pipeline is None
    assert client.calls == []

    # 3s 后第 2 段到达：立即合批触发首窗 (1, 2)
    queue.append(seg(2, 2.0, 5.0, "第二条短段"))
    fired = scheduler.tick(5.0)
    assert fired is not None and fired.pipeline is not None and fired.pipeline.ok
    assert fired.seq_range == (1, 2)
    assert len(client.calls) == 1

    # 超时兜底：仅有 1 条短段且超过 max_wait 后必须触发首窗
    q_timeout = SegmentQueue()
    c_timeout = RecordingClient()
    s_timeout = WindowScheduler(
        c_timeout, q_timeout,
        first_window_min_segments=2, first_window_min_seconds=8.0, first_window_max_wait=8.0,
    )
    q_timeout.append(seg(1, 0.0, 1.5, "孤立短段"))
    assert s_timeout.tick(1.5).pipeline is None
    assert s_timeout.tick(7.0).pipeline is None
    timed_out = s_timeout.tick(9.5)
    assert timed_out is not None and timed_out.pipeline is not None and timed_out.seq_range == (1, 1)

    # 单个长段 (>=8.0s) 或 force=True 直接触发
    q_long = SegmentQueue()
    c_long = RecordingClient()
    s_long = WindowScheduler(c_long, q_long, first_window_min_segments=2, first_window_min_seconds=8.0, first_window_max_wait=8.0)
    q_long.append(seg(1, 0.0, 8.2, "完整长句"))
    long_res = s_long.tick(8.2)
    assert long_res is not None and long_res.pipeline is not None and long_res.seq_range == (1, 1)

    q_force = SegmentQueue()
    s_force = WindowScheduler(RecordingClient(), q_force, first_window_min_segments=2, first_window_min_seconds=8.0, first_window_max_wait=8.0)
    q_force.append(seg(1, 0.0, 1.0, "强制首窗"))
    assert s_force.tick(1.0, force=True).pipeline is not None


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
