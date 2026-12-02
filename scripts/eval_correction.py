"""批次 3 本机 7B 真跑评测：3x3 纠错复用 + 同窗 recon 耗时对比 + 三档 CER。

用法：
    python scripts/eval_correction.py --profile local
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from jiwer import cer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import pipeline, validators  # noqa: E402
from app.asr import Segment  # noqa: E402
from app.client import ChatOptions, build_clients  # noqa: E402
from app.correction import apply_edits_to_text, classify_edits  # noqa: E402
from app.payload import compose_correction_input  # noqa: E402
from app.settings import load_settings  # noqa: E402
from scripts.eval_asr import normalize_for_cer  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
GLOSSARY = ("二次函数", "顶点式", "对称轴", "系数", "开口方向")


class ObservingClient:
    """透传 OpenAIClient.chat_json 并捕获每一轮原始输出，仅用于统计首轮拦截明细。"""

    def __init__(self, inner):
        self.inner = inner
        self.raw_outputs: list[dict] = []

    def chat_json(self, system_prompt: str, user_content: str, opts: ChatOptions | None = None) -> dict:
        data = self.inner.chat_json(system_prompt, user_content, opts)
        self.raw_outputs.append(data)
        return data


def _calc_cer(ref_text: str, hyp_text: str) -> float:
    return float(cer(normalize_for_cer(ref_text), normalize_for_cer(hyp_text)))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="EchoClass 批次 3 纠错 7B 3x3 与三档 CER 评测")
    parser.add_argument("--profile", default="local")
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()

    settings = load_settings(args.profile)
    client_llm, _ = build_clients(settings.llm, settings.asr)

    print(f"== eval_correction profile={settings.profile} model={settings.llm.model_name} glossary={list(GLOSSARY)} ==")
    # 预热一次模型，避免首样本被冷加载时间淹没
    t_warm = time.perf_counter()
    client_llm.chat([{"role": "user", "content": "ping"}], ChatOptions(max_tokens=1, timeout_sec=120.0, json_mode=False))
    print(f"warmup={time.perf_counter() - t_warm:.3f}s")

    totals_ref: list[str] = []
    totals_raw: list[str] = []
    totals_anchored: list[str] = []
    totals_all: list[str] = []

    for index in (1, 2, 3):
        raw_asr = (FIX / f"asr_whisper_small_{index}.txt").read_text(encoding="utf-8-sig").strip()
        ref_txt = (FIX / f"tts_{index}.ref.txt").read_text(encoding="utf-8-sig").strip()
        start_ts = float((index - 1) * 10)
        end_ts = float(index * 10)
        seg = Segment(index, f"c{index:04d}", start_ts, end_ts, "老师", raw_asr, raw_asr)

        t_recon = time.perf_counter()
        recon_res = pipeline.recon_window(client_llm, start_ts, end_ts, [seg.to_payload()])
        recon_sec = time.perf_counter() - t_recon

        print(f"\n=== 样本 {index} (asr_whisper_small_{index}.txt) ===")
        print(f"REF: {ref_txt}")
        print(f"RAW: {raw_asr}")
        print(f"recon: ok={recon_res.ok} attempts={recon_res.attempts} sec={recon_sec:.3f}s errors={recon_res.report.log_summary()}")

        corr_input = compose_correction_input([seg], context=(), glossary=GLOSSARY)
        last_classified = []
        run_records = []
        for run_idx in range(1, args.runs + 1):
            observer = ObservingClient(client_llm)
            t0 = time.perf_counter()
            corr_res = pipeline.correct_window(observer, [seg], context=(), glossary=GLOSSARY)
            elapsed = time.perf_counter() - t0
            edits = (corr_res.data or {}).get("edits", []) if corr_res.ok else []
            classified = classify_edits(edits, glossary=GLOSSARY, context_texts=(), segment_texts=[raw_asr])
            last_classified = classified

            intercepted: list[str] = []
            for raw_obj in observer.raw_outputs:
                rep = validators.validate_correction(corr_input, raw_obj)
                if not rep.ok:
                    raw_edits = raw_obj.get("edits") if isinstance(raw_obj, dict) else []
                    intercepted.append(f"raw_edits={raw_edits} errors={rep.errors}")

            p_errs = [e for e in corr_res.errors if e.startswith("[P")]
            w_codes = [w.split("]")[0][1:] for w in corr_res.report.warnings]
            run_records.append((elapsed, corr_res.ok, corr_res.attempts, len(p_errs), w_codes, classified, intercepted))
            print(
                f"  run {run_idx}: ok={corr_res.ok} attempts={corr_res.attempts} sec={elapsed:.3f}s "
                f"(vs recon {recon_sec:.3f}s) P_err={len(p_errs)} W={w_codes} "
                f"edits={[(e.src, e.dst, e.anchor) for e in classified]}"
            )
            if intercepted:
                print(f"    intercepted_before_retry: {intercepted}")

        anchored_txt = apply_edits_to_text(raw_asr, last_classified, mode="anchored_only")
        all_txt = apply_edits_to_text(raw_asr, last_classified, mode="all")
        display_txt = apply_edits_to_text(raw_asr, last_classified, mode="display")

        cer_raw = _calc_cer(ref_txt, raw_asr)
        cer_anchored = _calc_cer(ref_txt, anchored_txt)
        cer_all = _calc_cer(ref_txt, all_txt)

        totals_ref.append(normalize_for_cer(ref_txt))
        totals_raw.append(normalize_for_cer(raw_asr))
        totals_anchored.append(normalize_for_cer(anchored_txt))
        totals_all.append(normalize_for_cer(all_txt))

        print(f"  ANCHORED: {anchored_txt}")
        print(f"  DISPLAY : {display_txt}")
        print(f"  CER: raw={cer_raw * 100:.2f}% | anchored={cer_anchored * 100:.2f}% | all={cer_all * 100:.2f}%")

    print("\n=== 总体三档 CER ===")
    tot_raw = float(cer("".join(totals_ref), "".join(totals_raw)))
    tot_anch = float(cer("".join(totals_ref), "".join(totals_anchored)))
    tot_all = float(cer("".join(totals_ref), "".join(totals_all)))
    print(f"total_cer: raw={tot_raw * 100:.2f}% | anchored={tot_anch * 100:.2f}% | all={tot_all * 100:.2f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
