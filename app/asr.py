"""ASR 采集核心：转写、真实时间戳 segment、跨窗口去重与统计。

- v1 单麦克风无声道分离，speaker 恒为空；不假装做说话人分离。
- start_ts 以首帧到达时刻为 0 点，使用单调时钟；断流重连不重置时间原点。
- 跨窗口去重只在这里做：单向尾部→头部判定，时间差 ≤ 1 秒才算边界重叠。
- 去重观察窗写死：最近 90 秒（窗口 3 倍），数量上限 256 条作内存兜底；
  先按时间淘汰，再按数量截断。
- 只通过注入的 transcribe_chunk 调用模型；缺 Key / 接口错误走通知与统计，不抛崩。
"""
from __future__ import annotations

import inspect
import re
import threading
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, Protocol

from .audio_source import AudioChunk
from .client import ApiError, DegradedMode

DEDUP_WINDOW_SECONDS = 90.0
DEDUP_MAX_SEGMENTS = 256
MIN_DEDUP_CHARS = 8
MAX_LENGTH_RATIO = 0.3
MAX_TIME_GAP = 1.0


class Transcriber(Protocol):
    def transcribe_chunk(self, wav_path: str | Path, language: str = "zh") -> str:
        ...


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _is_boundary_overlap(a: str, b: str) -> bool:
    """a 末尾 k 字 == b 开头 k 字，且长度接近；短句不参与。"""
    if len(a) < MIN_DEDUP_CHARS or len(b) < MIN_DEDUP_CHARS:
        return False
    max_len = max(len(a), len(b))
    if abs(len(a) - len(b)) > MAX_LENGTH_RATIO * max_len:
        return False
    for k in range(min(len(a), len(b)), MIN_DEDUP_CHARS - 1, -1):
        if a[-k:] == b[:k]:
            return True
    return False


@dataclass(frozen=True)
class Segment:
    seq: int
    chunk_id: str
    start_ts: float
    end_ts: float
    speaker: str
    text: str
    fingerprint: str
    raw_text: str = ""

    def __post_init__(self) -> None:
        if not self.raw_text:
            object.__setattr__(self, "raw_text", self.text)

    def to_payload(self) -> dict:
        """只输出调度层 recon_window 需要的四个字段，始终使用原始转写 raw_text 供 R4 校验。"""
        return {
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "speaker": self.speaker,
            "text": self.raw_text,
        }

    def to_slice(self, slice_id: str) -> dict:
        """输出课后 RAG 与卡片使用的切片结构，仅含应用有锚补丁后的 text。"""
        return {
            "id": slice_id,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "speaker": self.speaker,
            "text": self.text,
        }


@dataclass(frozen=True)
class DegradedNotice:
    chunk_id: str
    kind: str
    user_message: str


@dataclass(frozen=True)
class ASRStats:
    received: int = 0
    emitted: int = 0
    deduped: int = 0
    dropped_empty: int = 0
    degraded: int = 0
    errors: int = 0


@dataclass
class SegmentQueue:
    items: deque[Segment] = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def append(self, segment: Segment) -> None:
        with self._lock:
            self.items.append(segment)

    def all(self) -> list[Segment]:
        with self._lock:
            return list(self.items)

    def between(self, start_ts: float, end_ts: float) -> list[Segment]:
        """取出与该时间段相交的片段，不切音频、不丢片段。"""
        with self._lock:
            return [s for s in self.items if s.end_ts > start_ts and s.start_ts <= end_ts]

    @staticmethod
    def bounds(segments: Iterable[Segment]) -> tuple[float, float] | None:
        """调度层用选中片段的真实边界拼 WINDOW 头。"""
        items = list(segments)
        if not items:
            return None
        return min(s.start_ts for s in items), max(s.end_ts for s in items)

    @staticmethod
    def payloads(segments: Iterable[Segment]) -> list[dict]:
        return [s.to_payload() for s in segments]

    def apply_anchored_texts(self, updated: dict[int, str]) -> int:
        """仅更新通过有锚纠错的片段 text，raw_text 保持原始转写不变。"""
        if not updated:
            return 0
        count = 0
        with self._lock:
            new_items: deque[Segment] = deque()
            for seg in self.items:
                if seg.seq in updated and updated[seg.seq] != seg.text:
                    new_items.append(replace(seg, text=updated[seg.seq]))
                    count += 1
                else:
                    new_items.append(seg)
            self.items = new_items
        return count


class ASRCollector:
    """把 AudioChunk 转成去重后的 Segment 队列。

    speaker 来自上游元数据；v1 上游恒为空字符串。
    """

    def __init__(self, *, transcriber: Transcriber,
                 language: str = "zh", release_chunks: bool = True,
                 hotwords: Iterable[str] = ()) -> None:
        self._transcriber = transcriber
        self._language = language
        self._release_chunks = release_chunks
        self._hotwords = tuple(str(w).strip() for w in hotwords if str(w).strip())
        self._hotwords_prompt = " ".join(self._hotwords)
        try:
            sig = inspect.signature(transcriber.transcribe_chunk)
            self._supports_prompt = (
                "prompt" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except (TypeError, ValueError):
            self._supports_prompt = False
        self._queue = SegmentQueue()
        self._recent: deque[Segment] = deque()
        self._notices: list[DegradedNotice] = []
        self._counts = {
            "received": 0,
            "emitted": 0,
            "deduped": 0,
            "dropped_empty": 0,
            "degraded": 0,
            "errors": 0,
        }

    @property
    def queue(self) -> SegmentQueue:
        return self._queue

    def stats(self) -> ASRStats:
        return ASRStats(**self._counts)

    def notices(self) -> list[DegradedNotice]:
        return list(self._notices)

    def ingest(self, chunk: AudioChunk) -> Segment | None:
        self._counts["received"] += 1
        try:
            if self._hotwords_prompt and self._supports_prompt:
                raw = self._transcriber.transcribe_chunk(
                    chunk.wav_path, language=self._language, prompt=self._hotwords_prompt,
                )
            else:
                raw = self._transcriber.transcribe_chunk(chunk.wav_path, language=self._language)
        except DegradedMode as exc:
            self._counts["degraded"] += 1
            self._notices.append(DegradedNotice(chunk.chunk_id, "degraded", exc.user_message))
            return None
        except ApiError as exc:
            self._counts["errors"] += 1
            self._notices.append(
                DegradedNotice(chunk.chunk_id, "error", f"语音识别接口异常：{exc.status}")
            )
            return None
        finally:
            if self._release_chunks:
                try:
                    chunk.wav_path.unlink(missing_ok=True)
                except OSError:
                    pass

        text = str(raw or "").strip()
        key = _normalize(text)
        if not key:
            self._counts["dropped_empty"] += 1
            return None

        candidate = Segment(
            seq=0,
            chunk_id=chunk.chunk_id,
            start_ts=chunk.start_ts,
            end_ts=chunk.end_ts,
            speaker=chunk.speaker or "",
            text=text,
            fingerprint=key,
        )
        if self._is_duplicate(candidate):
            self._counts["deduped"] += 1
            return None

        emitted = replace(candidate, seq=self._counts["emitted"] + 1)
        self._queue.append(emitted)
        self._recent.append(emitted)
        self._prune_recent(emitted.end_ts)
        self._counts["emitted"] += 1
        return emitted

    def _is_duplicate(self, candidate: Segment) -> bool:
        for prev in reversed(self._recent):
            gap = candidate.start_ts - prev.end_ts
            if gap > MAX_TIME_GAP:
                break
            if _is_boundary_overlap(prev.fingerprint, candidate.fingerprint):
                return True
        return False

    def _prune_recent(self, now_ts: float) -> None:
        cutoff = now_ts - DEDUP_WINDOW_SECONDS
        while self._recent and self._recent[0].end_ts < cutoff:
            self._recent.popleft()
        while len(self._recent) > DEDUP_MAX_SEGMENTS:
            self._recent.popleft()
