"""端到端联调：真音频 → 分块 → 真 ASR → 去重 → 窗口调度 → 真 LLM → 校验。

用法（需要本地 ASR 服务与 Ollama 已启动）：
    python scripts/e2e_audio.py                 # local profile
    python scripts/e2e_audio.py --profile dev   # 云端（需 DASHSCOPE_API_KEY）

与测试的区别：这里不注入任何假 client，ASR 与 LLM 都是真实服务，
所有时间戳由"喂入音频的累计时长"驱动，不依赖真实时钟，可重复运行。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.asr import ASRCollector  # noqa: E402
from app.audio_source import AudioSource, VadConfig  # noqa: E402
from app.client import OpenAIClient, build_clients  # noqa: E402
from app.payload import compose_window_input  # noqa: E402
from app.scheduler import WindowScheduler  # noqa: E402
from app.settings import load_settings  # noqa: E402
from app import validators  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
FRAME_SECONDS = 0.1


def load_pcm(name: str) -> np.ndarray:
    with wave.open(str(FIX / name), "rb") as handle:
        assert handle.getframerate() == 16000, "要求 16kHz"
        assert handle.getnchannels() == 1 and handle.getsampwidth() == 2, "要求 16-bit 单声道"
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)


def build_stream(names: list[str], gap_seconds: float = 0.35) -> np.ndarray:
    gap = np.zeros(int(16000 * gap_seconds), dtype=np.int16)
    parts: list[np.ndarray] = []
    for name in names:
        parts.extend([load_pcm(name), gap])
    return np.concatenate(parts)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="local")
    parser.add_argument("--seconds-per-window", type=float, default=30.0)
    args = parser.parse_args()

    settings = load_settings(args.profile)
    print(f"== e2e profile={settings.profile} ==")
    print(f"  llm {settings.llm.base_url} / {settings.llm.model_name}")
    print(f"  asr {settings.asr.base_url} / {settings.asr.model_name}")

    llm_client, asr_client = build_clients(settings.llm, settings.asr)
    audio = build_stream(["tts_1.wav", "tts_2.wav", "tts_3.wav"])
    total_seconds = len(audio) / 16000
    print(f"  音频总长 {total_seconds:.1f}s")

    clock = [0.0]
    # 分块策略：课堂语音连续，断句点少；块过大（10s）容易劈裂短尾句或使单行超 evidence.maxLength=40。
    # min 2s / max 6s / 静音 0.4s 在保证短句完整性的同时控制单段字数。
    vad = VadConfig(sample_rate=16000, min_chunk=2.0, max_chunk=6.0, silence_run=0.4)
    source = AudioSource(clock=lambda: clock[0], vad=vad)
    collector = ASRCollector(transcriber=asr_client)
    scheduler = WindowScheduler(llm_client, collector.queue)

    frame_size = int(16000 * FRAME_SECONDS)
    t0 = time.time()
    try:
        for offset in range(0, len(audio), frame_size):
            frame = audio[offset:offset + frame_size]
            if frame.size == 0:
                continue
            clock[0] = offset / 16000
            for chunk in source.push(frame.tobytes()):
                collector.ingest(chunk)
        for chunk in source.flush():
            collector.ingest(chunk)
    finally:
        source.close()
    asr_elapsed = time.time() - t0

    stats = collector.stats()
    print(f"\n-- 采集 --")
    print(f"  转写耗时 {asr_elapsed:.1f}s | received={stats.received} emitted={stats.emitted} "
          f"deduped={stats.deduped} dropped_empty={stats.dropped_empty} "
          f"degraded={stats.degraded} errors={stats.errors}")
    for seg in collector.queue.all():
        print(f"  [{seg.start_ts:6.1f}-{seg.end_ts:6.1f}] {seg.text}")

    print(f"\n-- 窗口重构 --")
    t0 = time.time()
    result = scheduler.tick(total_seconds, force=True)
    llm_elapsed = time.time() - t0
    if result is None or result.pipeline is None:
        print("  未产出窗口（队列为空）")
        return 1

    print(f"  窗口 {result.window_start:.1f}-{result.window_end:.1f} | "
          f"seq {result.seq_range} | 消费 {result.segments_consumed} 段 | "
          f"ok={result.pipeline.ok} reason={result.pipeline.reason} "
          f"attempts={result.pipeline.attempts} | LLM {llm_elapsed:.1f}s")
    print(result.pipeline.report.text())
    for banner in result.banners:
        print(f"  banner[{banner.level}] {banner.message[:60]}")
    if result.pipeline.data:
        data = result.pipeline.data
        print("\n-- 结构化笔记 --")
        print(json.dumps(data, ensure_ascii=False, indent=2)[:1800])
        raw = compose_window_input(result.window_start, result.window_end,
                                   collector.queue.payloads(
                                       [s for s in collector.queue.all()
                                        if result.seq_range[0] <= s.seq <= result.seq_range[1]]))
        rep = validators.validate_notes(raw, data)
        print(f"\n  校验: errors={len(rep.errors)} warnings={len(rep.warnings)}")

    print(f"\n-- 指标 --\n{scheduler.stats()}")
    return 0 if result.pipeline.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
