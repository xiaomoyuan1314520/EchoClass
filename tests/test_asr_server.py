"""ASR HTTP 壳单元测试（mock ASRBackend，不加载真实模型、不联网）。"""
from __future__ import annotations

import io
import sys
import tempfile
import traceback
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import asr_server  # noqa: E402


class _MockBackend:
    def __init__(self, *, text: str = "二次函数顶点式", punc: bool = True, hotwords_count: int = 0) -> None:
        self.backend_name = "funasr"
        self.model_name = "paraformer-zh"
        self.device = "cpu"
        self.punc_enabled = punc
        self.hotwords_supported = True
        self.hotwords_count = hotwords_count
        self.text = text
        self.seen_lengths: list[int] = []
        self.seen_hotwords: list[str | None] = []

    def transcribe(self, audio: np.ndarray, language: str = "zh", beam_size: int = 1,
                   hotwords: str | None = None) -> str:
        self.seen_lengths.append(int(audio.size))
        self.seen_hotwords.append(hotwords)
        if audio.size == 0:
            return ""
        return self.text


class _FakeUploadFile:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self) -> bytes:
        return self._data


def _run_coro(coro):
    """步进不依赖外部 IO 事件循环的协程，避免沙箱下 asyncio/socketpair 阻塞。"""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    finally:
        coro.close()
    raise AssertionError("协程未立即完成")


def _make_wav_bytes(samples: np.ndarray, rate: int = 16000, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(samples.tobytes())
    return buf.getvalue()


def test_health_reports_loaded_and_backend_fields() -> None:
    orig = asr_server._backend
    try:
        asr_server._backend = None
        loading = asr_server.health()
        assert loading["loaded"] is False

        asr_server._backend = _MockBackend(punc=False, hotwords_count=3)
        data = asr_server.health()
        assert data == {
            "status": "ok",
            "backend": "funasr",
            "model": "paraformer-zh",
            "device": "cpu",
            "punc": False,
            "hotwords_supported": True,
            "hotwords_count": 3,
            "loaded": True,
        }
    finally:
        asr_server._backend = orig


def test_transcriptions_decodes_wav_and_returns_text() -> None:
    orig = asr_server._backend
    mock = _MockBackend(text="系数 a 大于零开口向上。")
    asr_server._backend = mock
    try:
        pcm = np.zeros(1600, dtype=np.int16)
        wav_bytes = _make_wav_bytes(pcm, rate=16000, channels=1, width=2)
        result = _run_coro(asr_server.transcriptions(
            file=_FakeUploadFile(wav_bytes),
            model="paraformer-zh",
            language="zh",
            beam_size=1,
            prompt="顶点式|对称轴",
        ))
        assert result == {"text": "系数 a 大于零开口向上。"}
        assert mock.seen_lengths == [1600]
        assert mock.seen_hotwords == ["顶点式|对称轴"]
        assert asr_server._merge_hotwords(["系数", "顶点式"], "顶点式|对称轴") == "系数 顶点式 对称轴"
    finally:
        asr_server._backend = orig


def test_empty_wav_returns_empty_text() -> None:
    orig = asr_server._backend
    mock = _MockBackend(text="不应出现")
    asr_server._backend = mock
    try:
        empty_pcm = np.zeros(0, dtype=np.int16)
        wav_bytes = _make_wav_bytes(empty_pcm, rate=16000, channels=1, width=2)
        result = _run_coro(asr_server.transcriptions(
            file=_FakeUploadFile(wav_bytes),
            model="paraformer-zh",
            language="zh",
            beam_size=1,
        ))
        assert result == {"text": ""}
        assert mock.seen_lengths == [0]
    finally:
        asr_server._backend = orig


def test_decode_wav_resamples_stereo_and_rejects_non_16bit() -> None:
    stereo_48k = np.full((4800, 2), 16384, dtype=np.int16)
    decoded = asr_server._decode_wav(_make_wav_bytes(stereo_48k, rate=48000, channels=2, width=2))
    assert decoded.dtype == np.float32
    assert 1590 <= decoded.size <= 1610
    assert abs(float(decoded.mean()) - 0.5) < 0.01

    bad_8bit = _make_wav_bytes(np.zeros(160, dtype=np.uint8), rate=16000, channels=1, width=1)
    try:
        asr_server._decode_wav(bad_8bit)
    except ValueError as exc:
        assert "16-bit" in str(exc)
    else:
        raise AssertionError("非 16-bit WAV 应抛出 ValueError")


def test_load_hotwords_file_ignores_comments_and_blank_lines() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        hw_file = Path(tmpdir) / "glossary.txt"
        hw_file.write_text(
            "# 数学热词\n\n顶点式\n系数, 大于零，小于零\n顶点式\n",
            encoding="utf-8",
        )
        words = asr_server.load_hotwords_file(hw_file)
        assert words == ["顶点式", "系数", "大于零", "小于零"]
    assert asr_server.load_hotwords_file(None) == []


def test_create_backend_rejects_unknown_backend() -> None:
    try:
        asr_server.create_backend(backend="unknown_engine")
    except ValueError as exc:
        assert "unknown_engine" in str(exc)
    else:
        raise AssertionError("未知 backend 应抛出 ValueError")


def test_normalize_math_symbols_glossary_gated() -> None:
    raw = "如果利姆FX存在，如果内蒙FX，西塔大于零，德尔塔大于零，半径二派。"
    # 未配置数学符号热词时，保持原样（保护地理/人文中的"内蒙""西塔"）
    assert asr_server._normalize_math_symbols(raw, "历史|地理|内蒙古") == raw
    assert asr_server._normalize_math_symbols(raw, None) == raw

    glossary = "函数极限|唯一性|lim|f（x）|θ|δ|π"
    normed = asr_server._normalize_math_symbols(raw, glossary)
    assert normed == "如果lim f(x)存在，如果lim f(x)，θ大于零，δ大于零，半径二π。"

    # ContextualParaformer 仅接收纯中文/字母/数字热词，过滤 f(x) 与希腊字母
    merged = asr_server._merge_hotwords([], glossary)
    filtered = asr_server._filter_funasr_hotwords(merged)
    assert filtered == "函数极限 唯一性 lim"


def test_enhance_far_field_audio_removes_lowfreq_and_boosts_quiet_speech() -> None:
    sr = 16000
    t = np.arange(sr, dtype=np.float32) / float(sr)
    # 纯 50Hz 低频嗡声 + 直流偏移，经高通滤除后应低于静音门限并返回空数组
    low_noise = (0.05 + 0.02 * np.sin(2.0 * np.pi * 50.0 * t)).astype(np.float32)
    out_noise, hp_rms_noise = asr_server._enhance_far_field_audio(low_noise, sample_rate=sr)
    assert out_noise.size == 0 and hp_rms_noise < 0.0025

    # 20 米远场极小音量 1kHz 语音（峰值仅 0.012），应被稳定放大归一化到目标响度且不削波
    quiet_voice = (0.012 * np.sin(2.0 * np.pi * 1000.0 * t)).astype(np.float32)
    out_voice, hp_rms_voice = asr_server._enhance_far_field_audio(quiet_voice, sample_rate=sr)
    assert out_voice.size == sr and hp_rms_voice > 0.005
    out_rms = float(np.sqrt(np.mean(out_voice.astype(np.float64) ** 2)))
    assert 0.05 <= out_rms <= 0.11
    assert float(np.max(np.abs(out_voice))) <= 0.921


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
