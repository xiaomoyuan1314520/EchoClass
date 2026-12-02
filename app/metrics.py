"""观测记录器：基于 prometheus_client 的 CollectorRegistry，不起 HTTP server。

埋点由调用方在拿到 WindowResult / RetrievalResult / PipelineResult 后显式调用，
不在 scheduler / pipeline / asr 内插埋点，保持这三层纯净。
部署层自行把 render() 文本挂到 /metrics。
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

if TYPE_CHECKING:
    from .pipeline import PipelineResult
    from .retrieval import RetrievalResult
    from .scheduler import WindowResult

ERROR_CODE_RE = re.compile(r"^\[([^\]]+)\]")
TOTAL_FAMILIES = {
    "windows",
    "segments_consumed",
    "segments_dropped",
    "forced_advances",
    "validation_errors",
    "retrieval_bypass",
    "retrieval_not_found",
    "cards_sufficient",
    "sub_calls",
    "dropped_cards",
    "cards_sub_calls",
    "cards_sub_failed",
    "cards_dropped",
    "cards_difficulty_calibrated",
    "correction",
    "correction_edits",
    "correction_warnings",
}


def _error_code(message: str) -> str:
    match = ERROR_CODE_RE.match(str(message))
    return match.group(1) if match else "unknown"


class MetricsRecorder:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.windows_total = Counter(
            "windows_total", "Windows by result reason", ["result"], registry=self.registry
        )
        self.segments_consumed_total = Counter(
            "segments_consumed_total", "Committed segments", registry=self.registry
        )
        self.segments_dropped_total = Counter(
            "segments_dropped_total", "Dropped segments", registry=self.registry
        )
        self.forced_advances_total = Counter(
            "forced_advances_total", "Forced watermark advances", registry=self.registry
        )
        self.window_attempts = Counter(
            "window_attempts", "Window attempts by bucket", ["bucket"], registry=self.registry
        )
        self.validation_errors_total = Counter(
            "validation_errors_total", "Validation errors by rule code", ["code"], registry=self.registry
        )
        self.retrieval_bypass_total = Counter(
            "retrieval_bypass_total", "Retrieval bypasses", registry=self.registry
        )
        self.retrieval_not_found_total = Counter(
            "retrieval_not_found_total", "Retrieval not-found fallbacks", registry=self.registry
        )
        self.retrieval_kept_chars = Histogram(
            "retrieval_kept_chars", "Kept characters after retrieval", registry=self.registry
        )
        self.cards_sufficient_total = Counter(
            "cards_sufficient_total", "Card export coverage", ["sufficient"], registry=self.registry
        )
        self.sub_calls_total = Counter(
            "sub_calls_total", "Sharded card generation calls", registry=self.registry
        )
        self.dropped_cards_total = Counter(
            "dropped_cards_total", "Duplicate cards dropped after merge", registry=self.registry
        )
        self.cards_sub_calls_total = Counter(
            "cards_sub_calls_total", "Total card shard calls across builds", registry=self.registry
        )
        self.cards_sub_failed_total = Counter(
            "cards_sub_failed_total", "Card shards with no usable card", registry=self.registry
        )
        self.cards_dropped_total = Counter(
            "cards_dropped_total", "Cards dropped in sharding and merge", registry=self.registry
        )
        self.cards_sub_calls = Histogram(
            "cards_sub_calls_per_build", "Card shards per build", registry=self.registry
        )
        self.cards_difficulty_calibrated_total = Counter(
            "cards_difficulty_calibrated_total", "Card builds with calibrated difficulty labels",
            registry=self.registry,
        )
        self.correction_total = Counter(
            "correction_total", "Correction bypass runs by result", ["result"], registry=self.registry
        )
        self.correction_edits_total = Counter(
            "correction_edits_total", "Correction edits by anchor type", ["anchor"], registry=self.registry
        )
        self.correction_warnings_total = Counter(
            "correction_warnings_total", "Correction warnings by code", ["code"], registry=self.registry
        )

    def _record_errors(self, errors) -> None:
        for message in errors or []:
            self.validation_errors_total.labels(code=_error_code(message)).inc()

    def record_window(self, result: "WindowResult") -> None:
        if result.pipeline is None:
            return
        pipeline_result = result.pipeline
        self.windows_total.labels(result=pipeline_result.reason).inc()
        self.segments_consumed_total.inc(result.segments_consumed)
        self.segments_dropped_total.inc(len(result.dropped_segments))
        if result.dropped_segments:
            self.forced_advances_total.inc()
        bucket = "failed" if not pipeline_result.ok else ("1" if pipeline_result.attempts <= 1 else "2")
        self.window_attempts.labels(bucket=bucket).inc()
        self._record_errors(pipeline_result.report.log_summary())
        if result.correction is not None:
            self.record_correction(result.correction, result.classified_edits)

    def record_correction(self, corr_result: "PipelineResult", classified_edits=()) -> None:
        self.correction_total.labels(result=corr_result.reason).inc()
        for edit in classified_edits or ():
            self.correction_edits_total.labels(anchor=edit.anchor).inc()
        for message in corr_result.report.warning_summary() or ():
            self.correction_warnings_total.labels(code=_error_code(message)).inc()
        self._record_errors(corr_result.report.log_summary())

    def record_retrieval(self, result: "RetrievalResult") -> None:
        if result.debug.get("bypass"):
            self.retrieval_bypass_total.inc()
        if result.not_found:
            self.retrieval_not_found_total.inc()
        self.retrieval_kept_chars.observe(float(result.debug.get("kept_chars", 0)))

    def record_cards(self, result: "PipelineResult") -> None:
        coverage = (result.data or {}).get("coverage") or {}
        sufficient = str(bool(coverage.get("sufficient"))).lower()
        self.cards_sufficient_total.labels(sufficient=sufficient).inc()
        self.sub_calls_total.inc(result.sub_calls)
        self.dropped_cards_total.inc(result.dropped_cards)
        self.cards_sub_calls_total.inc(result.sub_calls)
        self.cards_sub_calls.observe(float(result.sub_calls))
        self.cards_sub_failed_total.inc(result.sub_failed)
        self.cards_dropped_total.inc(result.dropped_cards)
        self.cards_difficulty_calibrated_total.inc(int(result.difficulty_calibrated))
        self._record_errors(result.report.log_summary())

    def render(self) -> str:
        return generate_latest(self.registry).decode("utf-8")

    def snapshot(self) -> dict:
        output: dict = {}
        for metric in self.registry.collect():
            key = f"{metric.name}_total" if metric.name in TOTAL_FAMILIES else metric.name
            if metric.type == "histogram":
                output[key] = {
                    "count": sum(s.value for s in metric.samples if s.name.endswith("_count")),
                    "sum": sum(s.value for s in metric.samples if s.name.endswith("_sum")),
                }
                continue
            value: dict | float = {}
            for sample in metric.samples:
                if sample.name.endswith("_created"):
                    continue
                if sample.labels:
                    value[next(iter(sample.labels.values()))] = sample.value
                else:
                    value = sample.value
            output[key] = value
        return output
