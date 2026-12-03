"""进程装配：只做接线与生命周期，不写业务逻辑。

线程边界：
- T1 采集线程：AudioSource.push 循环，只做分块与入队，禁止调用 tick。
- T2 调度线程：按节拍调 tick()（阻塞调用），拿到 WindowResult 后调 metrics 记录，
  再投递到推送队列；禁止读麦克风。
- T3 推送线程：从队列取 view 数据推给前端（当前用回调/队列占位），
  不自行实现 WebSocket 协议。
/metrics 由部署层挂载 MetricsRecorder.render() 文本，本模块不起 HTTP server。
"""
from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable

from . import pipeline
from .asr import ASRCollector, ASRStats, DegradedNotice, Segment
from .audio_source import AudioSource
from .client import ChatOptions, OpenAIClient, build_clients
from .metrics import MetricsRecorder
from .scheduler import (DEFAULT_FIRST_WINDOW_MAX_WAIT,
                        DEFAULT_FIRST_WINDOW_MIN_SECONDS,
                        DEFAULT_FIRST_WINDOW_MIN_SEGMENTS, WindowResult,
                        WindowScheduler)
from .settings import Endpoint, Settings


def _key_reason(label: str, endpoint: Endpoint) -> str | None:
    if endpoint.has_key:
        return None
    hint = f"（请配置 {endpoint.api_key_env}）" if endpoint.api_key_env else ""
    return f"{label} 缺少访问凭据{hint}"


class Service:
    def __init__(self, *, llm_client: OpenAIClient, asr_client: OpenAIClient,
                 source: AudioSource, collect: ASRCollector,
                 push_callback: Callable[[dict], None] | None = None,
                 segment_callback: Callable[[Segment], None] | None = None,
                 enable_correction: bool = False,
                 glossary: tuple[str, ...] | list[str] = (),
                 first_window_min_segments: int = DEFAULT_FIRST_WINDOW_MIN_SEGMENTS,
                 first_window_min_seconds: float = DEFAULT_FIRST_WINDOW_MIN_SECONDS,
                 first_window_max_wait: float = DEFAULT_FIRST_WINDOW_MAX_WAIT) -> None:
        self._llm_client = llm_client
        self._asr_client = asr_client
        self._collect = collect
        self._scheduler = WindowScheduler(
            llm_client, collect.queue,
            enable_correction=enable_correction, glossary=glossary,
            first_window_min_segments=first_window_min_segments,
            first_window_min_seconds=first_window_min_seconds,
            first_window_max_wait=first_window_max_wait,
        )
        self._source = source
        self._warmup_state = "pending"
        self._warmup_warning: str | None = None
        self.metrics = MetricsRecorder()
        self._frame_queue: queue.Queue[bytes] = queue.Queue()
        self._view_queue: queue.Queue[dict] = queue.Queue()
        self.delivered: list[dict] = []
        self._push_callback = push_callback or self.delivered.append
        self._segment_callback = segment_callback
        self._reasons: list[str] = []
        self._origin: float | None = None

        self._stop_capture = threading.Event()
        self._stop_scheduler = threading.Event()
        self._stop_push = threading.Event()
        self._inflight_deadline: float | None = None
        self._threads = [
            threading.Thread(target=self._capture_loop, name="echoclass-capture", daemon=True),
            threading.Thread(target=self._scheduler_loop, name="echoclass-scheduler", daemon=True),
            threading.Thread(target=self._push_loop, name="echoclass-push", daemon=True),
        ]
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for thread in self._threads:
            thread.start()

    def stop(self, timeout: float | None = None, *, flush: bool = False) -> None:
        if not self._started:
            return
        self._stop_capture.set()
        capture_timeout = 10.0 if timeout is None else timeout
        self._join(0, capture_timeout)
        if flush:
            self.flush_audio()
        # 先让调度线程优雅退场，再单线程做一次尾段强制重构，杜绝并发 tick 导致 ApiError(0)
        self._stop_scheduler.set()
        inflight_deadline = self._inflight_deadline
        remaining = max(0.0, inflight_deadline - time.monotonic()) if inflight_deadline is not None else 0.0
        base_sched_timeout = (pipeline.RECON_BUDGET + 1.0) if timeout is None else timeout
        sched_timeout = max(base_sched_timeout, remaining + 1.0)
        self._join(1, sched_timeout)
        if flush and any(seg.seq > self._scheduler.watermark for seg in self._collect.queue.all()):
            now_ts = 0.0 if self._origin is None else time.monotonic() - self._origin
            try:
                result = self._scheduler.tick(now_ts, force=True, stop_event=None)
            except Exception:  # noqa: BLE001
                result = None
            if result is not None and result.pipeline is not None:
                self.metrics.record_window(result)
                self._view_queue.put(self._to_view(result))
        self._stop_push.set()
        push_timeout = 10.0 if timeout is None else timeout
        self._join(2, push_timeout)
        self._source.close()

    def feed_pcm(self, frame: bytes) -> None:
        if not frame:
            return
        if self._origin is None:
            self._origin = time.monotonic()
        self._frame_queue.put(frame)

    def _emit_segment(self, seg: Segment | None) -> None:
        if seg is not None and self._segment_callback is not None:
            try:
                self._segment_callback(seg)
            except Exception:  # noqa: BLE001
                pass

    def flush_audio(self) -> None:
        """把当前采集缓冲区内不足整块的尾音频刷出并送入 ASR。"""
        flush_fn = getattr(self._source, "flush", None)
        if not callable(flush_fn):
            return
        for chunk in flush_fn():
            self._emit_segment(self._collect.ingest(chunk))

    def reconnect_audio(self) -> None:
        """断流重连代理：重置未完成块并保持时间原点不变。"""
        reconnect_fn = getattr(self._source, "reconnect", None)
        if callable(reconnect_fn):
            reconnect_fn()

    def segments(self) -> list[Segment]:
        return self._collect.queue.all()

    def asr_stats(self) -> ASRStats:
        return self._collect.stats()

    def asr_notices(self) -> list[DegradedNotice]:
        return self._collect.notices()

    def healthz(self) -> dict:
        llm_ep = getattr(self._llm_client, "endpoint", None)
        asr_ep = getattr(self._asr_client, "endpoint", None)
        if isinstance(llm_ep, Endpoint) and isinstance(asr_ep, Endpoint):
            reasons = [
                reason
                for reason in (_key_reason("LLM", llm_ep), _key_reason("ASR", asr_ep))
                if reason
            ]
        else:
            reasons = list(self._reasons)
        return {
            "degraded": bool(reasons),
            "reason": "; ".join(reasons) if reasons else None,
            "threads": {thread.name: thread.is_alive() for thread in self._threads},
            "watermark": self._scheduler.watermark,
            "queued_views": self._view_queue.qsize(),
            "warmup_state": self._warmup_state,
            "warmup_warning": self._warmup_warning,
        }

    def export_metrics(self) -> str:
        return self.metrics.render()

    def _join(self, index: int, timeout: float) -> None:
        thread = self._threads[index]
        if thread.is_alive():
            thread.join(timeout=timeout)

    def _capture_loop(self) -> None:
        while not self._stop_capture.is_set():
            try:
                frame = self._frame_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            for chunk in self._source.push(frame):
                self._emit_segment(self._collect.ingest(chunk))

    def _warmup(self) -> None:
        opts = ChatOptions(
            max_tokens=1, timeout_sec=120.0, max_retries=0, json_mode=False,
            cancel_event=self._stop_scheduler,
        )
        last_error: Exception | None = None
        for _ in range(2):
            if self._stop_scheduler.is_set():
                return
            try:
                self._llm_client.chat([{"role": "user", "content": "ping"}], opts)
                self._warmup_state = "ready"
                return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
        self._warmup_state = "failed"
        self._warmup_warning = f"warmup failed: {type(last_error).__name__}"

    def _scheduler_loop(self) -> None:
        self._warmup()
        while not self._stop_scheduler.is_set():
            now_ts = 0.0 if self._origin is None else time.monotonic() - self._origin
            self._inflight_deadline = time.monotonic() + pipeline.RECON_BUDGET
            try:
                result = self._scheduler.tick(now_ts, stop_event=self._stop_scheduler)
            finally:
                self._inflight_deadline = None
            if result is not None and result.pipeline is not None:
                self.metrics.record_window(result)
                self._view_queue.put(self._to_view(result))
            if self._stop_scheduler.wait(0.05):
                break

    def _push_loop(self) -> None:
        while True:
            try:
                view = self._view_queue.get(timeout=0.05)
            except queue.Empty:
                if self._stop_push.is_set():
                    return
                continue
            self._push_callback(view)

    @staticmethod
    def _to_view(result: WindowResult) -> dict:
        view = {
            "window_start": result.window_start,
            "window_end": result.window_end,
            "seq_range": result.seq_range,
            "data": result.data,
            "banners": [
                {"level": banner.level, "message": banner.message, "seq_range": banner.seq_range}
                for banner in result.banners
            ],
        }
        if result.correction is not None:
            view["display_segments"] = list(result.display_segments)
            view["display_data"] = result.display_data
        return view


def build_service(settings: Settings, *, llm_client: OpenAIClient | None = None,
                  asr_client: OpenAIClient | None = None,
                  source: AudioSource | None = None,
                  push_callback: Callable[[dict], None] | None = None,
                  segment_callback: Callable[[Segment], None] | None = None,
                  enable_correction: bool = False,
                  glossary: tuple[str, ...] | list[str] = (),
                  first_window_min_segments: int = DEFAULT_FIRST_WINDOW_MIN_SEGMENTS,
                  first_window_min_seconds: float = DEFAULT_FIRST_WINDOW_MIN_SECONDS,
                  first_window_max_wait: float = DEFAULT_FIRST_WINDOW_MAX_WAIT) -> Service:
    """装配服务；缺 Key 不抛异常，healthz 会标记 degraded。"""
    client_llm, client_asr = build_clients(settings.llm, settings.asr)
    llm_client = llm_client or client_llm
    asr_client = asr_client or client_asr
    source = source or AudioSource(speaker="")
    collect = ASRCollector(transcriber=asr_client, hotwords=glossary)
    service = Service(
        llm_client=llm_client,
        asr_client=asr_client,
        source=source,
        collect=collect,
        push_callback=push_callback,
        segment_callback=segment_callback,
        enable_correction=enable_correction,
        glossary=glossary,
        first_window_min_segments=first_window_min_segments,
        first_window_min_seconds=first_window_min_seconds,
        first_window_max_wait=first_window_max_wait,
    )
    service._reasons = [
        reason
        for reason in (_key_reason("LLM", settings.llm), _key_reason("ASR", settings.asr))
        if reason
    ]
    return service
