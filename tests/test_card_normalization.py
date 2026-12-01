"""build_cards 输出规范化：确定性工作不交给模型。"""
from __future__ import annotations

import copy
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import pipeline, validators  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def load_json(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8-sig"))


class StubClient:
    def __init__(self, output: dict):
        self.output = output

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        return copy.deepcopy(self.output)


def codes(report: validators.Report) -> set[str]:
    return {message.split("]")[0][1:] for message in report.errors}


def test_normalization_fixes_c8_and_c10_without_touching_content() -> None:
    notes = load_json("cards_a.notes.json")
    clean = load_json("cards_a.output.json")
    before_content = {card["id"]: (card["front"], card["back"]) for card in clean["cards"]}

    messy = copy.deepcopy(clean)
    messy["cards"] = list(reversed(messy["cards"]))
    messy["card_count"] = 99
    messy["coverage"].update({
        "sufficient": True,
        "covered_refs": [],
        "uncovered_refs": [],
        "shortfall_reason": None,
    })

    before = validators.validate_cards(notes, messy)
    assert {"C8", "C10"} <= codes(before), before.text()

    result = pipeline.build_cards(StubClient(messy), notes)
    assert result.ok, result.report.text()
    assert result.was_normalized is True
    assert not ({"C8", "C10"} & codes(result.report)), result.report.text()
    assert result.data is not None
    assert len(result.data["cards"]) == result.data["card_count"]
    after_content = {card["id"]: (card["front"], card["back"]) for card in result.data["cards"]}
    assert after_content == before_content


def test_cards_c_fixture_is_satisfiable() -> None:
    notes = load_json("cards_c.notes.json")
    output = load_json("cards_c.output.json")
    result = pipeline.build_cards(StubClient(output), notes)
    assert result.ok, result.report.text()
    assert result.data is not None
    assert result.data["card_count"] == 12
    assert not ({"C7"} & codes(result.report)), result.report.text()


class RouteClient:
    def __init__(self, routes: dict[str, dict]):
        self.routes = routes

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        note_id = next(nid for nid in self.routes if f'"{nid}"' in user_content)
        return copy.deepcopy(self.routes[note_id])


def test_difficulty_calibration_keeps_content_byte_identical() -> None:
    notes = load_json("cards_c.notes.json")
    all_cards = load_json("cards_c.output.json")["cards"]
    source = all_cards[:9] + [card for card in all_cards if card["note_ref"] == "td_01"]
    before_content = {card["note_ref"]: (card["front"], card["back"]) for card in source}

    routes: dict[str, dict] = {}
    for card in source:
        item = copy.deepcopy(card)
        item["difficulty"] = "easy"
        routes[card["note_ref"]] = {
            "schema_version": "1.0",
            "card_count": 1,
            "cards": [item],
            "coverage": {
                "sufficient": False,
                "covered_refs": [card["note_ref"]],
                "uncovered_refs": [],
                "shortfall_reason": "单条目模式",
            },
        }

    result = pipeline.build_cards(RouteClient(routes), notes)
    assert result.ok, result.report.text()
    assert result.difficulty_calibrated is True
    assert not ({"C9"} & codes(result.report)), result.report.text()
    assert result.data is not None

    difficulties = {card["difficulty"] for card in result.data["cards"]}
    assert {"easy", "medium", "hard"} <= difficulties
    assert sum(card["difficulty"] == "hard" for card in result.data["cards"]) >= 1
    assert sum(card["difficulty"] == "easy" for card in result.data["cards"]) >= 2
    after_content = {card["note_ref"]: (card["front"], card["back"]) for card in result.data["cards"]}
    assert after_content == before_content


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
