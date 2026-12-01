"""RAG 检索预裁剪测试：规则对齐 prompts/02【检索裁剪规则】。"""
from __future__ import annotations

import json
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import pipeline, validators  # noqa: E402
from app.retrieval import select_slices  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
QUESTION = "二次函数顶点式的开口方向是什么？"
NOTE_TEXT = "二次函数顶点式决定开口方向"


def make_slice(index: int, text: str, step: float = 2.0) -> dict:
    start = index * step
    return {
        "id": f"S{index}",
        "start_ts": start,
        "end_ts": start + step,
        "speaker": "老师",
        "text": text,
    }


def make_notes() -> dict:
    return {
        "key_points": [{
            "id": "kp_01",
            "text": NOTE_TEXT,
            "start_ts": 100.0,
            "end_ts": 110.0,
        }]
    }


def large_slices(text: str = "二次函数顶点式开口方向随系数变化", count: int = 200) -> list[dict]:
    return [make_slice(index, text) for index in range(count)]


class CaptureClient:
    def __init__(self):
        self.user_content = ""

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        self.user_content = user_content
        return json.loads((FIX / "rag_a.answered.json").read_text(encoding="utf-8-sig"))


def test_small_course_bypasses() -> None:
    slices = [make_slice(index, "甲" * 100) for index in range(20)]
    result = select_slices(QUESTION, {}, slices)
    assert result.debug["bypass"] is True
    assert result.debug["total_chars"] == 2000
    assert result.selected == slices
    assert result.not_found is False


def test_true_unrelated_question_falls_back_without_empty() -> None:
    slices = [make_slice(index, "甲乙丙丁戊己庚辛") for index in range(200)]
    notes = {"key_points": [{"id": "kp_99", "text": "微积分定理", "start_ts": 100.0, "end_ts": 110.0}]}
    result = select_slices("今天天气怎么样", notes, slices)
    assert result.not_found is True
    assert result.selected
    assert result.debug["kept_chars"] <= 3000
    assert len(result.selected) <= 40


def test_note_window_keeps_matched_slice_and_neighbors() -> None:
    slices = large_slices()
    result = select_slices(QUESTION, make_notes(), slices)
    ids = {item["id"] for item in result.selected}
    assert "S51" in ids
    assert "S50" in ids and "S52" in ids
    assert result.debug["matched_notes"] == ["kp_01"]


def test_kept_within_char_and_slice_budget() -> None:
    text = "二次函数顶点式开口方向" + "甲" * 80
    slices = large_slices(text)
    result = select_slices(QUESTION, make_notes(), slices)
    assert result.debug["kept_chars"] <= 3000
    assert len(result.selected) <= 40
    assert result.debug["bypass"] is False


def test_selected_keeps_original_order_and_unique_ids() -> None:
    slices = large_slices()
    result = select_slices(QUESTION, make_notes(), slices)
    selected_ids = [item["id"] for item in result.selected]
    original_ids = [item["id"] for item in slices]
    assert len(selected_ids) == len(set(selected_ids))
    assert selected_ids == [sid for sid in original_ids if sid in set(selected_ids)]


def test_pipeline_pretrim_reaches_client_input() -> None:
    slices = large_slices()
    expected = select_slices(QUESTION, make_notes(), slices).selected
    client = CaptureClient()
    pipeline.answer_question(client, QUESTION, make_notes(), slices, pretrim=True)
    parsed = validators.parse_slices(client.user_content)
    assert set(parsed) == {item["id"] for item in expected}
    assert len(parsed) < len(slices)


def test_false_negative_recovered_by_loose_tokens() -> None:
    slices = [make_slice(index, "这节课讲函数图像") for index in range(200)]
    slices[150]["text"] = "作文要求下周交，写在方格本上"
    result = select_slices("作业交到哪里", {}, slices)
    assert "S150" in {item["id"] for item in result.selected}
    assert result.debug["fallback"] == "loose"


def test_truncation_keeps_tail_hit() -> None:
    slices = [make_slice(index, "填" * 1000) for index in range(200)]
    slices[-1]["text"] = "二次函数图像" + "甲" * 100
    notes = {"key_points": [{"id": "kp_01", "text": "二次函数", "start_ts": 398.0, "end_ts": 400.0}]}
    result = select_slices("二次函数", notes, slices)
    assert "S199" in {item["id"] for item in result.selected}
    assert result.debug["kept_chars"] <= 3000
    assert len(result.selected) <= 40


def test_jieba_warm_before_first_call() -> None:
    started = time.perf_counter()
    result = select_slices("短问题", {}, [make_slice(0, "短文本")])
    assert time.perf_counter() - started < 0.5
    assert result.selected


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
