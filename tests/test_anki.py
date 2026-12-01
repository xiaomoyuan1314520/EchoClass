"""genanki 导出测试：用 sqlite3 验证 .apkg 内容与 GUID 稳定性。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import traceback
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.anki import build_apkg  # noqa: E402


def sample_cards() -> list[dict]:
    return [
        {
            "id": "c01",
            "front": "顶点式的完整表达式是什么？",
            "back": "顶点式是 y=a(x-h)^2+k。",
            "note_ref": "df_01",
            "type": "definition",
            "start_ts": 128.0,
            "end_ts": 131.2,
        },
        {
            "id": "c02",
            "front": "系数 a 的符号决定什么？",
            "back": "a 的符号决定抛物线开口方向。",
            "note_ref": "kp_02",
            "type": "key_point",
            "start_ts": 135.0,
            "end_ts": 141.6,
        },
    ]


def note_rows(apkg: Path) -> list[tuple[str, str, str]]:
    with zipfile.ZipFile(apkg) as archive:
        with tempfile.TemporaryDirectory() as directory:
            collection = archive.extract("collection.anki2", directory)
            connection = sqlite3.connect(collection)
            try:
                return connection.execute("SELECT guid, flds, tags FROM notes").fetchall()
            finally:
                connection.close()


def test_apkg_sqlite_notes_count() -> None:
    cards = sample_cards()
    with tempfile.TemporaryDirectory() as directory:
        apkg = build_apkg(cards, "lesson-a", "EchoClass A", Path(directory) / "a.apkg")
        rows = note_rows(apkg)
        assert len(rows) == len(cards)
        assert "00:02:08~00:02:11" in rows[0][1]


def test_guids_stable_across_reruns() -> None:
    cards = sample_cards()
    with tempfile.TemporaryDirectory() as directory:
        first = build_apkg(cards, "lesson-a", "EchoClass A", Path(directory) / "first.apkg")
        second = build_apkg(cards, "lesson-a", "EchoClass A", Path(directory) / "second.apkg")
        assert {row[0] for row in note_rows(first)} == {row[0] for row in note_rows(second)}


def test_guids_differ_across_lessons() -> None:
    cards = sample_cards()
    with tempfile.TemporaryDirectory() as directory:
        first = build_apkg(cards, "lesson-a", "EchoClass A", Path(directory) / "a.apkg")
        second = build_apkg(cards, "lesson-b", "EchoClass B", Path(directory) / "b.apkg")
        guids_a = {row[0] for row in note_rows(first)}
        guids_b = {row[0] for row in note_rows(second)}
        assert guids_a.isdisjoint(guids_b)
        assert "df_01" in note_rows(first)[0][2]


def test_empty_cards_rejected() -> None:
    with tempfile.TemporaryDirectory() as directory:
        try:
            build_apkg([], "lesson-a", "EchoClass A", Path(directory) / "empty.apkg")
        except ValueError as exc:
            assert "cards" in str(exc)
        else:
            raise AssertionError("空 cards 应抛 ValueError")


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
