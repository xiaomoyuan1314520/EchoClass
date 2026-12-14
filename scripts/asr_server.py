"""本地 ASR 服务的开发壳（保持 OpenAI /v1/audio/transcriptions 契约不变）。

支持两个后端：
- --backend funasr（默认）：基于 funasr-onnx 的 ContextualParaformer（paraformer-zh 量化 ONNX）
  + CT-Transformer 标点恢复，CPU int8 显存占用 0 MiB，支持 --hotwords-file 与 --no-punc。
- --backend whisper（回退/对照）：faster-whisper + opencc t2s，绕开 PyAV 19 与 whisper 繁简问题。

用法：
    python scripts/asr_server.py --backend funasr --port 8000
    python scripts/asr_server.py --backend funasr --no-punc --port 8000
    python scripts/asr_server.py --backend whisper --model small --port 8000
"""
from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import wave
from pathlib import Path
from typing import Protocol

import numpy as np
import uvicorn
from fastapi import FastAPI, File, Form, UploadFile

DEFAULT_FUNASR_MODEL = "iic/speech_paraformer-large-contextual_asr_nat-zh-cn-16k-common-vocab8404-onnx"
DEFAULT_FUNASR_PUNC_MODEL = "damo/punc_ct-transformer_zh-cn-common-vocab272727-onnx"
FUNASR_MODEL_ALIASES = {
    "paraformer-zh": DEFAULT_FUNASR_MODEL,
    "seaco-paraformer": DEFAULT_FUNASR_MODEL,
}

app = FastAPI(title="EchoClass ASR shim")


class ASRBackend(Protocol):
    backend_name: str
    model_name: str
    device: str
    punc_enabled: bool
    hotwords_supported: bool
    hotwords_count: int

    def transcribe(self, audio: np.ndarray, language: str = "zh", beam_size: int = 1,
                   hotwords: str | None = None) -> str:
        ...


_backend: ASRBackend | None = None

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
    if frames == 0 or not data:
        return np.zeros(0, dtype=np.float32)
    audio = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    if rate != target_rate and audio.size > 0:
        new_len = max(1, int(round(len(audio) * target_rate / rate)))
        index = np.linspace(0, len(audio) - 1, new_len)
        audio = np.interp(index, np.arange(len(audio)), audio).astype(np.float32)
    return audio


def _enhance_far_field_audio(audio: np.ndarray, sample_rate: int = 16000) -> tuple[np.ndarray, float]:
    """教室远场预处理：零相位高通去低频底噪（空调/50Hz 嗡声）+ 自动响度归一化与软限幅。"""
    if audio.size == 0:
        return audio, 0.0
    arr = audio.astype(np.float64, copy=False)
    win = max(1, int(sample_rate / 200))
    if win > 1 and arr.size > 1:
        pad_left = win // 2
        pad_right = win - 1 - pad_left
        padded = np.pad(arr, (pad_left, pad_right), mode="edge")
        cs = np.empty(padded.size + 1, dtype=np.float64)
        cs[0] = 0.0
        np.cumsum(padded, dtype=np.float64, out=cs[1:])
        low_freq = (cs[win:] - cs[:-win]) / float(win)
        hp = arr - low_freq
    else:
        hp = arr - float(np.mean(arr))

    hp_rms = float(np.sqrt(np.mean(hp * hp)))
    if hp_rms < 0.0025:
        return np.zeros(0, dtype=np.float32), hp_rms

    target_rms = 0.08
    gain = max(0.5, min(14.0, target_rms / hp_rms))
    scaled = hp * gain
    peak = float(np.max(np.abs(scaled)))
    if peak > 0.92:
        scaled = np.tanh(scaled / 0.92) * 0.92
    return scaled.astype(np.float32), hp_rms


def load_hotwords_file(path: str | Path | None) -> list[str]:
    """读取 GLOSSARY 热词文件：忽略空行与 # 注释，保留原词顺序并去重。"""
    if not path:
        return []
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"热词文件不存在: {file_path}")
    seen: set[str] = set()
    words: list[str] = []
    for raw_line in file_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        for token in line.replace("，", " ").replace(",", " ").split():
            if token and token not in seen:
                seen.add(token)
                words.append(token)
    return words


def _resolve_modelscope_dir(model_id_or_path: str) -> Path:
    local = Path(model_id_or_path)
    if local.exists():
        return local
    from modelscope.hub.snapshot_download import snapshot_download

    try:
        return Path(snapshot_download(model_id_or_path, local_files_only=True))
    except Exception:  # noqa: BLE001
        return Path(snapshot_download(model_id_or_path))


def _ensure_contextual_quant_eb(model_dir: Path) -> None:
    """兼容 ModelScope 量化仓仅提供 model_eb.onnx 而 funasr-onnx 查找 model_eb_quant.onnx 的情况。"""
    src = model_dir / "model_eb.onnx"
    dst = model_dir / "model_eb_quant.onnx"
    if src.exists() and not dst.exists():
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)


def _extract_funasr_text(result: object) -> str:
    if not result:
        return ""
    first = result[0] if isinstance(result, (list, tuple)) else result
    if isinstance(first, dict):
        preds = first.get("preds")
        if isinstance(preds, (list, tuple)) and preds:
            return str(preds[0] or "").strip()
        if isinstance(preds, str):
            return preds.strip()
        return str(first.get("text") or "").strip()
    if isinstance(first, str):
        return first.strip()
    return str(first or "").strip()


def _extract_punc_text(result: object, fallback: str) -> str:
    if not result:
        return fallback
    if isinstance(result, tuple) and result:
        return str(result[0] or fallback).strip()
    if isinstance(result, list) and result:
        first = result[0]
        if isinstance(first, (list, tuple)) and first:
            return str(first[0] or fallback).strip()
        return str(first or fallback).strip()
    if isinstance(result, str):
        return result.strip()
    return fallback


class WhisperBackend:
    """faster-whisper 回退后端（仅用于 dev/local 对照）。"""

    backend_name = "whisper"
    punc_enabled = True
    hotwords_supported = False

    def __init__(self, model_name: str = "small", device: str = "cpu") -> None:
        from faster_whisper import WhisperModel

        self.model_name = model_name
        self.device = device
        self.hotwords_count = 0
        self._model = WhisperModel(model_name, device=device, compute_type="int8")

    def transcribe(self, audio: np.ndarray, language: str = "zh", beam_size: int = 1,
                   hotwords: str | None = None) -> str:
        del beam_size, hotwords
        audio, _ = _enhance_far_field_audio(audio)
        if audio.size == 0:
            return ""
        # beam_size 默认 1：课堂实时场景优先吞吐，1 与 5 的中文差异实测很小
        segments, _info = self._model.transcribe(
            audio,
            language=language or None,
            beam_size=max(1, min(beam_size, 5)),
        )
        text = "".join(seg.text for seg in segments).strip()
        if (language or "").startswith("zh"):
            text = _to_simplified(text)
        return _normalize_math_symbols(text, hotwords)


def _merge_hotwords(base_words: list[str], extra_raw: str | None) -> str:
    if not extra_raw:
        return " ".join(base_words)
    seen = set(base_words)
    merged = list(base_words)
    cleaned = re.sub(r"[|,，;；、]+", " ", str(extra_raw))
    for token in cleaned.split():
        if token and token not in seen:
            seen.add(token)
            merged.append(token)
    return " ".join(merged)


_FUNASR_TOKEN_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9]+$")
_MATH_FN_RES = {
    fn: re.compile(rf"(?<![A-Za-z0-9]){fn}\s*[xX](?![A-Za-z0-9])", re.IGNORECASE)
    for fn in ("f", "g", "h")
}
_MATH_LIM_RE = re.compile(
    r"(?:利姆|内蒙|里姆|立姆|李姆)(?=\s*(?:[fgh]\(x\)|[fghFGH][xX]|[a-zA-Z]|趋|函数|存在))"
)
_MATH_PI_RE = re.compile(
    r"(?<=[\d二三四半负正大于小于等于加减乘除])派|派(?=[\d大于小于等于加减乘除方分])"
)
_GREEK_SYMBOL_RULES = (
    ({"θ", "theta"}, re.compile(r"西塔|希塔|塞塔|西他"), "θ"),
    ({"δ", "delta"}, re.compile(r"德尔塔|得尔塔|戴尔塔"), "δ"),
    ({"ε", "epsilon"}, re.compile(r"伊普西龙|艾普西龙|依普西龙|伊普西隆"), "ε"),
    ({"α", "alpha"}, re.compile(r"阿尔法"), "α"),
    ({"β", "beta"}, re.compile(r"贝塔|倍塔"), "β"),
    ({"λ", "lambda"}, re.compile(r"兰姆达|拉姆达|兰布达"), "λ"),
    ({"ω", "omega"}, re.compile(r"欧米伽|欧米茄|奥米伽"), "ω"),
    ({"σ", "sigma"}, re.compile(r"西格玛|西格马"), "σ"),
)


def _filter_funasr_hotwords(merged_hotwords: str) -> str:
    """只保留纯中文/字母/数字热词送入 ContextualParaformer，避免括号或希腊字母干扰解码。"""
    tokens = [tok for tok in (merged_hotwords or "").split() if _FUNASR_TOKEN_RE.match(tok)]
    return " ".join(tokens)


def _normalize_math_symbols(text: str, hotwords_raw: str | None) -> str:
    """严格按术语表按需规范化高数/函数口语符号（未配置对应符号时不改动正文）。"""
    if not text or not hotwords_raw:
        return text
    normalized_hw = str(hotwords_raw).replace("（", "(").replace("）", ")")
    tokens = {
        tok.strip() for tok in re.split(r"[\s|,，;；、]+", normalized_hw) if tok.strip()
    }
    if not tokens:
        return text
    lower_tokens = {tok.lower() for tok in tokens}

    out = text
    for fn, pattern in _MATH_FN_RES.items():
        if f"{fn}(x)" in lower_tokens:
            out = pattern.sub(f"{fn}(x)", out)

    if "lim" in lower_tokens:
        out = _MATH_LIM_RE.sub("lim ", out)
        out = re.sub(r" {2,}", " ", out)

    if "Δ" in tokens and "δ" not in tokens and "delta" not in lower_tokens:
        out = re.sub(r"德尔塔|得尔塔|戴尔塔", "Δ", out)

    for triggers, pattern, symbol in _GREEK_SYMBOL_RULES:
        if any((t in tokens or t in lower_tokens) for t in triggers):
            out = pattern.sub(symbol, out)

    if "π" in tokens or "pi" in lower_tokens:
        out = _MATH_PI_RE.sub("π", out)

    return out


class FunASRBackend:
    """FunASR ONNX 后端（ContextualParaformer + 可选 CT-Transformer 标点）。"""

    backend_name = "funasr"

    def __init__(
        self,
        model_name: str = "paraformer-zh",
        device: str = "cpu",
        *,
        enable_punc: bool = True,
        hotwords: list[str] | None = None,
        model_dir: str | None = None,
        punc_model_dir: str | None = None,
        intra_op_num_threads: int = 4,
    ) -> None:
        import importlib.util
        import sys
        import types

        injected_torch_stub = False
        if importlib.util.find_spec("torch") is None and "torch" not in sys.modules:
            sys.modules["torch"] = types.ModuleType("torch")
            injected_torch_stub = True
        try:
            from funasr_onnx import CT_Transformer, ContextualParaformer
        finally:
            if injected_torch_stub:
                sys.modules.pop("torch", None)

        self.model_name = model_name
        self.device = device
        self.punc_enabled = bool(enable_punc)
        self.hotwords_supported = True
        self._hotwords_list = [w.strip() for w in (hotwords or []) if w.strip()]
        self.hotwords_count = len(self._hotwords_list)
        self._hotwords_str = " ".join(self._hotwords_list)

        resolved_repo = model_dir or FUNASR_MODEL_ALIASES.get(model_name, model_name)
        asr_path = _resolve_modelscope_dir(resolved_repo)
        _ensure_contextual_quant_eb(asr_path)

        # ONNXRuntime 走 CPU int8 占 0 MiB 显存；cuda 映射 device_id=0；dcu 走 CPU int8 兜底
        device_id = "0" if device == "cuda" else "-1"
        self._asr = ContextualParaformer(
            str(asr_path),
            batch_size=1,
            quantize=True,
            device_id=device_id,
            intra_op_num_threads=intra_op_num_threads,
        )
        if not hasattr(self._asr, "language"):
            self._asr.language = None

        self._punc = None
        if self.punc_enabled:
            punc_repo = punc_model_dir or DEFAULT_FUNASR_PUNC_MODEL
            punc_path = _resolve_modelscope_dir(punc_repo)
            self._punc = CT_Transformer(
                str(punc_path),
                batch_size=1,
                quantize=True,
                device_id=device_id,
                intra_op_num_threads=intra_op_num_threads,
            )

    def transcribe(self, audio: np.ndarray, language: str = "zh", beam_size: int = 1,
                   hotwords: str | None = None) -> str:
        del language, beam_size  # Paraformer 非自回归解码无需 beam_size
        audio, _ = _enhance_far_field_audio(audio)
        if audio.size == 0:
            return ""
        merged_hotwords = _merge_hotwords(self._hotwords_list, hotwords)
        asr_hotwords = _filter_funasr_hotwords(merged_hotwords)
        res = self._asr(audio, hotwords=asr_hotwords)
        text = _extract_funasr_text(res)
        if not text:
            return ""
        if self._punc is not None:
            text = _extract_punc_text(self._punc(text), text)
        return _normalize_math_symbols(text, merged_hotwords)


def create_backend(
    *,
    backend: str = "funasr",
    model: str | None = None,
    device: str = "cpu",
    enable_punc: bool = True,
    hotwords: list[str] | None = None,
    model_dir: str | None = None,
    punc_model_dir: str | None = None,
) -> ASRBackend:
    if backend == "funasr":
        return FunASRBackend(
            model_name=model or "paraformer-zh",
            device=device,
            enable_punc=enable_punc,
            hotwords=hotwords,
            model_dir=model_dir,
            punc_model_dir=punc_model_dir,
        )
    if backend == "whisper":
        return WhisperBackend(model_name=model or "small", device=device)
    raise ValueError(f"不支持的 ASR backend: {backend!r}，可选 'funasr' 或 'whisper'")


@app.get("/health")
def health() -> dict:
    if _backend is None:
        return {"status": "loading", "backend": None, "model": None, "loaded": False}
    return {
        "status": "ok",
        "backend": _backend.backend_name,
        "model": _backend.model_name,
        "device": _backend.device,
        "punc": _backend.punc_enabled,
        "hotwords_supported": _backend.hotwords_supported,
        "hotwords_count": _backend.hotwords_count,
        "loaded": True,
    }


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    file: UploadFile = File(...),
    model: str = Form("paraformer-zh"),
    language: str = Form("zh"),
    beam_size: int = Form(1),
    prompt: str = Form(""),
) -> dict:
    del model  # 运行模型以服务端加载为准，保持 OpenAI 表单字段兼容
    assert _backend is not None, "模型尚未加载"
    audio = _decode_wav(await file.read())
    text = _backend.transcribe(audio, language=language, beam_size=beam_size, hotwords=prompt)
    return {"text": text}


def main() -> None:
    global _backend
    parser = argparse.ArgumentParser(description="EchoClass 本地 ASR 服务")
    parser.add_argument("--backend", choices=("funasr", "whisper"), default="funasr",
                        help="ASR 后端：funasr（默认，paraformer-zh ONNX）或 whisper（回退）")
    parser.add_argument("--model", default=None,
                        help="模型名：funasr 默认 paraformer-zh，whisper 默认 small")
    parser.add_argument("--device", choices=("cpu", "cuda", "dcu"), default="cpu",
                        help="推理设备：默认 cpu（ONNX int8 显存 0 MiB）；dcu 按文档走 CPU ONNX 或 PyTorch-ROCm")
    parser.add_argument("--no-punc", action="store_true", help="关闭 CT-Transformer 标点恢复")
    parser.add_argument("--hotwords-file", default=None, help="GLOSSARY 热词文件（每行一个词，# 注释）")
    parser.add_argument("--model-dir", default=None, help="本地 FunASR 模型目录或 ModelScope ID")
    parser.add_argument("--punc-model-dir", default=None, help="本地标点模型目录或 ModelScope ID")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    hotwords = load_hotwords_file(args.hotwords_file)
    model_label = args.model or ("paraformer-zh" if args.backend == "funasr" else "small")
    print(
        f"[asr] 加载 backend={args.backend} model={model_label} device={args.device} "
        f"punc={not args.no_punc} hotwords={len(hotwords)} ...",
        flush=True,
    )
    _backend = create_backend(
        backend=args.backend,
        model=model_label,
        device=args.device,
        enable_punc=not args.no_punc,
        hotwords=hotwords,
        model_dir=args.model_dir,
        punc_model_dir=args.punc_model_dir,
    )
    print(
        f"[asr] ready (hotwords_supported={_backend.hotwords_supported}, "
        f"hotwords_count={_backend.hotwords_count})",
        flush=True,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
