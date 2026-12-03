"""A8 校验规则全覆盖测试：补齐 12 个 Error 码与 5 个 Warn 码并用 AST+Hook 验证 100% 覆盖。

运行： python tests/test_error_warn_coverage.py
"""
from __future__ import annotations

import ast
import copy
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import validators  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def _load_json(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8-sig"))


def _load_text(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8-sig")


def _extract_validator_codes() -> tuple[set[str], set[str]]:
    src = (ROOT / "app" / "validators.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    err_codes: set[str] = set(validators.PURPOSE_CODES.values())
    for mapping in validators.KEYWORD_CODES.values():
        err_codes.update(mapping.values())
    err_codes.update(validators.PROPERTY_CODES.values())
    warn_codes: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"error", "warn"} and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    if node.func.attr == "error":
                        err_codes.add(arg0.value)
                    else:
                        warn_codes.add(arg0.value)
    return err_codes, warn_codes


def _codes(items: list[str]) -> set[str]:
    return {m.split("]")[0][1:] for m in items}


def _trigger_all_notes_codes() -> None:
    raw = _load_text("notes_a.input.txt")
    base = _load_json("notes_a.output.json")

    # R0 (schema enum / minLength), R7 (missing required key_points), R6 (>12 items)
    bad_r0 = copy.deepcopy(base)
    bad_r0["coverage"] = "invalid_enum"
    assert "R0" in _codes(validators.validate_notes(raw, bad_r0).errors)

    bad_r7 = copy.deepcopy(base)
    bad_r7.pop("key_points")
    assert "R7" in _codes(validators.validate_notes(raw, bad_r7).errors)

    bad_r6 = copy.deepcopy(base)
    bad_r6["key_points"] = [copy.deepcopy(base["key_points"][0]) for _ in range(6)]
    assert "R6" in _codes(validators.validate_notes(raw, bad_r6).errors)

    # R1 error (window mismatch) + R1 warn (missing WINDOW line)
    bad_r1 = copy.deepcopy(base)
    bad_r1["window_end_ts"] = 999.0
    assert "R1" in _codes(validators.validate_notes(raw, bad_r1).errors)

    no_hdr_raw = "\n".join(raw.splitlines()[1:])
    assert "R1" in _codes(validators.validate_notes(no_hdr_raw, base).warnings)

    # R2 (ts not from segments), R3 (ts out of window), R4 (evidence tampered), R5 (id mismatch)
    bad_ts = copy.deepcopy(base)
    bad_ts["key_points"][0]["start_ts"] = 129.5
    bad_ts["key_points"][0]["end_ts"] = 130.5
    assert "R2" in _codes(validators.validate_notes(raw, bad_ts).errors)

    out_win = copy.deepcopy(base)
    out_win["key_points"][0]["start_ts"] = 10.0
    out_win["key_points"][0]["end_ts"] = 20.0
    assert "R3" in _codes(validators.validate_notes(raw, out_win).errors)

    tampered = copy.deepcopy(base)
    tampered["key_points"][0]["evidence"] = "完全不存在于输入的一段长文本"
    assert "R4" in _codes(validators.validate_notes(raw, tampered).errors)

    bad_r5 = copy.deepcopy(base)
    bad_r5["key_points"][0]["id"] = "kp_09"
    assert "R5" in _codes(validators.validate_notes(raw, bad_r5).errors)

    # R8 warn (digit in text not in evidence)
    warn_r8 = copy.deepcopy(base)
    warn_r8["key_points"][0]["text"] = "二次函数顶点式有 99 个变式应用方法"
    assert "R8" in _codes(validators.validate_notes(raw, warn_r8).warnings)

    # R9 error (coverage=empty with items) + R9 warn (coverage=full with items)
    bad_r9 = copy.deepcopy(base)
    bad_r9["coverage"] = "empty"
    assert "R9" in _codes(validators.validate_notes(raw, bad_r9).errors)

    warn_r9 = copy.deepcopy(base)
    warn_r9["coverage"] = "full"
    assert "R9" in _codes(validators.validate_notes(raw, warn_r9).warnings)


def _trigger_all_rag_codes() -> None:
    slices = _load_text("rag_a.slices.txt")
    base = _load_json("rag_a.answered.json")

    # G0 (schema enum error) & G11 (conflict wrong type)
    bad_g0 = copy.deepcopy(base)
    bad_g0["status"] = "invalid_status"
    assert "G0" in _codes(validators.validate_rag(slices, bad_g0).errors)

    bad_g11 = copy.deepcopy(base)
    bad_g11["conflict"] = "yes"
    assert "G11" in _codes(validators.validate_rag(slices, bad_g11).errors)

    # G1 error (missing slice / tampered quote), G2 (ts mismatch), G3 (time_label mismatch)
    bad_g1 = copy.deepcopy(base)
    bad_g1["citations"][0]["slice_id"] = "S99"
    assert "G1" in _codes(validators.validate_rag(slices, bad_g1).errors)

    bad_g2 = copy.deepcopy(base)
    bad_g2["citations"][0]["start_ts"] = 0.0
    assert "G2" in _codes(validators.validate_rag(slices, bad_g2).errors)

    bad_g3 = copy.deepcopy(base)
    bad_g3["citations"][0]["time_label"] = "00:00:00~00:00:01"
    assert "G3" in _codes(validators.validate_rag(slices, bad_g3).errors)

    # G5 (answered without direct), G6 error (partial without tail/citations/missing), G7 (not_covered with citations)
    bad_g5 = copy.deepcopy(base)
    bad_g5["citations"][0]["relation"] = "supporting"
    assert "G5" in _codes(validators.validate_rag(slices, bad_g5).errors)

    bad_g6 = copy.deepcopy(base)
    bad_g6["status"] = "partial"
    bad_g6["missing"] = None
    assert "G6" in _codes(validators.validate_rag(slices, bad_g6).errors)

    bad_g7 = copy.deepcopy(base)
    bad_g7["status"] = "not_covered"
    assert "G7" in _codes(validators.validate_rag(slices, bad_g7).errors)

    # G8 (2 directs), G9 (>=25 char copy), G12 (dirty raw_output)
    bad_g8 = copy.deepcopy(base)
    c2 = copy.deepcopy(base["citations"][0])
    bad_g8["citations"] = [copy.deepcopy(c2), copy.deepcopy(c2)]
    assert "G8" in _codes(validators.validate_rag(slices, bad_g8).errors)

    bad_g9 = copy.deepcopy(base)
    long_slice = "  [S1] 0.0-5.0 老师: 二次函数顶点式可以一眼看出顶点坐标和对称轴位置非常方便好用。"
    bad_g9["answer"] = "二次函数顶点式可以一眼看出顶点坐标和对称轴位置非常方便好用"
    assert "G9" in _codes(validators.validate_rag(long_slice, bad_g9).errors)
    assert "G12" in _codes(validators.validate_rag(slices, base, raw_output="前置说明\n{}").errors)

    # G1 warn (empty slices), G4 warn (weak word), G6 warn (answered with non-null missing)
    assert "G1" in _codes(validators.validate_rag("", base).warnings)
    warn_rag = copy.deepcopy(base)
    warn_rag["answer"] = "这里可能决定开口方向。"
    warn_rag["missing"] = "未补充的内容"
    rep_w = validators.validate_rag(slices, warn_rag)
    assert {"G4", "G6"} <= _codes(rep_w.warnings)


def _trigger_all_cards_codes() -> None:
    notes = _load_json("cards_a.notes.json")
    base = _load_json("cards_a.output.json")

    # C0 (schema extra property), C1 (card_count mismatch), C12 (dirty raw output)
    bad_c0 = copy.deepcopy(base)
    bad_c0["extra_key"] = 1
    assert "C0" in _codes(validators.validate_cards(notes, bad_c0).errors)

    bad_c1 = copy.deepcopy(base)
    bad_c1["card_count"] = 999
    assert "C1" in _codes(validators.validate_cards(notes, bad_c1).errors)
    assert "C12" in _codes(validators.validate_cards(notes, base, raw_output="```json\n{}\n```").errors)

    # C2 (bad note_ref & tampered evidence), C3 (ts mismatch), C5 (leak), C6 (no ?), C11 (self ref)
    bad_c2 = copy.deepcopy(base)
    bad_c2["cards"][0]["note_ref"] = "kp_99"
    assert "C2" in _codes(validators.validate_cards(notes, bad_c2).errors)

    bad_c2_ev = copy.deepcopy(base)
    bad_c2_ev["cards"][0]["evidence"] = "不存在的卡片依据文本"
    assert "C2" in _codes(validators.validate_cards(notes, bad_c2_ev).errors)

    bad_c3 = copy.deepcopy(base)
    bad_c3["cards"][0]["start_ts"] = 999.0
    assert "C3" in _codes(validators.validate_cards(notes, bad_c3).errors)

    bad_c5_c6_c11 = copy.deepcopy(base)
    back_text = str(bad_c5_c6_c11["cards"][0]["back"])
    bad_c5_c6_c11["cards"][0]["front"] = f"如图所示{back_text}"
    rep = validators.validate_cards(notes, bad_c5_c6_c11)
    assert {"C5", "C6", "C11"} <= _codes(rep.errors)

    # C7 (duplicate back), C8 (covered mismatch), C9 (missing definition card), C10 (unsorted)
    bad_c7 = copy.deepcopy(base)
    bad_c7["cards"][1]["back"] = bad_c7["cards"][0]["back"]
    assert "C7" in _codes(validators.validate_cards(notes, bad_c7).errors)

    bad_c8 = copy.deepcopy(base)
    bad_c8["coverage"]["covered_refs"] = []
    assert "C8" in _codes(validators.validate_cards(notes, bad_c8).errors)

    bad_c9 = copy.deepcopy(base)
    for c in bad_c9["cards"]:
        if c["type"] == "definition":
            c["type"] = "formula"
    assert "C9" in _codes(validators.validate_cards(notes, bad_c9).errors)

    bad_c10 = copy.deepcopy(base)
    bad_c10["cards"] = list(reversed(bad_c10["cards"]))
    assert "C10" in _codes(validators.validate_cards(notes, bad_c10).errors)

    # C5 warn (front/back character overlap > 60% without 4-gram leak)
    warn_c5 = copy.deepcopy(base)
    warn_c5["cards"][0]["front"] = "甲乙丙？"
    warn_c5["cards"][0]["back"] = "甲乙和丙丁戊己庚辛壬癸的结论总结在此。"
    assert "C5" in _codes(validators.validate_cards(notes, warn_c5).warnings)


def _trigger_all_correction_codes() -> None:
    raw = (
        "GLOSSARY: sin|系数\n"
        "CONTEXT:\n"
        "#1 [0.0-2.0] 老师: 上节细数\n"
        "SEGMENTS:\n"
        "#2 [2.0-8.0] 老师: 正玄，第三题，大鱼鱼，这个细数和那个细数，细数一，细数二，细数三，细数四\n"
    )
    cases = [
        ({"schema_version": "2.0", "edits": []}, None),  # P1
        ({"schema_version": "1.0", "edits": []}, "```json\n{}\n```"),  # P1 raw
        ({"schema_version": "1.0", "edits": [{"seq": 1, "from": "细数", "to": "系数"}]}, None),  # P2
        ({"schema_version": "1.0", "edits": [{"seq": 2, "from": "不存在", "to": "不在再"}]}, None),  # P3
        ({"schema_version": "1.0", "edits": [{"seq": 2, "from": "细数", "to": "细数"}]}, None),  # P4
        ({"schema_version": "1.0", "edits": [
            {"seq": 2, "from": "细数一", "to": "系数一"},
            {"seq": 2, "from": "细数二", "to": "系数二"},
            {"seq": 2, "from": "细数三", "to": "系数三"},
            {"seq": 2, "from": "细数四", "to": "系数四"},
        ]}, None),  # P5
        ({"schema_version": "1.0", "edits": [{"seq": 2, "from": "大鱼鱼", "to": "大于零"}]}, None),  # P6
        ({"schema_version": "1.0", "edits": [{"seq": 2, "from": "第三题", "to": "第四题"}]}, None),  # P7
        ({"schema_version": "1.0", "edits": [{"seq": 2, "from": "大鱼鱼", "to": "大于>"}]}, None),  # P8
        ({"schema_version": "1.0", "edits": [{"seq": 2, "from": " 细数一", "to": " 系数一"}]}, None),  # P9
        ({"schema_version": "1.0", "edits": [{"seq": 2, "from": "正玄", "to": "sin"}]}, None),  # W1
        ({"schema_version": "1.0", "edits": [{"seq": 2, "from": "大鱼鱼", "to": "大鱼与"}]}, None),  # W2
    ]
    for obj, raw_out in cases:
        validators.validate_correction(raw, obj, raw_output=raw_out)


def test_required_12_errors_and_5_warns_triggered() -> None:
    seen_errors: set[str] = set()
    seen_warns: set[str] = set()
    orig_error = validators.Report.error
    orig_warn = validators.Report.warn

    def hook_error(self, code: str, message: str, summary: str | None = None) -> None:
        seen_errors.add(code)
        orig_error(self, code, message, summary)

    def hook_warn(self, code: str, message: str, summary: str | None = None) -> None:
        seen_warns.add(code)
        orig_warn(self, code, message, summary)

    validators.Report.error = hook_error  # type: ignore[method-assign]
    validators.Report.warn = hook_warn  # type: ignore[method-assign]
    try:
        _trigger_all_notes_codes()
        _trigger_all_rag_codes()
        _trigger_all_cards_codes()
        _trigger_all_correction_codes()
    finally:
        validators.Report.error = orig_error  # type: ignore[method-assign]
        validators.Report.warn = orig_warn  # type: ignore[method-assign]

    target_12_errors = {"R0", "R3", "R9", "G0", "G2", "G6", "G8", "G11", "C2", "C3", "C11", "C12"}
    target_5_warns = {"R1", "R9", "G1", "G4", "G6"}
    assert target_12_errors <= seen_errors, f"未覆盖目标 Error 码: {sorted(target_12_errors - seen_errors)}"
    assert target_5_warns <= seen_warns, f"未覆盖目标 Warn 码: {sorted(target_5_warns - seen_warns)}"

    ast_errors, ast_warns = _extract_validator_codes()
    assert ast_errors <= seen_errors, f"AST 全量 Error 码未 100% 覆盖，缺: {sorted(ast_errors - seen_errors)}"
    assert ast_warns <= seen_warns, f"AST 全量 Warn 码未 100% 覆盖，缺: {sorted(ast_warns - seen_warns)}"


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
