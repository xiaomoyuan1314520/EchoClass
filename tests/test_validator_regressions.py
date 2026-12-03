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


def test_schema_length_and_g7_feedback_include_hints_without_leaking_text() -> None:
    raw = (FIX / "notes_a.input.txt").read_text(encoding="utf-8")
    obj = json.loads((FIX / "notes_a.output.json").read_text(encoding="utf-8-sig"))
    obj["key_points"][0]["text"] = "哨兵短句"
    obj["key_points"][1]["text"] = "哨兵超长句" * 20
    rep = validators.validate_notes(raw, obj)
    joined_err = "\n".join(rep.errors)
    joined_log = "\n".join(rep.log_summary())
    assert "最少需要 10 字" in joined_err and "当前 4 字" in joined_err
    assert "最多允许 60 字" in joined_err
    assert "哨兵" not in joined_log

    slices = (FIX / "rag_a.slices.txt").read_text(encoding="utf-8")
    rag_obj = json.loads((FIX / "rag_a.answered.json").read_text(encoding="utf-8-sig"))
    rag_obj["status"] = "not_covered"
    rag_obj["missing"] = "未涉及"
    rag_obj["answer"] = "哨兵未按规定开头回答二十个字以上的内容占位符。"
    rag_rep = validators.validate_rag(slices, rag_obj)
    rag_err = "\n".join(rag_rep.errors)
    rag_log = "\n".join(rag_rep.log_summary())
    assert "请改用 status='answered' 或 'partial'" in rag_err
    assert validators.NOT_COVERED_HEAD in rag_err
    assert "哨兵" not in rag_log

    obj_ev = json.loads((FIX / "notes_a.output.json").read_text(encoding="utf-8-sig"))
    obj_ev["key_points"][0]["evidence"] = "哨兵短"
    ev_rep = validators.validate_notes(raw, obj_ev)
    ev_err = "\n".join(ev_rep.errors)
    assert "禁止改写或跨段拼接" in ev_err
    assert "请至少扩写到" not in ev_err
    assert "哨兵" not in "\n".join(ev_rep.log_summary())


def test_r4_allows_verbatim_across_adjacent_segments_but_rejects_edits() -> None:
    raw = (
        "WINDOW: 9.7-19.0\n"
        "[9.7-15.8] 解我们的公式，求它的极值是四a分之四AC减。\n"
        "[15.9-19.0] 点b的平方。\n"
    )
    obj = {
        "schema_version": "1.0",
        "window_start_ts": 9.7,
        "window_end_ts": 19.0,
        "coverage": "partial",
        "key_points": [
            {
                "id": "kp_01",
                "text": "求二次函数极值的公式是四a分之四ac减b平方",
                "evidence": "解我们的公式，求它的极值是四a分之四AC减。点b的平方。",
                "keywords": ["二次函数", "极值"],
                "start_ts": 9.7,
                "end_ts": 19.0,
            }
        ],
        "definitions": [],
        "emphasis": [],
        "todos": [],
        "prequestion": [],
    }
    ok_rep = validators.validate_notes(raw, obj)
    assert ok_rep.ok, f"相邻切片逐字原文不应触发 R4: {ok_rep.errors}"

    bad_obj = copy.deepcopy(obj)
    bad_obj["key_points"][0]["evidence"] = "解我们的公式，求它的极值是四a分之四AC减b的平方"
    bad_rep = validators.validate_notes(raw, bad_obj)
    assert any(e.startswith("[R4]") for e in bad_rep.errors)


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
