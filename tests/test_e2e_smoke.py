"""端到端冒烟：AudioSource → ASRCollector → WindowScheduler → WindowResult.data。

运行： python tests/test_e2e_smoke.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import validators  # noqa: E402
from app.asr import ASRCollector  # noqa: E402
from app.audio_source import AudioChunk, AudioSource, VadConfig  # noqa: E402
from app.scheduler import WindowScheduler  # noqa: E402

CHUNK_TEXTS = {
    "chunk_0001": "第一块讲二次函数的基本概念和顶点公式",
    "chunk_0002": "今天讲二次函数的开口方向和顶点坐标",
    "chunk_0003": "开口方向和顶点坐标我们接着看例题",
    "chunk_0004": "最后一块布置课后作业和下周提交要求",
}


class ChunkTranscriber:
    def __init__(self, texts: dict[str, str]):
        self.texts = texts
        self.calls: list[str] = []

    def transcribe_chunk(self, wav_path: str | Path, language: str = "zh") -> str:
        chunk_id = Path(wav_path).stem
        self.calls.append(chunk_id)
        return self.texts[chunk_id]


class EchoClient:
    def __init__(self):
        self.raw_inputs: list[str] = []

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        self.raw_inputs.append(user_content)
        bounds = validators.parse_window(user_content)
        assert bounds is not None, "WINDOW 头必须能被解析器识别"
        start, end = bounds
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


def test_e2e_smoke() -> None:
    clock = [0.0]
    vad = VadConfig(sample_rate=16000, min_chunk=0.5, max_chunk=8.0, silence_run=0.2)
    loud = b"\xff\x7f" * 1600
    silent = b"\x00\x00" * 1600

    with AudioSource(clock=lambda: clock[0], vad=vad) as source:
        chunks: list[AudioChunk] = []
        now = 0.0
        for _ in range(4):
            for frame in (loud,) * 7 + (silent,) * 3:
                clock[0] = now
                chunks += source.push(frame)
                now += 0.1

    assert len(chunks) == 4, f"应切出 4 块，实际 {len(chunks)}"

    transcriber = ChunkTranscriber(CHUNK_TEXTS)
    collector = ASRCollector(transcriber=transcriber)
    emitted = [collector.ingest(chunk) for chunk in chunks]
    segments = [segment for segment in emitted if segment is not None]

    assert transcriber.calls == ["chunk_0001", "chunk_0002", "chunk_0003", "chunk_0004"]
    assert collector.stats().deduped >= 1
    assert len(segments) == 3
    assert [segment.seq for segment in segments] == [1, 2, 3]

    client = EchoClient()
    scheduler = WindowScheduler(client, collector.queue)
    result = scheduler.tick(now_ts=now, force=True)

    assert result is not None
    assert result.pipeline is not None and result.pipeline.ok, result.pipeline.errors
    assert result.data is not None
    assert validators.validate_notes(client.raw_inputs[0], result.data).ok
    assert CHUNK_TEXTS["chunk_0003"] not in client.raw_inputs[0]
    assert result.window_start == min(segment.start_ts for segment in segments)
    assert result.window_end == max(segment.end_ts for segment in segments)
    assert result.seq_range == (1, 3)
    assert scheduler.watermark == max(segment.seq for segment in segments)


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
