"""校验器回归测试：结构错误不重复报码。

运行： python tests/test_validator_regressions.py
"""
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


def test_key_points_cap_reports_r6_once() -> None:
    raw = (FIX / "notes_a.input.txt").read_text(encoding="utf-8")
    obj = json.loads((FIX / "notes_a.output.json").read_text(encoding="utf-8-sig"))
    pairs = validators.parse_segments(raw)
    while len(obj["key_points"]) < 6:
        index = len(obj["key_points"]) + 1
        start, end, evidence = pairs[index - 1]
        extra = copy.deepcopy(obj["key_points"][0])
        extra["id"] = f"kp_{index:02d}"
        extra["text"] = f"课堂片段{index}补充了一个可定位的要点内容"
        extra["evidence"] = evidence
        extra["keywords"] = ["补充", "要点", "定位"]
        extra["start_ts"] = start
        extra["end_ts"] = end
        obj["key_points"].append(extra)

    report = validators.validate_notes(raw, obj)
    r6 = [message for message in report.errors if message.startswith("[R6]")]
    assert len(r6) == 1, f"R6 应只报一次，实际 {r6}"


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
