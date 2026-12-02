"""窗口调度：节拍触发、预算选段、水位线提交与积压淘汰。

now_ts 必须与 Segment.start_ts 同一时间基准（相对首帧到达时刻的秒数），
不要传 time.monotonic() 的原始值。调度层不切音频、不丢片段：
window_start/window_end 由选中段的 min(start_ts)/max(end_ts) 决定。
强制推进只用于“连续失败导致无法排空”，不用于正常积压；正常积压靠连续 tick 逐窗排空。
"""
from __future__ import annotations

import copy
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Iterable, Literal

from . import pipeline
from .asr import Segment, SegmentQueue
from .client import OpenAIClient
from .correction import (ClassifiedEdit, apply_edits_to_notes_display,
                         apply_edits_to_segments, classify_edits)
from .pipeline import PipelineResult

WINDOW_SECONDS = 30.0
WINDOW_CHAR_BUDGET = 1200
HOP_SECONDS = 30.0
FORCE_ADVANCE_CHAR_FACTOR = 3
FORCE_ADVANCE_AFTER_FAILURES = 3
MAX_LOG_ENTRIES = 200
DEFAULT_FIRST_WINDOW_MIN_SEGMENTS = 2
DEFAULT_FIRST_WINDOW_MIN_SECONDS = 8.0
DEFAULT_FIRST_WINDOW_MAX_WAIT = 8.0

REASON_LEVEL = {
    "degraded": "degraded",
    "api_error": "error",
    "invalid": "error",
}


@dataclass(frozen=True)
class Banner:
    level: Literal["degraded", "error", "dropped"]
    message: str
    seq_range: tuple[int, int] | None


@dataclass(frozen=True)
class SchedulerLogEntry:
    level: Literal["error", "warning"]
    seq_range: tuple[int, int] | None
    window_start: float | None
    window_end: float | None
    errors: tuple[str, ...]
    message: str
    attempts: int


@dataclass(frozen=True)
class WindowResult:
    window_start: float | None = None
    window_end: float | None = None
    seq_range: tuple[int, int] | None = None
    watermark_before: int = 0
    watermark_after: int = 0
    segments_attempted: int = 0
    segments_consumed: int = 0
    pipeline: PipelineResult | None = None
    banners: tuple[Banner, ...] = ()
    dropped_segments: tuple[Segment, ...] = ()
    logs: tuple[SchedulerLogEntry, ...] = ()
    correction: PipelineResult | None = None
    classified_edits: tuple[ClassifiedEdit, ...] = ()
    display_segments: tuple[dict, ...] = ()
    display_data: dict | None = None

    @property
    def data(self) -> dict | None:
        return self.pipeline.data if self.pipeline else None


@dataclass(frozen=True)
class SchedulerStats:
    windows_ok: int = 0
    windows_failed: int = 0
    segments_consumed: int = 0
    segments_dropped: int = 0
    forced_advances: int = 0


class WindowScheduler:
    """按 seq 水位线逐窗消费 SegmentQueue。"""

    def __init__(self, client: OpenAIClient, queue: SegmentQueue, *,
                 enable_correction: bool = False,
                 correction_client: OpenAIClient | None = None,
                 glossary: Iterable[str] = (),
                 first_window_min_segments: int = 1,
                 first_window_min_seconds: float = 0.0,
                 first_window_max_wait: float = 0.0) -> None:
        self._client = client
        self._queue = queue
        self._enable_correction = enable_correction
        self._correction_client = correction_client or client
        self._glossary = tuple(str(term).strip() for term in glossary if str(term).strip())
        self._first_min_segments = first_window_min_segments
        self._first_min_seconds = first_window_min_seconds
        self._first_max_wait = first_window_max_wait
        self._first_pending_since_ts: float | None = None
        self._prev_segments: tuple[Segment, ...] = ()
        self._watermark = 0
        self._last_emit_ts: float | None = None
        self._consecutive_failures = 0
        self._logs: deque[SchedulerLogEntry] = deque(maxlen=MAX_LOG_ENTRIES)
        self._logs_lock = threading.Lock()
        self._counts = {
            "windows_ok": 0,
            "windows_failed": 0,
            "segments_consumed": 0,
            "segments_dropped": 0,
            "forced_advances": 0,
        }

    @property
    def watermark(self) -> int:
        return self._watermark

    def stats(self) -> SchedulerStats:
        return SchedulerStats(**self._counts)

    def logs(self) -> tuple[SchedulerLogEntry, ...]:
        with self._logs_lock:
            return tuple(self._logs)

    def tick(self, now_ts: float, *, force: bool = False,
             stop_event: threading.Event | None = None) -> WindowResult | None:
        """节拍到达时消费一个预算窗口；未到节拍返回 None。

        now_ts 必须与 Segment.start_ts 同一时间基准。
        本方法同步阻塞（内部发起模型请求），不得在音频采集回调线程中直接调用，
        须由独立调度线程执行。
        """
        if not (force or self._last_emit_ts is None
                or now_ts - self._last_emit_ts >= HOP_SECONDS):
            return None

        before = self._watermark
        pending = [seg for seg in self._queue.all() if seg.seq > before]
        if not pending:
            self._first_pending_since_ts = None
            return WindowResult(watermark_before=before, watermark_after=before)

        if not force and self._last_emit_ts is None:
            if self._first_pending_since_ts is None:
                self._first_pending_since_ts = now_ts
            pending_span = max(0.0, pending[-1].end_ts - pending[0].start_ts)
            waited = max(0.0, now_ts - self._first_pending_since_ts)
            ready = (
                len(pending) >= max(1, self._first_min_segments)
                or (self._first_min_seconds > 0 and pending_span >= self._first_min_seconds)
                or (self._first_max_wait > 0 and waited >= self._first_max_wait)
            )
            if not ready:
                return WindowResult(watermark_before=before, watermark_after=before)

        selected = self._select(pending)
        seq_range = (selected[0].seq, selected[-1].seq)
        window_start = min(seg.start_ts for seg in selected)
        window_end = max(seg.end_ts for seg in selected)
        context = self._prev_segments[-5:]
        corr_result: PipelineResult | None = None
        if self._enable_correction:
            with ThreadPoolExecutor(max_workers=2) as pool:
                recon_future = pool.submit(
                    pipeline.recon_window,
                    self._client, window_start, window_end, self._queue.payloads(selected),
                    stop_event=stop_event,
                )
                corr_future = pool.submit(
                    pipeline.correct_window,
                    self._correction_client, selected,
                    context=context, glossary=self._glossary, stop_event=stop_event,
                )
                result = recon_future.result()
                corr_result = corr_future.result()
        else:
            result = pipeline.recon_window(
                self._client, window_start, window_end, self._queue.payloads(selected),
                stop_event=stop_event,
            )
        self._last_emit_ts = now_ts
        self._first_pending_since_ts = None

        after = before
        consumed = 0
        banners: list[Banner] = []
        logs: list[SchedulerLogEntry] = []
        dropped: tuple[Segment, ...] = ()
        classified: tuple[ClassifiedEdit, ...] = ()
        display_segments: tuple[dict, ...] = ()
        display_data: dict | None = None

        if corr_result is not None:
            if corr_result.ok and corr_result.data is not None:
                raw_edits = corr_result.data.get("edits") or []
                classified = tuple(classify_edits(
                    raw_edits,
                    glossary=self._glossary,
                    context_texts=[s.raw_text for s in context],
                    segment_texts=[s.raw_text for s in selected],
                ))
                anchored_map = apply_edits_to_segments(selected, classified, mode="anchored_only")
                if anchored_map:
                    self._queue.apply_anchored_texts(anchored_map)
                display_map = apply_edits_to_segments(selected, classified, mode="display")
                display_segments = tuple(
                    {
                        "seq": s.seq,
                        "start_ts": s.start_ts,
                        "end_ts": s.end_ts,
                        "speaker": s.speaker,
                        "raw_text": s.raw_text,
                        "text": display_map.get(s.seq, s.raw_text),
                    }
                    for s in selected
                )
                if result.ok and result.data is not None:
                    display_data = apply_edits_to_notes_display(
                        result.data, classified, raw_segments=selected,
                    )
            else:
                # 纠错失败原文直通、只写脱敏 warning 日志，绝不出降级横幅。
                corr_entry = SchedulerLogEntry(
                    "warning", seq_range, window_start, window_end,
                    corr_result.report.log_summary(), f"correction_{corr_result.reason}", corr_result.attempts,
                )
                logs.append(corr_entry)
                with self._logs_lock:
                    self._logs.append(corr_entry)
                display_segments = tuple(
                    {
                        "seq": s.seq,
                        "start_ts": s.start_ts,
                        "end_ts": s.end_ts,
                        "speaker": s.speaker,
                        "raw_text": s.raw_text,
                        "text": s.raw_text,
                    }
                    for s in selected
                )
                if result.ok and result.data is not None:
                    display_data = copy.deepcopy(result.data)

        if result.ok:
            self._consecutive_failures = 0
            after = selected[-1].seq
            consumed = len(selected)
            self._counts["windows_ok"] += 1
            self._counts["segments_consumed"] += consumed
            self._prev_segments = tuple((list(self._prev_segments) + list(selected))[-5:])
        else:
            self._consecutive_failures += 1
            self._counts["windows_failed"] += 1
            level = REASON_LEVEL.get(result.reason, "error")
            banners.append(Banner(level, result.message or "", seq_range))
            entry = SchedulerLogEntry(
                "error", seq_range, window_start, window_end,
                result.report.log_summary(), result.message or "", result.attempts,
            )
            logs.append(entry)
            with self._logs_lock:
                self._logs.append(entry)

            if self._should_force(pending):
                dropped, after = self._force_advance(pending, after)
                self._consecutive_failures = 0
                self._counts["forced_advances"] += 1
                self._counts["segments_dropped"] += len(dropped)
                drop_range = (dropped[0].seq, dropped[-1].seq) if dropped else None
                drop_start = dropped[0].start_ts if dropped else window_start
                drop_end = dropped[-1].end_ts if dropped else window_end
                drop_message = f"已丢弃 {len(dropped)} 个未重构片段以避免积压"
                banners.append(Banner("dropped", drop_message, drop_range))
                drop_entry = SchedulerLogEntry(
                    "warning", drop_range, drop_start, drop_end,
                    (), drop_message, 0,
                )
                logs.append(drop_entry)
                with self._logs_lock:
                    self._logs.append(drop_entry)

        self._watermark = after
        return WindowResult(
            window_start=window_start,
            window_end=window_end,
            seq_range=seq_range,
            watermark_before=before,
            watermark_after=after,
            segments_attempted=len(selected),
            segments_consumed=consumed,
            pipeline=result,
            banners=tuple(banners),
            dropped_segments=dropped,
            logs=tuple(logs),
            correction=corr_result,
            classified_edits=classified,
            display_segments=display_segments,
            display_data=display_data,
        )

    @staticmethod
    def _select(pending: list[Segment]) -> list[Segment]:
        first = pending[0]
        selected = [first]
        chars = len(first.text)
        for seg in pending[1:]:
            span = seg.end_ts - first.start_ts
            if span > WINDOW_SECONDS or chars + len(seg.text) > WINDOW_CHAR_BUDGET:
                break
            selected.append(seg)
            chars += len(seg.text)
        return selected

    def _should_force(self, pending: list[Segment]) -> bool:
        if self._consecutive_failures < FORCE_ADVANCE_AFTER_FAILURES:
            return False
        chars = sum(len(seg.text) for seg in pending)
        span = pending[-1].end_ts - pending[0].start_ts
        char_over = chars > FORCE_ADVANCE_CHAR_FACTOR * WINDOW_CHAR_BUDGET
        span_over = span > FORCE_ADVANCE_CHAR_FACTOR * WINDOW_SECONDS
        return char_over or (span_over and chars > WINDOW_CHAR_BUDGET)

    @staticmethod
    def _force_advance(pending: list[Segment], watermark: int) -> tuple[tuple[Segment, ...], int]:
        newest = pending[-1]
        if (len(pending) == 1 or len(newest.text) > WINDOW_CHAR_BUDGET
                or newest.end_ts - newest.start_ts > WINDOW_SECONDS):
            return tuple(pending), newest.seq

        chars = len(newest.text)
        keep_from = len(pending) - 1
        for index in range(len(pending) - 2, -1, -1):
            seg = pending[index]
            span = newest.end_ts - seg.start_ts
            next_chars = chars + len(seg.text)
            if span > WINDOW_SECONDS or next_chars > WINDOW_CHAR_BUDGET:
                break
            chars = next_chars
            keep_from = index
        dropped = tuple(pending[:keep_from])
        return dropped, (dropped[-1].seq if dropped else watermark)
