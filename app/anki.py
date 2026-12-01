"""用 genanki 导出 Anki 牌组；禁止自写 .apkg 格式。"""
from __future__ import annotations

import hashlib
from pathlib import Path

import genanki

from .validators import hhmmss


def _stable_id(prefix: str, lesson_id: str) -> int:
    digest = hashlib.sha256(f"{prefix}:{lesson_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def build_apkg(cards: list[dict], lesson_id: str, deck_name: str, out_path: Path) -> Path:
    """构建 .apkg；空卡片列表直接报错，不生成空牌组。"""
    if not cards:
        raise ValueError("cards 不能为空，拒绝生成空牌组")

    model = genanki.Model(
        _stable_id("model", lesson_id),
        f"EchoClass {lesson_id}",
        fields=[
            {"name": "Front"},
            {"name": "Back"},
            {"name": "TimeLabel"},
        ],
        templates=[{
            "Name": "EchoClass Basic",
            "qfmt": "{{Front}}",
            "afmt": "{{FrontSide}}<hr id=answer>{{Back}}",
        }],
    )
    deck = genanki.Deck(_stable_id("deck", lesson_id), deck_name)

    for card in cards:
        start = float(card["start_ts"])
        end = float(card["end_ts"])
        time_label = f"{hhmmss(start)}~{hhmmss(end)}"
        tags = [str(tag) for tag in (card.get("note_ref"), card.get("type")) if tag]
        deck.add_note(genanki.Note(
            model=model,
            fields=[str(card["front"]), str(card["back"]), time_label],
            guid=genanki.guid_for(lesson_id, str(card["id"])),
            tags=tags,
        ))

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    genanki.Package(deck).write_to_file(str(target))
    return target
