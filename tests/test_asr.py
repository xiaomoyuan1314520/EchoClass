"""ASR 采集层测试：VAD 分块、真实时间戳、严格去重、统计与降级。

运行： python tests/test_asr.py
"""
from __future__ import annotations

import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import payload, prompts, validators  # noqa: E402
from app.asr import ASRCollector, DEDUP_MAX_SEGMENTS, DEDUP_WINDOW_SECONDS, Segment  # noqa: E402
from app.audio_source import AudioChunk, AudioSource, VadConfig  # noqa: E402
from app.client import ApiError, DegradedMode  # noqa: E402

A_TEXT = "今天讲二次函数的开口方向和顶点坐标"
B_TEXT = "开口方向和顶点坐标我们接着看例题"


class FakeTranscriber:
    def __init__(self, outputs: list[str] | None = None, exc: Exception | None = None):
        self.outputs = list(outputs or [])
        self.exc = exc
        self.calls: list[tuple[Path, str]] = []

    def transcribe_chunk(self, wav_path: str | Path, language: str = "zh") -> str:
        self.calls.append((Path(wav_path), language))
        if self.exc is not None:
            raise self.exc
        index = min(len(self.calls) - 1, len(self.outputs) - 1)
        return self.outputs[index] if self.outputs else ""


def make_chunk(directory: str, chunk_id: str, start: float, end: float,
               speaker: str = "") -> AudioChunk:
    path = Path(directory) / f"{chunk_id}.wav"
    path.write_bytes(b"RIFF")
    return AudioChunk(chunk_id, start, end, speaker, path)


# ---------------------------------------------------------------- 分块
def test_audio_source_chunks_with_vad_and_fallback_origin() -> None:
    clock = [0.0]
    cfg = VadConfig(sample_rate=10000, min_chunk=0.5, max_chunk=8.0, silence_run=0.2)
    loud = b"\xff\x7f" * 1000
    silent = b"\x00\x00" * 1000
    with AudioSource(clock=lambda: clock[0], vad=cfg) as source:
        chunks: list[AudioChunk] = []
        for i in range(8):
            clock[0] = i * 0.1
            chunks += source.push(loud)
        for i in range(8, 11):
            clock[0] = i * 0.1
            chunks += source.push(silent)
        assert len(chunks) == 1, "静音触发后应切出一块"
        assert abs(chunks[0].start_ts - 0.0) < 1e-6
        assert 0.5 <= chunks[0].end_ts <= 1.0
        assert chunks[0].speaker == ""

        source.reconnect()
        for i in range(11, 16):
            clock[0] = i * 0.1
            chunks += source.push(loud)
        assert len(chunks) == 1, "重连不应重置时间原点或伪造新块"

    clock2 = [0.0]
    frame = b"\xff\x7f" * 1600
    with AudioSource(clock=lambda: clock2[0], vad=None, fallback_chunk=5.0) as source:
        fallback: list[AudioChunk] = []
        for i in range(100):
            clock2[0] = i * 0.1
            fallback += source.push(frame)
        assert len(fallback) == 2, "无 VAD 时应按固定时长切块"
        assert abs(fallback[0].start_ts - 0.0) < 1e-6
        assert abs(fallback[0].end_ts - 5.0) < 1e-6
        assert abs(fallback[1].start_ts - fallback[0].end_ts) < 1e-6


# ---------------------------------------------------------------- 调用层
def test_transcribe_uses_injected_client_only() -> None:
    with tempfile.TemporaryDirectory() as directory:
        chunk = make_chunk(directory, "c0001", 0.0, 3.0)
        fake = FakeTranscriber([" 今天讲二次函数 "])
        collector = ASRCollector(transcriber=fake)
        segment = collector.ingest(chunk)
        assert segment is not None
        assert segment.text == "今天讲二次函数"
        assert len(fake.calls) == 1
        assert fake.calls[0][1] == "zh"
        assert not chunk.wav_path.exists(), "转写后应释放临时音频"


# ---------------------------------------------------------------- 载荷契约
def test_segment_payload_matches_window_contract() -> None:
    no_speaker = Segment(1, "c0001", 0.0, 3.0, "", "今天讲二次函数", "今天讲二次函数")
    raw = payload.compose_window_input(0.0, 3.0, [no_speaker.to_payload()])
    assert raw.splitlines()[1] == "[0.0-3.0] 今天讲二次函数"
    assert validators.parse_segments(raw)[0][2] == "今天讲二次函数"

    with_speaker = Segment(2, "c0002", 3.0, 6.0, "老师", "接着看顶点公式", "接着看顶点公式")
    raw2 = payload.compose_window_input(3.0, 6.0, [with_speaker.to_payload()])
    assert raw2.splitlines()[1] == "[3.0-6.0] 老师: 接着看顶点公式"


# ---------------------------------------------------------------- 去重
def test_boundary_overlap_is_deduped() -> None:
    with tempfile.TemporaryDirectory() as directory:
        fake = FakeTranscriber([A_TEXT, B_TEXT])
        collector = ASRCollector(transcriber=fake)
        first = collector.ingest(make_chunk(directory, "c1", 0.0, 3.0))
        second = collector.ingest(make_chunk(directory, "c2", 2.8, 5.0))
        assert first is not None
        assert second is None, "尾部→头部重叠应被丢弃"
        assert len(collector.queue.all()) == 1


def test_repeat_after_gap_is_kept() -> None:
    with tempfile.TemporaryDirectory() as directory:
        fake = FakeTranscriber([A_TEXT, B_TEXT])
        collector = ASRCollector(transcriber=fake)
        first = collector.ingest(make_chunk(directory, "c1", 0.0, 3.0))
        second = collector.ingest(make_chunk(directory, "c2", 5.0, 7.0))
        assert first is not None
        assert second is not None, "超过 1 秒的相同文本视为刻意重复"
        assert len(collector.queue.all()) == 2


def test_different_or_short_texts_overlap_are_kept() -> None:
    with tempfile.TemporaryDirectory() as directory:
        fake = FakeTranscriber([
            A_TEXT,
            "学生问的完全是另一个问题我们记一下",
            "你好朋友",
            "朋友再见",
        ])
        collector = ASRCollector(transcriber=fake)
        chunks = [
            make_chunk(directory, "c1", 0.0, 3.0),
            make_chunk(directory, "c2", 2.8, 5.0),
            make_chunk(directory, "c3", 2.9, 3.2),
            make_chunk(directory, "c4", 3.0, 4.0),
        ]
        emitted = [collector.ingest(chunk) for chunk in chunks]
        assert all(segment is not None for segment in emitted)
        assert len(collector.queue.all()) == 4


# ---------------------------------------------------------------- 降级与错误
def test_missing_key_degrades_without_raising() -> None:
    with tempfile.TemporaryDirectory() as directory:
        fake = FakeTranscriber(exc=DegradedMode("语音识别服务暂不可用"))
        collector = ASRCollector(transcriber=fake)
        segment = collector.ingest(make_chunk(directory, "c1", 0.0, 3.0))
        assert segment is None
        assert collector.stats().degraded == 1
        notices = collector.notices()
        assert len(notices) == 1 and notices[0].kind == "degraded"
        assert "暂不可用" in notices[0].user_message
        assert len(collector.queue.all()) == 0


def test_api_error_is_recorded() -> None:
    with tempfile.TemporaryDirectory() as directory:
        fake = FakeTranscriber(exc=ApiError(503, "busy"))
        collector = ASRCollector(transcriber=fake)
        segment = collector.ingest(make_chunk(directory, "c1", 0.0, 3.0))
        assert segment is None
        assert collector.stats().errors == 1
        notices = collector.notices()
        assert len(notices) == 1 and notices[0].kind == "error"
        assert "503" in notices[0].user_message


# ---------------------------------------------------------------- 可迁移性
def test_asr_sources_are_portable() -> None:
    bad_words = tuple(prompts.FORBIDDEN_LITERALS) + (
        "base_url", "api_key", "model_name", "30.0", "30 秒", "30秒",
    )
    for relative in ("app/asr.py", "app/audio_source.py"):
        text = (ROOT / relative).read_text(encoding="utf-8").lower()
        for word in bad_words:
            assert word.lower() not in text, f"{relative} 含硬编码/窗口常量: {word}"


# ---------------------------------------------------------------- 统计
def test_stats_deduped_matches_drops() -> None:
    with tempfile.TemporaryDirectory() as directory:
        fake = FakeTranscriber([A_TEXT, B_TEXT, "第三句内容完全不同也得保留"])
        collector = ASRCollector(transcriber=fake)
        chunks = [
            make_chunk(directory, "c1", 0.0, 3.0),
            make_chunk(directory, "c2", 2.8, 5.0),
            make_chunk(directory, "c3", 5.2, 7.0),
        ]
        results = [collector.ingest(chunk) for chunk in chunks]
        dropped = len([item for item in results if item is None])
        assert dropped == 1
        assert collector.stats().deduped == dropped
        assert collector.stats().emitted == 2
        assert collector.stats().received == 3
        assert DEDUP_WINDOW_SECONDS == 90.0
        assert DEDUP_MAX_SEGMENTS == 256


def test_empty_text_is_dropped_and_counted() -> None:
    with tempfile.TemporaryDirectory() as directory:
        fake = FakeTranscriber(["", "   ", "有内容了"])
        collector = ASRCollector(transcriber=fake)
        chunks = [
            make_chunk(directory, "c1", 0.0, 1.0),
            make_chunk(directory, "c2", 1.1, 2.0),
            make_chunk(directory, "c3", 2.1, 3.0),
        ]
        results = [collector.ingest(chunk) for chunk in chunks]
        assert results[0] is None and results[1] is None
        assert results[2] is not None
        assert collector.stats().dropped_empty == 2
        assert collector.stats().emitted == 1
        assert collector.stats().received == 3


def test_segment_queue_concurrent_stress() -> None:
    import threading
    from app.asr import Segment, SegmentQueue

    queue = SegmentQueue()
    errors: list[Exception] = []
    done = threading.Event()

    def writer() -> None:
        try:
            for idx in range(1, 10001):
                queue.append(Segment(idx, f"c{idx}", float(idx), float(idx + 1), "", "片段", "片段"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    def reader() -> None:
        try:
            while not done.is_set():
                snap = queue.all()
                window = queue.between(0.0, 5000.0)
                assert isinstance(snap, list) and isinstance(window, list)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t_w = threading.Thread(target=writer)
    t_r = threading.Thread(target=reader)
    t_w.start()
    t_r.start()
    t_w.join(15)
    t_r.join(15)

    assert not errors, f"并发访问异常: {errors}"
    assert len(queue.all()) == 10000


def test_adaptive_vad_handles_classroom_background_noise() -> None:
    import math
    from app.audio_source import AudioSource, VadConfig

    now = [0.0]

    def clock() -> float:
        return now[0]

    def tone_pcm(amplitude: int, samples: int = 3200) -> bytes:
        # 200ms @ 16kHz 16-bit mono
        raw = bytearray()
        for i in range(samples):
            val = int(amplitude * math.sin(2.0 * math.pi * i / 32.0))
            raw.extend(val.to_bytes(2, "little", signed=True))
        return bytes(raw)

    # 教室环境持续 500 振幅底噪（远超默认 256 静音阈值），随后说话 4000 振幅，再回到 500 底噪
    src = AudioSource(
        clock=clock,
        vad=VadConfig(min_chunk=0.6, max_chunk=5.0, silence_run=0.4, adaptive=True),
    )
    try:
        chunks = []
        # 前 0.8s 空调底噪适应期
        for _ in range(4):
            chunks.extend(src.push(tone_pcm(500)))
            now[0] += 0.2
        # 说话 1.0s (4000 >> 500 * 2.2)
        for _ in range(5):
            chunks.extend(src.push(tone_pcm(4000)))
            now[0] += 0.2
        # 停顿 0.6s 回到 500 底噪，应触发静音切块（远早于 max_chunk=5.0s）
        for _ in range(3):
            chunks.extend(src.push(tone_pcm(500)))
            now[0] += 0.2
        assert len(chunks) >= 1, "抗噪自适应 VAD 应在说话后回归教室底噪时触发切块"
        assert chunks[-1].end_ts - chunks[-1].start_ts < 4.0
    finally:
        src.close()


def test_custom_vad_fn_overrides_builtin() -> None:
    from app.audio_source import AudioSource, VadConfig

    now = [0.0]
    src = AudioSource(
        clock=lambda: now[0],
        vad=VadConfig(min_chunk=0.4, max_chunk=6.0, silence_run=0.2),
        vad_fn=lambda frame: frame[:2] == b"\x00\x00",
    )
    try:
        chunks = []
        chunks.extend(src.push(b"\x10\x20" * 3200))
        now[0] += 0.2
        chunks.extend(src.push(b"\x00\x00" * 3200))
        now[0] += 0.2
        chunks.extend(src.push(b"\x00\x00" * 3200))
        now[0] += 0.2
        assert len(chunks) == 1
    finally:
        src.close()


def test_vad_skips_pure_silence_and_keeps_preroll() -> None:
    import wave
    from app.audio_source import AudioSource, VadConfig

    now = [0.0]
    silent = b"\x00\x00" * 3200  # 200ms @ 16kHz
    loud = b"\x00\x10" * 3200
    src = AudioSource(
        clock=lambda: now[0],
        vad=VadConfig(min_chunk=0.4, max_chunk=4.0, silence_run=0.4, adaptive=True),
    )
    try:
        chunks = []
        # 持续 10 秒纯静音不应触发 max_chunk 空转切块，flush 也应返回空
        for _ in range(50):
            chunks.extend(src.push(silent))
            now[0] += 0.2
        assert chunks == [], f"纯静音期间不应产出任何音频块，实际 {len(chunks)}"
        assert src.flush() == []

        # 补一帧前导静音（10.0s），人声从 10.2s 开始：应包含该 0.2s 预卷（start_ts ≈ 10.0s）
        chunks.extend(src.push(silent))
        now[0] += 0.2
        chunks.extend(src.push(loud))
        now[0] += 0.2
        chunks.extend(src.push(loud))
        now[0] += 0.2
        for _ in range(3):
            chunks.extend(src.push(silent))
            now[0] += 0.2
        assert len(chunks) == 1
        assert abs(chunks[0].start_ts - 10.0) < 1e-6, f"应保留 1 帧前导预卷，实际 start={chunks[0].start_ts}"
        with wave.open(str(chunks[0].wav_path), "rb") as w:
            assert w.getnframes() > 6400
    finally:
        src.close()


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
