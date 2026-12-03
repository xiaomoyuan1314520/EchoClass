"""SQLite 课程会话存储与整课笔记/切片聚合单元测试。"""
from __future__ import annotations

import re
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import payload  # noqa: E402
from app.asr import Segment  # noqa: E402
from app.store import LessonStore, build_lesson_slices, merge_lesson_notes  # noqa: E402


def _make_window_view(start: float, end: float, seq_range: tuple[int, int], *, kp_text: str, df_stmt: str | None = None) -> dict:
    data = {
        "schema_version": "1.0",
        "window_start_ts": start,
        "window_end_ts": end,
        "coverage": "full",
        "key_points": [
            {
                "id": "kp_01",
                "text": kp_text,
                "evidence": kp_text[:10],
                "keywords": ["函数", "重点"],
                "start_ts": start,
                "end_ts": end,
            }
        ],
        "definitions": [],
        "emphasis": [],
        "todos": [],
        "prequestion": [],
    }
    if df_stmt is not None:
        data["definitions"].append(
            {
                "id": "df_01",
                "term": "顶点式",
                "statement": df_stmt,
                "formula_or_latex": "y=a(x-h)^2+k",
                "evidence": df_stmt[:10],
                "start_ts": start,
                "end_ts": end,
            }
        )
    return {
        "window_start": start,
        "window_end": end,
        "seq_range": list(seq_range),
        "data": data,
        "display_data": {"key_points": [{"text": kp_text + "〔建议：修正〕"}]},
        "banners": [],
    }


def test_lesson_store_persists_across_reopen() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "echo.db"
        store1 = LessonStore(db)
        lesson = store1.create_lesson("二次函数第一讲", glossary=["顶点式", "对称轴"], enable_correction=True)
        lid = lesson["lesson_id"]
        assert lesson["status"] == "live"
        assert lesson["glossary"] == ["顶点式", "对称轴"]

        store1.append_window_view(lid, _make_window_view(0.0, 10.0, (1, 2), kp_text="二次函数顶点式能直接读出顶点"))
        store1.upsert_segments(
            lid,
            [
                Segment(seq=1, chunk_id="c0001", start_ts=0.0, end_ts=5.0, speaker="", text="来看二次函数的顶点式", fingerprint="来看二次函数的顶点式", raw_text="来看二次函数的顶点是"),
                Segment(seq=2, chunk_id="c0002", start_ts=5.0, end_ts=10.0, speaker="", text="顶点坐标就是 h 逗号 k", fingerprint="顶点坐标就是h逗号k"),
            ],
        )
        store1.append_qa(lid, "顶点式是什么？", True, {"answer": "y=a(x-h)^2+k"}, None)
        store1.save_cards(lid, True, {"schema_version": "1.0", "card_count": 1, "cards": [{"id": "c01"}]}, None)
        store1.update_lesson_status(lid, "ended", ended_at=1234.5)

        store2 = LessonStore(db)
        loaded = store2.get_lesson(lid)
        assert loaded is not None and loaded["status"] == "ended" and loaded["ended_at"] == 1234.5
        listed = store2.list_lessons()
        assert len(listed) == 1 and listed[0]["window_count"] == 1 and listed[0]["segment_count"] == 2
        assert len(store2.get_window_views(lid)) == 1
        assert len(store2.get_qa_history(lid)) == 1
        cards = store2.get_cards(lid)
        assert cards is not None and cards["data"]["card_count"] == 1


def test_merge_lesson_notes_renumbers_dedups_and_feeds_payload() -> None:
    v1 = _make_window_view(0.0, 12.0, (1, 2), kp_text="二次函数顶点式能直接读出顶点", df_stmt="y=a(x-h)^2+k 为二次函数顶点式")
    v2 = _make_window_view(0.0, 12.0, (1, 2), kp_text="二次函数顶点式能直接读出顶点")  # 重复窗口应去重
    v3 = _make_window_view(12.0, 28.0, (3, 4), kp_text="系数 a 的符号决定抛物线开口方向")
    v_failed = {"window_start": 28.0, "window_end": 35.0, "seq_range": [5, 5], "data": None, "banners": []}

    merged = merge_lesson_notes([v1, v2, v3, v_failed])
    assert merged["schema_version"] == "1.0"
    assert merged["window_start_ts"] == 0.0
    assert merged["window_end_ts"] == 28.0
    assert merged["coverage"] == "full"
    assert [kp["id"] for kp in merged["key_points"]] == ["kp_01", "kp_02"]
    assert [df["id"] for df in merged["definitions"]] == ["df_01"]
    assert all(re.match(r"^kp_[0-9]{2}$", kp["id"]) for kp in merged["key_points"])
    # 确认干净笔记未被 display_data 污染，且可直接拼装 cards / rag 输入
    assert "〔建议" not in merged["key_points"][0]["text"]
    cards_in = payload.compose_cards_input(merged)
    assert "kp_02" in cards_in


def test_build_lesson_slices_uses_anchored_text_only() -> None:
    segs = [
        Segment(seq=2, chunk_id="c0002", start_ts=5.0, end_ts=10.0, speaker="", text="开口方向向上", fingerprint="开口方向向上"),
        Segment(seq=1, chunk_id="c0001", start_ts=0.0, end_ts=5.0, speaker="", text="今天看顶点式", fingerprint="今天看顶点式", raw_text="今天看顶点是"),
    ]
    slices = build_lesson_slices(segs)
    assert [s["id"] for s in slices] == ["S1", "S2"]
    assert slices[0]["text"] == "今天看顶点式"
    assert "顶点是" not in slices[0]["text"]


def test_build_lesson_slices_merges_short_tail_fragments() -> None:
    segs = [
        Segment(seq=1, chunk_id="c1", start_ts=9.7, end_ts=15.8, speaker="", text="解我们的公式，求它的极值是四a分之四AC减。", fingerprint="a"),
        Segment(seq=2, chunk_id="c2", start_ts=15.9, end_ts=19.0, speaker="", text="点b的平方。", fingerprint="b"),
        Segment(seq=3, chunk_id="c3", start_ts=25.0, end_ts=27.0, speaker="", text="好了。", fingerprint="c"),
    ]
    slices = build_lesson_slices(segs, merge_short=True)
    assert len(slices) == 2
    assert slices[0]["id"] == "S1"
    assert slices[0]["start_ts"] == 9.7 and slices[0]["end_ts"] == 19.0
    assert slices[0]["text"] == "解我们的公式，求它的极值是四a分之四AC减。点b的平方。"
    assert slices[1]["id"] == "S2" and slices[1]["text"] == "好了。"


def test_delete_lesson_and_clear_qa_cascade() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LessonStore(Path(tmp) / "del.db")
        l1 = store.create_lesson("待删课程")
        lid = l1["lesson_id"]
        store.upsert_segments(lid, [Segment(seq=1, chunk_id="c1", start_ts=0.0, end_ts=4.0, speaker="", text="测试段落", fingerprint="测试段落")])
        store.append_qa(lid, "问题1", True, {"answer": "ok"}, None)
        store.save_cards(lid, True, {"card_count": 1, "cards": []}, None)

        assert store.clear_qa_history(lid) == 1
        assert store.get_qa_history(lid) == []
        assert store.delete_lesson(lid) is True
        assert store.delete_lesson(lid) is False
        assert store.get_lesson(lid) is None
        assert store.get_segments(lid) == []
        assert store.get_cards(lid) is None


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
