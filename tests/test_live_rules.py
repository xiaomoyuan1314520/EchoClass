"""真模型暴露的规则回归：跨类别 evidence 共用与 4-gram 防刷。"""
from __future__ import annotations

import copy
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import validators  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
RAW = (FIX / "notes_a.input.txt").read_text(encoding="utf-8-sig")


def load_json(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8-sig"))


def r5_messages(report: validators.Report) -> list[str]:
    return [message for message in report.errors if message.startswith("[R5]")]


def test_notes_live_golden() -> None:
    obj = load_json("notes_live_2026-12-01.json")
    report = validators.validate_notes(RAW, obj)
    assert report.ok, report.text()


def test_cross_category_same_evidence_different_text_passes() -> None:
    obj = copy.deepcopy(load_json("notes_a.output.json"))
    obj["definitions"][0]["evidence"] = obj["key_points"][0]["evidence"]
    obj["definitions"][0]["statement"] = "这种写法的名称是二次函数的顶点式表达"
    report = validators.validate_notes(RAW, obj)
    assert not r5_messages(report), report.text()


def test_cross_category_same_evidence_same_meaning_reports_r5() -> None:
    obj = copy.deepcopy(load_json("notes_a.output.json"))
    obj["definitions"][0]["evidence"] = obj["key_points"][0]["evidence"]
    obj["definitions"][0]["statement"] = obj["key_points"][0]["text"] + "位置"
    report = validators.validate_notes(RAW, obj)
    assert r5_messages(report), report.text()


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
