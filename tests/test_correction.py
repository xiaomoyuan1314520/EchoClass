"""ASR 错字纠正旁路测试：P1~P9、W1/W2、多音字、锚点三档应用、并行旁路与隐私哨兵。

运行： python tests/test_correction.py
"""
from __future__ import annotations

import copy
import json
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import pipeline, validators  # noqa: E402
from app.asr import Segment, SegmentQueue  # noqa: E402
from app.client import ApiError, ChatOptions  # noqa: E402
from app.correction import (ClassifiedEdit, apply_edits_to_notes_display,  # noqa: E402
                            apply_edits_to_segments, apply_edits_to_text,
                            classify_edits)
from app.metrics import MetricsRecorder  # noqa: E402
from app.scheduler import WindowScheduler  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def load_json(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8-sig"))


def load_text(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8-sig")


def codes(report: validators.Report) -> set[str]:
    return {msg.split("]")[0][1:] for msg in report.errors}


def warn_codes(report: validators.Report) -> set[str]:
    return {msg.split("]")[0][1:] for msg in report.warnings}


def test_correction_fixtures_pass() -> None:
    rep_a = validators.validate_correction(
        load_text("correction_a.input.txt"), load_json("correction_a.output.json")
    )
    assert rep_a.ok, rep_a.text()
    rep_b = validators.validate_correction(
        load_text("correction_b.input.txt"), load_json("correction_b.output.json")
    )
    assert rep_b.ok and not rep_b.warnings, rep_b.text()


def test_p1_schema_and_pure_json() -> None:
    raw = load_text("correction_b.input.txt")
    valid = {"schema_version": "1.0", "edits": []}
    rep_fence = validators.validate_correction(raw, valid, raw_output="```json\n{}\n```")
    assert "P1" in codes(rep_fence)

    bad_extra = {
        "schema_version": "1.0",
        "edits": [{"seq": 40, "from": "一页", "to": "一页", "reason": "extra"}],
    }
    assert "P1" in codes(validators.validate_correction(raw, bad_extra))

    too_many = {
        "schema_version": "1.0",
        "edits": [{"seq": 40, "from": "好", "to": "号"} for _ in range(21)],
    }
    assert "P1" in codes(validators.validate_correction(raw, too_many))


def test_p2_p3_p4_p5_rules() -> None:
    raw = (
        "GLOSSARY: 系数|顶点式\n"
        "CONTEXT:\n"
        "#11 [0.0-4.0] 老师: 复习细数\n"
        "SEGMENTS:\n"
        "#12 [4.0-10.0] 老师: 这个细数和那个细数决定开口，细数一，细数二，细数三，细数四\n"
    )
    # P2 context / missing seq
    assert "P2" in codes(validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 11, "from": "细数", "to": "系数"}]}
    ))
    assert "P2" in codes(validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 99, "from": "细数", "to": "系数"}]}
    ))
    # P3 not found / ambiguous
    assert "P3" in codes(validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 12, "from": "不存在", "to": "不在再"}]}
    ))
    assert "P3" in codes(validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 12, "from": "细数", "to": "系数"}]}
    ))
    # Expanded unique locator passes P3
    ok_rep = validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 12, "from": "这个细数", "to": "这个系数"}]}
    )
    assert ok_rep.ok, ok_rep.text()

    # P4 identity / substring
    assert "P4" in codes(validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 12, "from": "开口", "to": "开口"}]}
    ))
    assert "P4" in codes(validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 12, "from": "决定", "to": "决定性"}]}
    ))

    # P5 overlapping spans
    assert "P5" in codes(validators.validate_correction(
        raw, {
            "schema_version": "1.0",
            "edits": [
                {"seq": 12, "from": "这个细数", "to": "这个系数"},
                {"seq": 12, "from": "细数和", "to": "系数和"},
            ],
        }
    ))
    # P5 >3 edits in one seq
    assert "P5" in codes(validators.validate_correction(
        raw, {
            "schema_version": "1.0",
            "edits": [
                {"seq": 12, "from": "细数一", "to": "系数一"},
                {"seq": 12, "from": "细数二", "to": "系数二"},
                {"seq": 12, "from": "细数三", "to": "系数三"},
                {"seq": 12, "from": "细数四", "to": "系数四"},
            ],
        }
    ))


def test_p6_heteronym_and_rejections_plus_p7_p8_p9() -> None:
    raw = (
        "GLOSSARY: sin|系数|大于零\n"
        "CONTEXT:\n"
        "SEGMENTS:\n"
        "#20 [1.0-5.0] 老师: a 大鱼鱼，作业第三题，航业长找，x乘x，正玄函数\n"
    )
    # P6 blocks 大鱼鱼 -> 大于零 (鱼 yu vs 零 ling distance=4 > 2)
    rep_fish = validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 20, "from": "大鱼鱼", "to": "大于零"}]}
    )
    assert "P6" in codes(rep_fish), rep_fish.text()

    # P6 heteronym=True: 航(hang)业(ye)长(chang/zhang)找(zhao) -> 行(hang/xing)业(ye)掌(zhang)着(zhe/zhao)
    # Wait: 长度3字以内 diff: 航->行(hang vs hang=0), 长->掌(zhang vs zhang=0), 找->着(zhao vs zhao=0)
    rep_poly = validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 20, "from": "航业长找", "to": "行业掌着"}]}
    )
    assert rep_poly.ok, rep_poly.text()

    # P6 >3 diff positions rejected
    raw_long = "GLOSSARY:\nCONTEXT:\nSEGMENTS:\n#21 [1.0-3.0] 老师: 顶点是细数\n"
    rep_four = validators.validate_correction(
        raw_long, {"schema_version": "1.0", "edits": [{"seq": 21, "from": "顶点是细", "to": "鼎电式系"}]}
    )
    assert "P6" in codes(rep_four)

    # P6 non-hanzi mismatch rejected
    rep_alpha = validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 20, "from": "x乘x", "to": "y乘x"}]}
    )
    assert "P6" in codes(rep_alpha)

    # W1 alpha glossary exempts P6
    rep_w1 = validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 20, "from": "正玄", "to": "sin"}]}
    )
    assert rep_w1.ok and "W1" in warn_codes(rep_w1), rep_w1.text()

    # P7 digit fidelity
    rep_p7 = validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 20, "from": "第三题", "to": "第四题"}]}
    )
    assert "P7" in codes(rep_p7)

    # P8 symbol fidelity
    rep_p8 = validators.validate_correction(
        raw, {"schema_version": "1.0", "edits": [{"seq": 20, "from": "大鱼鱼", "to": "大于>"}]}
    )
    assert "P8" in codes(rep_p8)

    # P9 boundary whitespace / control chars
    raw_ws = "GLOSSARY:\nCONTEXT:\nSEGMENTS:\n#22 [1.0-3.0] 老师: 我们 细数\n"
    rep_p9 = validators.validate_correction(
        raw_ws, {"schema_version": "1.0", "edits": [{"seq": 22, "from": " 细数", "to": " 系数"}]}
    )
    assert "P9" in codes(rep_p9)

    # W2 unanchored warning
    raw_w2 = "GLOSSARY: 函数\nCONTEXT:\nSEGMENTS:\n#23 [1.0-3.0] 老师: 求他的导数，顶点是\n"
    rep_w2 = validators.validate_correction(
        raw_w2, {"schema_version": "1.0", "edits": [{"seq": 23, "from": "顶点是", "to": "顶点式"}]}
    )
    assert rep_w2.ok and "W2" in warn_codes(rep_w2), rep_w2.text()


def test_classify_apply_modes_raw_text_and_notes_display() -> None:
    text_s1 = "这个细数，求导是，顶点是"
    s1 = Segment(1, "c1", 0.0, 4.0, "老师", text_s1, text_s1)
    assert s1.raw_text == "这个细数，求导是，顶点是"

    edits = [
        {"seq": 1, "from": "细数", "to": "系数"},
        {"seq": 1, "from": "顶点是", "to": "顶点式"},
        {"seq": 1, "from": "导是", "to": "导数"},
    ]
    classified = classify_edits(
        edits,
        glossary=["系数"],
        context_texts=["上一窗我们求了顶点式"],
        segment_texts=[s1.raw_text],
    )
    assert [e.anchor for e in classified] == ["glossary", "context", "none"]

    assert apply_edits_to_text(s1.raw_text, classified, mode="anchored_only") == "这个系数，求导是，顶点式"
    assert apply_edits_to_text(s1.raw_text, classified, mode="all") == "这个系数，求导数，顶点式"
    assert apply_edits_to_text(s1.raw_text, classified, mode="display") == "这个系数，求导是〔建议：导数〕，顶点式"

    anchored_updates = apply_edits_to_segments([s1], classified, mode="anchored_only")
    queue = SegmentQueue()
    queue.append(s1)
    assert queue.apply_anchored_texts(anchored_updates) == 1
    stored = queue.all()[0]
    assert stored.raw_text == "这个细数，求导是，顶点是"
    assert stored.text == "这个系数，求导是，顶点式"
    # recon R4 使用 raw_text；RAG/卡片 slice 使用有锚替换后的 text
    assert stored.to_payload()["text"] == stored.raw_text
    assert stored.to_slice("S1")["text"] == stored.text

    notes = {
        "schema_version": "1.0",
        "window_start_ts": 0.0,
        "window_end_ts": 4.0,
        "coverage": "full",
        "key_points": [
            {
                "id": "kp_01",
                "text": "关注系数与导数概念",
                "evidence": "这个细数，求导是，顶点是",
                "start_ts": 0.0,
                "end_ts": 4.0,
            }
        ],
        "definitions": [],
        "emphasis": [],
        "todos": [],
        "prequestion": [],
    }
    display_notes = apply_edits_to_notes_display(notes, classified, raw_segments=[s1])
    assert display_notes is not None
    assert display_notes["key_points"][0]["evidence"] == "这个系数，求导是〔建议：导数〕，顶点式"
    # 原 notes 未被原地修改
    assert notes["key_points"][0]["evidence"] == "这个细数，求导是，顶点是"


class ParallelRoutingClient:
    def __init__(self, *, delay_sec: float = 0.0, corr_fail: bool = False):
        self.delay_sec = delay_sec
        self.corr_fail = corr_fail
        self.calls: list[tuple[str, str, ChatOptions | None]] = []
        self.lock = threading.Lock()

    def chat_json(self, system_prompt: str, user_content: str, opts: ChatOptions | None = None) -> dict:
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        is_corr = "ASR 转写纠错器" in system_prompt
        with self.lock:
            self.calls.append(("correction" if is_corr else "recon", user_content, opts))
        if is_corr:
            if self.corr_fail:
                raise ApiError(503, "correction unavailable")
            if "#2 " in user_content:
                return {"schema_version": "1.0", "edits": [{"seq": 2, "from": "顶点是", "to": "顶点式"}]}
            return {"schema_version": "1.0", "edits": []}
        bounds = validators.parse_window(user_content)
        assert bounds is not None
        start, end = bounds
        segs = validators.parse_segments(user_content)
        ev = segs[0][2] if segs else "空白"
        return {
            "schema_version": "1.0",
            "window_start_ts": start,
            "window_end_ts": end,
            "coverage": "full",
            "key_points": [
                {
                    "id": "kp_01",
                    "text": "二次函数顶点式是重要考点",
                    "keywords": ["二次函数", "顶点式"],
                    "evidence": ev,
                    "start_ts": segs[0][0],
                    "end_ts": segs[0][1],
                }
            ] if segs else [],
            "definitions": [],
            "emphasis": [],
            "todos": [],
            "prequestion": [],
        }


def test_scheduler_parallel_bypass_and_silent_fallback() -> None:
    queue = SegmentQueue()
    queue.append(Segment(1, "c1", 0.0, 5.0, "老师", "上节课讲一般式和顶点式", "上节课讲一般式和顶点式"))
    client = ParallelRoutingClient(delay_sec=0.25)
    scheduler = WindowScheduler(client, queue, enable_correction=True, glossary=["顶点式"])

    t0 = time.monotonic()
    r1 = scheduler.tick(0.0, force=True)
    elapsed = time.monotonic() - t0
    assert r1 is not None and r1.pipeline is not None and r1.pipeline.ok, r1.pipeline.report.text()
    assert r1.correction is not None and r1.correction.ok
    assert elapsed < 0.45, f"未实现真并行，总耗时 {elapsed:.3f}s"

    # 第二窗应把第一窗原文纳入 CONTEXT，并对 #2 生效 glossary 补丁
    queue.append(Segment(2, "c2", 30.0, 36.0, "老师", "二次函数顶点是很重要考点", "二次函数顶点是很重要考点"))
    r2 = scheduler.tick(30.0, force=True)
    assert r2 is not None and r2.pipeline is not None and r2.pipeline.ok, r2.pipeline.report.text()
    assert r2.correction is not None and r2.correction.ok
    assert r2.classified_edits == (ClassifiedEdit(2, "顶点是", "顶点式", "glossary"),)
    assert r2.display_segments[0]["text"] == "二次函数顶点式很重要考点"
    assert r2.display_data is not None
    assert r2.display_data["key_points"][0]["evidence"] == "二次函数顶点式很重要考点"
    # 队列中已更新有锚 text，且保留原始 raw_text
    s2 = [s for s in queue.all() if s.seq == 2][0]
    assert s2.raw_text == "二次函数顶点是很重要考点"
    assert s2.text == "二次函数顶点式很重要考点"
    # 检查参数：temperature=0, max_tokens=600, json_mode=True
    corr_calls = [c for c in client.calls if c[0] == "correction"]
    assert corr_calls[-1][2] is not None
    assert corr_calls[-1][2].temperature == 0.0
    assert corr_calls[-1][2].max_tokens == 600
    assert corr_calls[-1][2].json_mode is True
    assert "#1 [0.0-5.0] 老师: 上节课讲一般式和顶点式" in corr_calls[-1][1]

    # 纠错失败时不中断 recon、不出降级横幅，metrics 可记录
    q_fail = SegmentQueue()
    q_fail.append(Segment(1, "c1", 0.0, 5.0, "老师", "今天讲顶点是重点内容", "今天讲顶点是重点内容"))
    fail_sched = WindowScheduler(ParallelRoutingClient(corr_fail=True), q_fail, enable_correction=True)
    rf = fail_sched.tick(0.0, force=True)
    assert rf is not None and rf.pipeline is not None and rf.pipeline.ok
    assert rf.correction is not None and not rf.correction.ok
    assert rf.banners == ()
    assert any(log.level == "warning" and "correction" in log.message for log in rf.logs)
    assert rf.display_segments[0]["text"] == "今天讲顶点是重点内容"
    rec = MetricsRecorder()
    rec.record_window(rf)
    assert "correction_total" in rec.render()


def test_correction_privacy_sentinel() -> None:
    sentinel = "隐私哨兵ZQX7"
    raw = (
        f"GLOSSARY: {sentinel}术语\n"
        f"CONTEXT:\n#1 [0.0-1.0] 老师: {sentinel}前文\n"
        f"SEGMENTS:\n#2 [1.0-3.0] 老师: {sentinel}大鱼鱼错误\n"
    )
    bad = {
        "schema_version": "1.0",
        "edits": [
            {"seq": 2, "from": f"{sentinel}大鱼鱼", "to": f"{sentinel}大于零"},
            {"seq": 1, "from": sentinel, "to": f"{sentinel}补"},
        ],
    }
    rep = validators.validate_correction(raw, bad)
    assert not rep.ok
    for text_blob in [*rep.log_summary(), *rep.warning_summary()]:
        assert sentinel not in text_blob, f"摘要泄漏隐私哨兵: {text_blob}"

    # W2 无锚告警与调度失败日志/metrics 均不得泄漏哨兵
    w2_raw = f"GLOSSARY:\nCONTEXT:\nSEGMENTS:\n#3 [3.0-5.0] 老师: 顶点是{sentinel}\n"
    w2_rep = validators.validate_correction(
        w2_raw, {"schema_version": "1.0", "edits": [{"seq": 3, "from": "顶点是", "to": "顶点式"}]}
    )
    assert w2_rep.ok
    for text_blob in w2_rep.warning_summary():
        assert sentinel not in text_blob

    class BadCorrectionClient:
        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            if "ASR 转写纠错器" in system_prompt:
                return {"schema_version": "1.0", "edits": [{"seq": 99, "from": sentinel, "to": f"{sentinel}改"}]}
            bounds = validators.parse_window(user_content)
            return {
                "schema_version": "1.0",
                "window_start_ts": bounds[0],
                "window_end_ts": bounds[1],
                "coverage": "empty",
                "key_points": [], "definitions": [], "emphasis": [], "todos": [], "prequestion": [],
            }

    q = SegmentQueue()
    q.append(Segment(1, "c1", 0.0, 2.0, "老师", f"今天讲{sentinel}", f"今天讲{sentinel}"))
    sched = WindowScheduler(BadCorrectionClient(), q, enable_correction=True)
    res = sched.tick(0.0, force=True)
    assert res is not None
    rec = MetricsRecorder()
    rec.record_window(res)
    for log in res.logs:
        assert sentinel not in log.message
        assert all(sentinel not in err for err in log.errors)
    assert sentinel not in rec.render()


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
