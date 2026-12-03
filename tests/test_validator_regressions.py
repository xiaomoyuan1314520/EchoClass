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


def test_rag_blocks_prompt_example_leak_and_contradictory_not_covered() -> None:
    slices_text = (
        "SLICES:\n"
        "  [S1] 0.0-4.0 二次函数的对称轴是直线 x 等于负二a分之b。\n"
        "  [S2] 4.0-9.0 它对应的纵坐标就是函数的极值。\n"
    )
    leaked = {
        "schema_version": "1.0",
        "status": "not_covered",
        "answer_type": "meta",
        "answer": "这节课没讲到。这节课的内容是二次函数顶点式、a 的符号与开口方向，以及课本第四十二页的作业。",
        "citations": [],
        "missing": "全篇切片未出现「对称轴」相关内容",
        "conflict": False,
        "followups": [],
    }
    rep = validators.validate_rag(slices_text, leaked, question="对称轴是什么")
    codes = {e.split("]")[0].lstrip("[") for e in rep.errors}
    assert "G1" in codes and "G7" in codes
    logs = "\n".join(rep.log_summary())
    assert "prompt_example_leak" in logs
    assert "not_covered_contradicts_slices" in logs
    assert "课本第四十二页" not in logs and "对称轴" not in logs


def test_normalize_rag_fixes_time_label_only_when_timestamps_match() -> None:
    from app.pipeline import _normalize_rag

    slices = [{"id": "S2", "start_ts": 4.6, "end_ts": 12.8, "speaker": "", "text": "二a分之b这个是x的坐标，然后它对应的y。"}]
    obj = {
        "schema_version": "1.0",
        "status": "answered",
        "answer_type": "definition",
        "answer": "对称轴对应横坐标位置是二a分之b，它对应的纵坐标则是函数极值。",
        "citations": [{
            "slice_id": "S2",
            "start_ts": 4.6,
            "end_ts": 12.8,
            "time_label": "00:04:06~00:02:08",
            "quote": "二a分之b这个是x的坐标",
            "relation": "direct",
        }],
        "missing": None,
        "conflict": False,
        "followups": [],
    }
    normed, changed, force_retry = _normalize_rag(copy.deepcopy(obj), slices)
    assert changed is True and force_retry is False
    assert normed["citations"][0]["time_label"] == "00:00:04~00:00:12"

    # 若模型篡改 start_ts，绝不代改 time_label，留给 G2 拦截
    tampered = copy.deepcopy(obj)
    tampered["citations"][0]["start_ts"] = 9.0
    untouched, changed2, _ = _normalize_rag(tampered, slices)
    assert changed2 is False and untouched["citations"][0]["time_label"] == "00:04:06~00:02:08"


def test_normalize_rag_moves_single_direct_citation_first() -> None:
    from app.pipeline import _normalize_rag

    slices = [
        {"id": "S1", "start_ts": 0.0, "end_ts": 4.5, "speaker": "", "text": "今天我们先复习二次函数对称轴定义。"},
        {"id": "S2", "start_ts": 4.6, "end_ts": 12.8, "speaker": "", "text": "二次函数顶点式的对称轴是直线x等于h。"},
    ]
    slices_text = (
        "SLICES:\n"
        "  [S1] 0.0-4.5 今天我们先复习二次函数对称轴定义。\n"
        "  [S2] 4.6-12.8 二次函数顶点式的对称轴是直线x等于h。\n"
    )
    cite_sup = {
        "slice_id": "S1",
        "start_ts": 0.0,
        "end_ts": 4.5,
        "time_label": "00:00:00~00:00:04",
        "quote": "今天我们先复习二次函数对称轴定义",
        "relation": "supporting",
    }
    cite_dir = {
        "slice_id": "S2",
        "start_ts": 4.6,
        "end_ts": 12.8,
        "time_label": "00:00:04~00:00:12",
        "quote": "二次函数顶点式的对称轴是直线x等于h",
        "relation": "direct",
    }
    base = {
        "schema_version": "1.0",
        "status": "answered",
        "answer_type": "definition",
        "answer": "课堂说明二次函数顶点式的对称轴为直线 x 等于 h，此前先做了复习引入。",
        "citations": [copy.deepcopy(cite_sup), copy.deepcopy(cite_dir)],
        "missing": None,
        "conflict": False,
        "followups": [],
    }
    reordered, changed, force_retry = _normalize_rag(copy.deepcopy(base), slices)
    assert changed is True and force_retry is False
    assert [c["slice_id"] for c in reordered["citations"]] == ["S2", "S1"]
    assert reordered["citations"][0]["relation"] == "direct"
    rep_ok = validators.validate_rag(slices_text, reordered, question="对称轴是什么")
    assert rep_ok.ok, f"重排后应通过校验: {rep_ok.errors}"

    # 2 条 direct 时绝不重排，保留给 G8 拦截
    two_directs = copy.deepcopy(base)
    dir_s1 = copy.deepcopy(cite_sup)
    dir_s1["relation"] = "direct"
    two_directs["citations"] = [copy.deepcopy(cite_sup), copy.deepcopy(cite_dir), dir_s1]
    untouched_two, changed_two, _ = _normalize_rag(two_directs, slices)
    assert changed_two is False
    assert [c["relation"] for c in untouched_two["citations"]] == ["supporting", "direct", "direct"]
    rep_g8 = validators.validate_rag(slices_text, untouched_two, question="对称轴是什么")
    assert any(e.startswith("[G8]") for e in rep_g8.errors)

    # 0 条 direct 时绝不动顺序，保留给 G5 拦截
    zero_direct = copy.deepcopy(base)
    zero_direct["citations"] = [copy.deepcopy(cite_sup)]
    untouched_zero, changed_zero, _ = _normalize_rag(zero_direct, slices)
    assert changed_zero is False
    rep_g5 = validators.validate_rag(slices_text, untouched_zero, question="对称轴是什么")
    assert any(e.startswith("[G5]") for e in rep_g5.errors)


def test_normalize_rag_handles_high_precision_slice_timestamps() -> None:
    from app.pipeline import _normalize_rag

    slices = [
        {"id": "S1", "start_ts": 0.0, "end_ts": 6.199126299994532, "speaker": "", "text": "函数一性的唯一性，如果利姆FX存在。那么这个极限唯一。"},
        {"id": "S2", "start_ts": 6.21, "end_ts": 5.99, "speaker": "", "text": "边界舍入检查占位片段。"},
    ]
    obj = {
        "schema_version": "1.0",
        "status": "answered",
        "answer_type": "definition",
        "answer": "课堂通过唯一性定理介绍了极限的性质。",
        "citations": [{
            "slice_id": "S1",
            "start_ts": 0.0,
            "end_ts": 6.2,
            "time_label": "00:00:00~00:01:02",
            "quote": "那么这个极限唯一",
            "relation": "direct",
        }],
        "missing": None,
        "conflict": False,
        "followups": [],
    }
    normed, changed, force_retry = _normalize_rag(copy.deepcopy(obj), slices)
    assert changed is True and force_retry is False
    assert normed["citations"][0]["time_label"] == "00:00:00~00:00:06"

    edge = copy.deepcopy(obj)
    edge["citations"][0]["slice_id"] = "S2"
    edge["citations"][0]["start_ts"] = 6.2
    edge["citations"][0]["end_ts"] = 6.0
    normed_edge, changed_edge, _ = _normalize_rag(edge, slices)
    assert changed_edge is True
    assert normed_edge["citations"][0]["time_label"] == "00:00:06~00:00:06"


def test_r4_allows_omitting_chunk_boundary_period_only() -> None:
    raw = (
        "WINDOW: 7.0-14.8\n"
        "[7.0-11.6] 定理二函数极限的局部有界限，如果内蒙FX。\n"
        "[11.7-14.8] 等于那么存在常数m等于零和。\n"
    )
    ok_obj = {
        "schema_version": "1.0",
        "window_start_ts": 7.0,
        "window_end_ts": 14.8,
        "coverage": "partial",
        "key_points": [
            {
                "id": "kp_01",
                "text": "定理二说明函数极限具有局部有界性并存在常数m",
                "evidence": "定理二函数极限的局部有界限，如果内蒙FX等于那么存在常数m等于零和",
                "keywords": ["函数极限", "局部有界性"],
                "start_ts": 7.0,
                "end_ts": 14.8,
            }
        ],
        "definitions": [],
        "emphasis": [],
        "todos": [],
        "prequestion": [],
    }
    ok_rep = validators.validate_notes(raw, ok_obj)
    assert ok_rep.ok, f"去掉切块边界句号不应触发 R4: {ok_rep.errors}"

    # 若篡改/删漏片段内部的文字，仍必须严格被 R4 拦截
    bad_obj = copy.deepcopy(ok_obj)
    bad_obj["key_points"][0]["evidence"] = "定理二函数极限局部有界限，如果内蒙FX等于那么存在常数m等于零和"
    bad_rep = validators.validate_notes(raw, bad_obj)
    assert any(e.startswith("[R4]") for e in bad_rep.errors)


def test_normalize_notes_trims_keywords_and_fixes_ids_without_touching_content() -> None:
    from app.pipeline import _normalize_notes

    obj = {
        "schema_version": "1.0",
        "window_start_ts": 0.0,
        "window_end_ts": 10.0,
        "coverage": "partial",
        "key_points": [
            {
                "id": "kp_09",
                "text": "若函数一阶导数非负则函数在区间单调递增",
                "evidence": "函数在区间内一阶导数大于等于零单调递增",
                "keywords": ["单调递增条件说明较长词条", "导数非负", "导数非负", "有限点", "闭区间连续", "开区间可导", "多余第七词"],
                "start_ts": 0.0,
                "end_ts": 10.0,
            }
        ],
        "definitions": [],
        "emphasis": [],
        "todos": [],
        "prequestion": [],
    }
    raw = "WINDOW: 0.0-10.0\n[0.0-10.0] 函数在区间内一阶导数大于等于零单调递增。\n"
    normed, changed, force_retry = _normalize_notes(copy.deepcopy(obj))
    assert changed is True and force_retry is False
    kp = normed["key_points"][0]
    assert kp["id"] == "kp_01"
    assert len(kp["keywords"]) == 5
    assert all(1 <= len(kw) <= 8 for kw in kp["keywords"])
    assert kp["text"] == obj["key_points"][0]["text"]
    assert kp["evidence"] == obj["key_points"][0]["evidence"]
    rep = validators.validate_notes(raw, normed)
    assert rep.ok, f"规整后应通过校验: {rep.errors}"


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
