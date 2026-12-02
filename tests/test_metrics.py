"""观测记录器测试：prometheus_client 文本导出与 snapshot 一致性。"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import validators  # noqa: E402
from app.asr import Segment  # noqa: E402
from app.metrics import MetricsRecorder  # noqa: E402
from app.pipeline import PipelineResult  # noqa: E402
from app.retrieval import RetrievalResult  # noqa: E402
from app.scheduler import WindowResult  # noqa: E402


def make_window(reason: str, ok: bool, attempts: int,
                consumed: int = 0, dropped: int = 0) -> WindowResult:
    segments = tuple(
        Segment(index + 1, f"c{index}", float(index), float(index + 1), "", "片段", "片段")
        for index in range(dropped)
    )
    return WindowResult(
        pipeline=PipelineResult(ok=ok, attempts=attempts, reason=reason),
        segments_consumed=consumed,
        dropped_segments=segments,
    )


def test_window_counters_by_reason() -> None:
    recorder = MetricsRecorder()
    recorder.record_window(make_window("ok", True, 1, consumed=2))
    recorder.record_window(make_window("invalid", False, 2, dropped=1))
    recorder.record_window(make_window("degraded", False, 1))

    snapshot = recorder.snapshot()
    assert snapshot["windows_total"] == {"ok": 1.0, "invalid": 1.0, "degraded": 1.0}
    assert snapshot["segments_consumed_total"] == 2.0
    assert snapshot["segments_dropped_total"] == 1.0
    assert snapshot["forced_advances_total"] == 1.0
    assert snapshot["window_attempts"] == {"1": 1.0, "failed": 2.0}


def test_validation_errors_split_by_code() -> None:
    report = validators.Report()
    report.error("R4", "evidence 不命中")
    report.error("R4", "evidence 重复")
    recorder = MetricsRecorder()
    recorder.record_window(make_window("invalid", False, 2))
    recorder.record_window(WindowResult(
        pipeline=PipelineResult(ok=False, report=report, reason="invalid")
    ))

    assert recorder.snapshot()["validation_errors_total"]["R4"] == 2.0


def test_generate_latest_text_contains_metric_names() -> None:
    recorder = MetricsRecorder()
    recorder.record_window(make_window("ok", True, 1))
    text = recorder.render()
    assert "windows_total" in text
    assert "validation_errors_total" in text


def test_snapshot_matches_counters_and_optional_records() -> None:
    recorder = MetricsRecorder()
    recorder.record_retrieval(RetrievalResult(
        [], {"bypass": True, "kept_chars": 128.0}, True
    ))
    recorder.record_cards(PipelineResult(
        ok=True, data={"coverage": {"sufficient": True}}, reason="ok",
        sub_calls=3, dropped_cards=1, sub_failed=1,
    ))

    snapshot = recorder.snapshot()
    assert isinstance(snapshot, dict)
    assert snapshot["sub_calls_total"] == 3.0
    assert snapshot["dropped_cards_total"] == 1.0
    assert snapshot["cards_sub_calls_total"] == 3.0
    assert snapshot["cards_sub_failed_total"] == 1.0
    assert snapshot["cards_dropped_total"] == 1.0
    assert snapshot["cards_difficulty_calibrated_total"] == 0.0
    assert snapshot["cards_sub_calls_per_build"]["count"] == 1.0
    assert snapshot["cards_sub_calls_per_build"]["sum"] == 3.0
    assert snapshot["retrieval_bypass_total"] == 1.0
    assert snapshot["retrieval_not_found_total"] == 1.0
    assert snapshot["retrieval_kept_chars"]["count"] == 1.0
    assert snapshot["retrieval_kept_chars"]["sum"] == 128.0
    assert snapshot["cards_sufficient_total"] == {"true": 1.0}


def test_cards_sub_calls_total_is_counter() -> None:
    recorder = MetricsRecorder()
    recorder.record_cards(PipelineResult(
        ok=True, data={"coverage": {"sufficient": True}}, reason="ok", sub_calls=4,
    ))
    recorder.record_cards(PipelineResult(
        ok=True, data={"coverage": {"sufficient": True}}, reason="ok", sub_calls=2,
    ))
    text = recorder.render()
    assert "# TYPE cards_sub_calls_total counter" in text
    families = {metric.name: metric.type for metric in recorder.registry.collect()}
    assert families["cards_sub_calls"] == "counter"
    assert recorder.snapshot()["cards_sub_calls_total"] == 6.0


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
