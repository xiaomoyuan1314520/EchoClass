"""从 tests/fixtures/tts_*.ref.txt 可复现合成 16kHz / 16-bit / 单声道 PCM WAV。

用途：
    保证测试音频与参考文本 100% 溯源对齐，不依赖外网，可在 Windows 本机直接重跑。

用法：
    python scripts/gen_tts_fixtures.py
"""
from __future__ import annotations

import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
TARGET_RATE = 16000
TARGET_CHANNELS = 1
TARGET_WIDTH = 2
STEMS = ("tts_1", "tts_2", "tts_3")


def _synthesize_sapi5(text: str, out_wav: Path, rate: int = 0) -> None:
    """调用 Windows 原生 SAPI5 中文语音输出 WAV。"""
    ps_script = r"""
param([string]$TextPath, [string]$OutPath, [int]$Rate)
$ErrorActionPreference = 'Stop'
$text = Get-Content -LiteralPath $TextPath -Raw -Encoding UTF8
$voice = New-Object -ComObject SAPI.SpVoice
$picked = $null
foreach ($v in $voice.GetVoices()) {
    $desc = $v.GetDescription()
    if ($desc -match 'Chinese|Huihui|Xiaoxiao|Yaoyao') {
        $picked = $v
        break
    }
}
if ($null -eq $picked) {
    throw "未找到本机中文 SAPI5 语音"
}
$voice.Voice = $picked
$voice.Rate = $Rate
$stream = New-Object -ComObject SAPI.SpFileStream
$fmt = New-Object -ComObject SAPI.SpAudioFormat
$fmt.Type = 18  # SAFT16kHz16BitMono
$stream.Format = $fmt
$stream.Open($OutPath, 3, $false)
$voice.AudioOutputStream = $stream
$null = $voice.Speak($text.Trim())
$stream.Close()
"""
    with tempfile.TemporaryDirectory(prefix="echoclass_tts_") as tmpdir:
        tmp = Path(tmpdir)
        text_file = tmp / "input.txt"
        script_file = tmp / "synth.ps1"
        text_file.write_text(text.strip(), encoding="utf-8")
        script_file.write_text(ps_script, encoding="utf-8")
        proc = subprocess.run(
            [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script_file),
                "-TextPath", str(text_file),
                "-OutPath", str(out_wav),
                "-Rate", str(rate),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"SAPI5 合成失败: {proc.stderr or proc.stdout}")


def _ensure_16k_mono_pcm16(wav_path: Path) -> tuple[float, float]:
    """确保 WAV 为严格 16kHz / 16-bit / 单声道 PCM，并返回 (时长秒, RMS)。"""
    with wave.open(str(wav_path), "rb") as handle:
        rate = handle.getframerate()
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        raw = handle.readframes(handle.getnframes())

    if width != TARGET_WIDTH:
        raise ValueError(f"{wav_path.name} 位深为 {width * 8}-bit，预期 16-bit")
    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1)
    if rate != TARGET_RATE:
        new_len = int(round(len(pcm) * TARGET_RATE / rate))
        pcm = np.interp(
            np.linspace(0, len(pcm) - 1, new_len),
            np.arange(len(pcm)),
            pcm,
        )
    pcm16 = np.clip(np.round(pcm), -32768, 32767).astype(np.int16)

    if rate != TARGET_RATE or channels != TARGET_CHANNELS:
        with wave.open(str(wav_path), "wb") as out:
            out.setnchannels(TARGET_CHANNELS)
            out.setsampwidth(TARGET_WIDTH)
            out.setframerate(TARGET_RATE)
            out.writeframes(pcm16.tobytes())

    duration = len(pcm16) / float(TARGET_RATE)
    rms = float(np.sqrt(np.mean((pcm16.astype(np.float32) / 32768.0) ** 2))) if len(pcm16) else 0.0
    return duration, rms


def main() -> int:
    total_sec = 0.0
    for stem in STEMS:
        ref_path = FIX / f"{stem}.ref.txt"
        wav_path = FIX / f"{stem}.wav"
        text = ref_path.read_text(encoding="utf-8-sig").strip()
        if not text or text == "[REF_MISSING]":
            raise ValueError(f"{ref_path} 缺少有效参考文本")
        _synthesize_sapi5(text, wav_path)
        duration, rms = _ensure_16k_mono_pcm16(wav_path)
        assert duration > 1.0 and rms > 0.005, f"{wav_path.name} 合成异常: duration={duration:.2f}s rms={rms:.4f}"
        total_sec += duration
        print(f"ok   {wav_path.name}: {duration:.2f}s | 16kHz 16-bit mono | rms={rms:.4f} | chars={len(text)}")
    print(f"\ntotal: {total_sec:.2f}s ({len(STEMS)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
