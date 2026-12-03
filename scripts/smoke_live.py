"""真模型冒烟开关：默认 dry-run，仅 --live 才发请求。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import pipeline, validators  # noqa: E402
from app.client import build_clients  # noqa: E402
from app.payload import compose_cards_input, compose_rag_input, compose_window_input  # noqa: E402
from app.prompts import PROMPT_FILES, load_prompt  # noqa: E402
from app.settings import Endpoint, load_settings  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
QUESTION = "老师说的那个 a 到底是干嘛的？"


def _mask_base_url(base_url: str) -> str:
    parsed = urlparse(base_url)
    host = (parsed.hostname or "unknown").split(".")[0]
    return f"{parsed.scheme}://{host}/***"


def _print_endpoint(label: str, endpoint: Endpoint) -> None:
    key = "***" if endpoint.has_key else "<missing>"
    print(f"  {label}: base_url={_mask_base_url(endpoint.base_url)} model={endpoint.model_name} key={key}")


def _load_json(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8-sig"))


def _load_text(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8-sig")


def _recon_input() -> tuple[float, float, list[dict]]:
    raw = _load_text("notes_a.input.txt")
    bounds = validators.parse_window(raw)
    assert bounds is not None
    segments = [
        {"start_ts": start, "end_ts": end, "speaker": "", "text": text}
        for start, end, text in validators.parse_segments(raw)
    ]
    return bounds[0], bounds[1], segments


def _print_case(name: str, prompt_name: str, user_content: str) -> None:
    prompt = load_prompt(prompt_name)
    print(f"\n--- {name} ---")
    print(f"prompt: {PROMPT_FILES[prompt_name]} ({len(prompt)} chars)")
    print(prompt[:200].replace("\n", " ") + " …")
    print("user_content:")
    print(user_content)


def dry_run(profile: str | None = None) -> None:
    settings = load_settings(profile)
    print(f"DRY-RUN profile={settings.profile}")
    _print_endpoint("llm", settings.llm)
    _print_endpoint("asr", settings.asr)

    start, end, segments = _recon_input()
    _print_case("recon", "recon", compose_window_input(start, end, segments))

    notes = _load_json("notes_a.output.json")
    slices_text = _load_text("rag_a.slices.txt")
    slices = [
        {"id": sid, "start_ts": data["start"], "end_ts": data["end"], "speaker": "", "text": data["text"]}
        for sid, data in validators.parse_slices(slices_text).items()
    ]
    _print_case("rag", "rag", compose_rag_input(QUESTION, notes, slices))
    _print_case("cards", "cards", compose_cards_input(_load_json("cards_a.notes.json")))
    print("\n未发送任何请求。加 --live 才会调用模型。")


def _print_result(name: str, result) -> None:
    print(f"\n--- {name} ---")
    print(f"ok={result.ok} reason={result.reason} attempts={result.attempts}")
    if result.message:
        print(f"message={result.message}")
    print(result.report.text())


def live(profile: str | None = None) -> None:
    settings = load_settings(profile)
    print(f"LIVE profile={settings.profile}")
    _print_endpoint("llm", settings.llm)
    _print_endpoint("asr", settings.asr)
    client_llm, _ = build_clients(settings.llm, settings.asr)

    start, end, segments = _recon_input()
    _print_result("recon", pipeline.recon_window(client_llm, start, end, segments))

    notes = _load_json("notes_a.output.json")
    slices_text = _load_text("rag_a.slices.txt")
    slices = [
        {"id": sid, "start_ts": data["start"], "end_ts": data["end"], "speaker": "", "text": data["text"]}
        for sid, data in validators.parse_slices(slices_text).items()
    ]
    _print_result("rag", pipeline.answer_question(client_llm, QUESTION, notes, slices))

    _print_result("cards", pipeline.build_cards(client_llm, _load_json("cards_a.notes.json")))


def main() -> int:
    parser = argparse.ArgumentParser(description="EchoClass 真模型冒烟")
    parser.add_argument("--live", action="store_true", help="真正调用模型；默认 dry-run")
    parser.add_argument("--profile", default=None, help="指定配置 profile（如 dev / local / mixed / dcu）")
    args = parser.parse_args()
    if args.live:
        live(args.profile)
    else:
        dry_run(args.profile)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
