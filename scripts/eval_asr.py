"""ASR 客观评测脚本：基于 jiwer 计算 CER，并输出关键词命中与耗时统计。

归一化规则（写死，防止漂移）：
    1. 去掉所有空白字符（ch.isspace()）与 Unicode 标点（unicodedata.category(ch).startswith("P")）；
    2. 保留英文字母大小写（数学变量 a 与 A 不同）；
    3. 不做阿拉伯数字与中文数字互转。

用法：
    python scripts/eval_asr.py --base-url http://127.0.0.1:8000/v1 --model whisper-small
    python scripts/eval_asr.py --save-outputs-prefix tests/fixtures/asr_whisper_small
"""
from __future__ import annotations

import argparse
import sys
import time
import unicodedata
import wave
from pathlib import Path

from jiwer import cer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.client import OpenAIClient  # noqa: E402
from app.settings import Endpoint  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
STEMS = ("tts_1", "tts_2", "tts_3")
KEYWORDS = ("顶点式", "大于零", "小于零", "系数")


def normalize_for_cer(text: str) -> str:
    """去空白与标点，保留大小写，不做数字互转。"""
    chars: list[str] = []
    for ch in text or "":
        if ch.isspace():
            continue
        if unicodedata.category(ch).startswith("P"):
            continue
        chars.append(ch)
    return "".join(chars)


def wav_duration(wav_path: Path) -> float:
    with wave.open(str(wav_path), "rb") as handle:
        rate = handle.getframerate()
        frames = handle.getnframes()
        return frames / float(rate) if rate > 0 else 0.0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="EchoClass ASR 评测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--model", default="whisper-small")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--language", default="zh")
    parser.add_argument("--save-outputs-prefix", default="",
                        help="若提供前缀，将 1~3 段原始转写依次保存为 {prefix}_1.txt ~ {prefix}_3.txt")
    args = parser.parse_args()

    endpoint = Endpoint(base_url=args.base_url.rstrip("/"), model_name=args.model,
                        api_key=args.api_key, api_key_env=None)
    client = OpenAIClient(endpoint, timeout=60.0)

    refs_norm: list[str] = []
    hyps_norm: list[str] = []
    refs_raw: list[str] = []
    hyps_raw: list[str] = []
    total_audio_sec = 0.0
    total_infer_sec = 0.0

    print(f"== eval_asr model={args.model} base_url={args.base_url} ==")
    for index, stem in enumerate(STEMS, start=1):
        wav_path = FIX / f"{stem}.wav"
        ref_path = FIX / f"{stem}.ref.txt"
        ref_raw = ref_path.read_text(encoding="utf-8-sig").strip()
        if not ref_raw or ref_raw == "[REF_MISSING]":
            raise RuntimeError(f"{ref_path} 缺少有效参考文本")

        dur = wav_duration(wav_path)
        t0 = time.perf_counter()
        hyp_raw = client.transcribe_chunk(wav_path, language=args.language).strip()
        elapsed = time.perf_counter() - t0

        if args.save_outputs_prefix:
            out_path = Path(f"{args.save_outputs_prefix}_{index}.txt")
            if not out_path.is_absolute():
                out_path = ROOT / out_path
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(hyp_raw + "\n", encoding="utf-8")

        ref_n = normalize_for_cer(ref_raw)
        hyp_n = normalize_for_cer(hyp_raw)
        seg_cer = cer(ref_n, hyp_n)

        refs_raw.append(ref_raw)
        hyps_raw.append(hyp_raw)
        refs_norm.append(ref_n)
        hyps_norm.append(hyp_n)
        total_audio_sec += dur
        total_infer_sec += elapsed

        print(f"\n[{stem}] audio={dur:.2f}s infer={elapsed:.3f}s rtf={elapsed / dur:.3f} "
              f"cer={seg_cer:.4f} ({seg_cer * 100:.2f}%) ref_chars={len(ref_n)} hyp_chars={len(hyp_n)}")
        print(f"  REF: {ref_raw}")
        print(f"  HYP: {hyp_raw}")

    total_cer = cer("".join(refs_norm), "".join(hyps_norm))
    print("\n-- 汇总 --")
    print(f"total_audio={total_audio_sec:.2f}s total_infer={total_infer_sec:.3f}s "
          f"rtf={total_infer_sec / total_audio_sec:.3f} total_cer={total_cer:.4f} ({total_cer * 100:.2f}%)")

    print("\n-- 关键词命中表 --")
    ref_joined = "".join(refs_norm)
    hyp_joined = "".join(hyps_norm)
    for kw in KEYWORDS:
        ref_cnt = ref_joined.count(kw)
        hyp_cnt = hyp_joined.count(kw)
        per_seg = [
            f"{stem}:{hyp_n.count(kw)}/{ref_n.count(kw)}"
            for stem, ref_n, hyp_n in zip(STEMS, refs_norm, hyps_norm)
            if ref_n.count(kw) > 0 or hyp_n.count(kw) > 0
        ]
        print(f"  {kw}: hit={hyp_cnt}/{ref_cnt} ({', '.join(per_seg)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
