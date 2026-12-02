"""本地 ASR 服务的开发壳（不是产品代码，只在 dev/local profile 下用）。

为什么不用现成的 faster-whisper-server：
    它走 PyAV 解码音频，而 PyAV 19 删除了 `metadata_errors` 参数，
    faster-whisper 1.2.1 仍在传 —— 一调就 TypeError。上游未修期间用本壳绕过。
    本壳用标准库 wave + numpy 解码，不经 PyAV；接口与 OpenAI 保持一致，
    client.transcribe_chunk 一行都不用改。

用法：
    python scripts/asr_server.py --model small --port 8000
    # 然后 config/local.json 的 asr.base_url 指向 http://127.0.0.1:8000/v1
"""
from __future__ import annotations

import argparse
import io
import wave

import numpy as np
import uvicorn
from fastapi import FastAPI, File, Form, UploadFile
from faster_whisper import WhisperModel

app = FastAPI(title="EchoClass ASR shim")
_model: WhisperModel | None = None
_model_name = "small"

try:  # 繁简转换：whisper 的 language="zh" 会随机输出繁体，靠提示词纠正反而引入新错，
    import opencc  # 用确定性转换兜住（实测：加 initial_prompt 会把「系数」识别成「细数」）

    _t2s = opencc.OpenCC("t2s")
except ImportError:  # pragma: no cover - 缺库时退化为原样返回
    _t2s = None


def _to_simplified(text: str) -> str:
    return _t2s.convert(text) if _t2s is not None else text


def _decode_wav(raw: bytes, target_rate: int = 16000) -> np.ndarray:
    """16-bit PCM WAV → 16kHz 单声道 float32。"""
    with wave.open(io.BytesIO(raw), "rb") as handle:
        rate, channels, width, frames = (
            handle.getframerate(), handle.getnchannels(),
            handle.getsampwidth(), handle.getnframes(),
        )
        data = handle.readframes(frames)
    if width != 2:
        raise ValueError(f"只支持 16-bit PCM，收到 {width * 8}-bit")
    audio = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    if rate != target_rate:
        index = np.arange(0, len(audio) * target_rate / rate, target_rate / rate)
        audio = np.interp(index, np.arange(len(audio)), audio).astype(np.float32)
    return audio


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "model": _model_name, "loaded": _model is not None}


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    file: UploadFile = File(...),
    model: str = Form("small"),
    language: str = Form("zh"),
    beam_size: int = Form(1),
) -> dict:
    assert _model is not None, "模型尚未加载"
    audio = _decode_wav(await file.read())
    # beam_size 默认 1：课堂实时场景优先吞吐，1 与 5 的中文差异实测很小
    segments, _info = _model.transcribe(audio, language=language or None,
                                        beam_size=max(1, min(beam_size, 5)))
    text = "".join(seg.text for seg in segments).strip()
    return {"text": _to_simplified(text) if (language or "").startswith("zh") else text}


def main() -> None:
    global _model, _model_name
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="small", help="whisper 模型：tiny/base/small/medium")
    parser.add_argument("--device", default="cpu", help="cpu 或 cuda（cuda 需 cuBLAS 运行时）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    _model_name = args.model
    print(f"[asr] 加载 {args.model} on {args.device} ...", flush=True)
    _model = WhisperModel(args.model, device=args.device, compute_type="int8")
    print("[asr] ready", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
