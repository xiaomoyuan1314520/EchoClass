"""PCM/VAD 分块适配器：只产出带真实时间戳的音频块，不感知任何窗口概念。

- 分块按静音/VAD 切，目标 0.5~8 秒；没有 VAD 时退化为固定 5 秒。
- 时间原点取首帧到达时刻，使用单调时钟；断流重连不重置原点。
- v1 单麦克风无声道分离，speaker 恒为空。
"""
from __future__ import annotations

import math
import tempfile
import time
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

DEFAULT_SAMPLE_RATE = 16000
DEFAULT_SAMPLE_WIDTH = 2
DEFAULT_CHANNELS = 1


@dataclass(frozen=True)
class AudioChunk:
    chunk_id: str
    start_ts: float
    end_ts: float
    speaker: str
    wav_path: Path


@dataclass(frozen=True)
class VadConfig:
    min_chunk: float = 0.5
    max_chunk: float = 8.0
    silence_threshold: int = 256
    silence_run: float = 0.2
    sample_rate: int = DEFAULT_SAMPLE_RATE
    sample_width: int = DEFAULT_SAMPLE_WIDTH
    channels: int = DEFAULT_CHANNELS
    adaptive: bool = False
    noise_margin: float = 2.2
    max_noise_floor: float = 1800.0
    noise_alpha: float = 0.12


class AudioSource:
    """把连续 PCM 帧切成 AudioChunk。

    帧按到达顺序喂入；时间戳是相对首帧到达时刻的单调秒数。
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 vad: VadConfig | None = None,
                 fallback_chunk: float = 5.0,
                 speaker: str = "",
                 vad_fn: Callable[[bytes], bool] | None = None) -> None:
        self._clock = clock
        self._vad = vad
        self._fallback_chunk = fallback_chunk
        self._speaker = speaker
        self._vad_fn = vad_fn
        self._origin: float | None = None
        self._buffer = bytearray()
        self._chunk_start: float | None = None
        self._silence_start: float | None = None
        self._seq = 0
        self._noise_floor: float | None = None
        self._frames_seen = 0
        self._has_speech = False
        self._pre_roll = b""
        self._tmp = tempfile.TemporaryDirectory(prefix="echoclass_pcm_")
        self._dir = Path(self._tmp.name)
        self._sample_rate = vad.sample_rate if vad else DEFAULT_SAMPLE_RATE
        self._sample_width = vad.sample_width if vad else DEFAULT_SAMPLE_WIDTH
        self._channels = vad.channels if vad else DEFAULT_CHANNELS

    @property
    def speaker(self) -> str:
        return self._speaker

    def _now(self) -> float:
        now = self._clock()
        if self._origin is None:
            self._origin = now
        return now - self._origin

    def _frame_duration(self, frame: bytes) -> float:
        unit = self._sample_width * self._channels
        if unit <= 0 or self._sample_rate <= 0:
            return 0.0
        return (len(frame) / unit) / self._sample_rate

    @staticmethod
    def _frame_rms(frame: bytes) -> float:
        usable = len(frame) - (len(frame) % 2)
        if usable <= 0:
            return 0.0
        samples = array("h")
        samples.frombytes(frame[:usable])
        total = sum(s * s for s in samples)
        return math.sqrt(total / len(samples))

    def _is_silence(self, frame: bytes) -> bool:
        if not frame:
            return True
        if self._vad_fn is not None:
            return bool(self._vad_fn(frame))
        if self._vad is None or self._sample_width != 2:
            return not any(frame)
        if not self._vad.adaptive:
            peak = 0
            for i in range(0, len(frame) - 1, 2):
                sample = int.from_bytes(frame[i:i + 2], "little", signed=True)
                peak = max(peak, abs(sample))
            return peak <= self._vad.silence_threshold

        rms = self._frame_rms(frame)
        self._frames_seen += 1
        alpha = self._vad.noise_alpha
        cap = self._vad.max_noise_floor
        if self._noise_floor is None:
            self._noise_floor = min(rms, cap)
            return True
        threshold = max(float(self._vad.silence_threshold), self._noise_floor * self._vad.noise_margin)
        is_silent = rms <= threshold
        if is_silent or self._frames_seen <= 5:
            target = min(rms, cap)
            self._noise_floor = min(cap, (1.0 - alpha) * self._noise_floor + alpha * target)
        return is_silent

    def push(self, frame: bytes, *, is_silence: bool | None = None) -> list[AudioChunk]:
        if not frame:
            return []
        now = self._now()
        frame_end = now + self._frame_duration(frame)
        silent = self._is_silence(frame) if is_silence is None else bool(is_silence)

        if self._vad is not None and not self._has_speech:
            if silent:
                # 保留最近 1 帧静音作为人声前导预卷，不计入空白时长、不空转送检
                self._pre_roll = bytes(frame)
                return []
            self._has_speech = True
            if self._pre_roll:
                self._chunk_start = max(0.0, now - self._frame_duration(self._pre_roll))
                self._buffer.extend(self._pre_roll)
                self._pre_roll = b""
            else:
                self._chunk_start = now
        elif self._chunk_start is None:
            self._chunk_start = now

        if silent:
            if self._silence_start is None:
                self._silence_start = now
        else:
            self._silence_start = None
        self._buffer.extend(frame)

        duration = frame_end - self._chunk_start
        should_emit = False
        end_ts = frame_end
        eps = 1e-9
        if self._vad is None:
            should_emit = duration >= self._fallback_chunk - eps
        else:
            if (silent and duration >= self._vad.min_chunk - eps
                    and self._silence_start is not None
                    and now - self._silence_start >= self._vad.silence_run - eps):
                should_emit = True
                end_ts = max(self._chunk_start + self._vad.min_chunk, self._silence_start)
            elif duration >= self._vad.max_chunk - eps:
                should_emit = True
        if not should_emit:
            return []
        return [self._emit(end_ts)]

    def flush(self) -> list[AudioChunk]:
        if self._vad is not None and not self._has_speech:
            self._buffer.clear()
            self._pre_roll = b""
            self._chunk_start = None
            self._silence_start = None
            return []
        if not self._buffer:
            return []
        return [self._emit(self._now() + self._frame_duration(bytes(self._buffer)))]

    def reconnect(self) -> None:
        """断流重连：丢弃未完成块，但保留首帧时间原点。"""
        self._buffer.clear()
        self._chunk_start = None
        self._silence_start = None
        self._has_speech = False
        self._pre_roll = b""

    def _emit(self, end_ts: float) -> AudioChunk:
        self._seq += 1
        start = self._chunk_start if self._chunk_start is not None else 0.0
        end = max(float(end_ts), start + 1e-6)
        path = self._dir / f"chunk_{self._seq:04d}.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(self._channels)
            wav.setsampwidth(self._sample_width)
            wav.setframerate(self._sample_rate)
            wav.writeframes(bytes(self._buffer))
        chunk = AudioChunk(
            chunk_id=f"c{self._seq:04d}",
            start_ts=start,
            end_ts=end,
            speaker=self._speaker,
            wav_path=path,
        )
        self._buffer.clear()
        self._chunk_start = None
        self._silence_start = None
        self._has_speech = False
        self._pre_roll = b""
        return chunk

    def close(self) -> None:
        self._tmp.cleanup()

    def __enter__(self) -> AudioSource:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
