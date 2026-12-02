"""cards 分片生成：单条目、合并去重、失败隔离与数量补齐。"""
from __future__ import annotations

import copy
import json
import sys
import threading
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import pipeline  # noqa: E402
from app.client import ApiError  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def load_json(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8-sig"))


def pick_notes(note_ids: list[str]) -> dict:
    source = load_json("cards_c.notes.json")
    result: dict = {}
    for category, items in source.items():
        kept = [item for item in items if item["id"] in note_ids]
        if kept:
            result[category] = kept
    return result


def note_item(notes: dict, note_id: str) -> tuple[str, dict]:
    for category, items in notes.items():
        for item in items:
            if item["id"] == note_id:
                return category, item
    raise KeyError(note_id)


def evidence_of(item: dict) -> str:
    return str(item.get("statement") or item.get("text") or "")


def make_card(notes: dict, note_id: str, suffix: str, front: str, back: str,
              difficulty: str = "easy", card_type: str = "definition") -> dict:
    category, item = note_item(notes, note_id)
    return {
        "id": "c01",
        "type": card_type,
        "front": front,
        "back": back,
        "difficulty": difficulty,
        "note_ref": note_id,
        "evidence": evidence_of(item),
        "start_ts": item["start_ts"],
        "end_ts": item["end_ts"],
    }


def make_output(cards: list[dict], note_ids: list[str]) -> dict:
    return {
        "schema_version": "1.0",
        "card_count": len(cards),
        "cards": cards,
        "coverage": {
            "sufficient": False,
            "covered_refs": note_ids,
            "uncovered_refs": [],
            "shortfall_reason": "单条目模式",
        },
    }


class RoutingClient:
    def __init__(self, routes: dict[str, dict], fail_on: set[str] | None = None):
        self.routes = routes
        self.fail_on = fail_on or set()
        self.calls: list[str] = []
        self.lock = threading.Lock()

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        hit = next((nid for nid in self.routes if f'"{nid}"' in user_content), None)
        with self.lock:
            self.calls.append(hit or "?")
            if hit in self.fail_on:
                raise ApiError(503, "shard failed")
        return copy.deepcopy(self.routes[hit])


def test_single_entry_mode_accepts_two_distinct_cards() -> None:
    notes = pick_notes(["df_01"])
    cards = [
        make_card(notes, "df_01", "a", "顶点式的写法是什么？", "y=a(x-h)^2+k 是标准式。", "easy", "definition"),
        make_card(notes, "df_01", "b", "顶点式由哪些量组成？", "由 a、h、k 三个量组成。", "medium", "formula"),
    ]
    client = RoutingClient({"df_01": make_output(cards, ["df_01"])})
    result = pipeline.build_cards(client, notes)
    assert result.ok, result.report.text()
    assert result.data is not None
    assert len(result.data["cards"]) == 2
    assert result.data["coverage"]["sufficient"] is False
    assert result.data["coverage"]["shortfall_reason"] == "单条目模式"


def test_merge_dedrops_cross_entry_same_back() -> None:
    notes = pick_notes(["kp_01", "kp_02"])
    routes = {
        "kp_01": make_output([
            make_card(notes, "kp_01", "a", "第一张卡考什么？", "相同内容重复测试使用。", "easy", "formula")
        ], ["kp_01"]),
        "kp_02": make_output([
            make_card(notes, "kp_02", "b", "第二张卡考什么？", "相同内容重复测试使用。", "medium", "formula")
        ], ["kp_02"]),
    }
    result = pipeline.build_cards(RoutingClient(routes), notes)
    assert result.ok, result.report.text()
    assert result.dropped_cards == 1
    assert result.data is not None
    assert len(result.data["cards"]) == 1


def test_shard_failure_is_isolated() -> None:
    notes = pick_notes(["df_01", "kp_01", "kp_02", "em_01"])
    source = load_json("cards_c.output.json")["cards"]
    routes = {}
    for card in source:
        if card["note_ref"] in {"df_01", "kp_01", "kp_02", "em_01"}:
            routes[card["note_ref"]] = make_output([card], [card["note_ref"]])
    client = RoutingClient(routes, fail_on={"kp_01"})
    result = pipeline.build_cards(client, notes)
    assert result.ok, result.report.text()
    assert any("kp_01" in warning for warning in result.report.warnings)
    assert result.data is not None
    assert all(card["note_ref"] != "kp_01" for card in result.data["cards"])


def test_top_up_reaches_ten_with_two_rounds() -> None:
    note_ids = ["df_01", "em_01", "kp_01", "kp_02", "kp_03"]
    notes = pick_notes(note_ids)
    source = load_json("cards_c.output.json")["cards"]
    routes: dict[str, dict] = {}
    for card in source:
        if card["note_ref"] in note_ids:
            routes[card["note_ref"]] = make_output([card], [card["note_ref"]])

    extra_texts = [
        ("甲项只讲形式关系与限制。", "补充侧面一怎么问？"),
        ("乙项只讲使用场景与边界。", "补充侧面二怎么问？"),
        ("丙项只讲易错边界与条件。", "补充侧面三怎么问？"),
        ("丁项只讲判断步骤与例外。", "补充侧面四怎么问？"),
        ("戊项只讲结论限制与范围。", "补充侧面五怎么问？"),
        ("己项只讲公式来源与用途。", "补充侧面六怎么问？"),
        ("庚项只课堂语境与约束。", "补充侧面七怎么问？"),
        ("辛项只讲复核路径与结果。", "补充侧面八怎么问？"),
    ]

    class TopUpClient(RoutingClient):
        def __init__(self, routes):
            super().__init__(routes)
            self.extra_i = 0

        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            with self.lock:
                call_index = len(self.calls)
            if call_index < len(note_ids):
                return super().chat_json(system_prompt, user_content, opts)
            nid = next((nid for nid in note_ids if f'"{nid}"' in user_content), note_ids[0])
            category, item = note_item(notes, nid)
            cards = []
            for _ in range(2):
                back, front = extra_texts[self.extra_i % len(extra_texts)]
                self.extra_i += 1
                cards.append({
                    "id": "c01", "type": "definition" if category == "definitions" else "formula",
                    "front": front, "back": back, "difficulty": "medium", "note_ref": nid,
                    "evidence": evidence_of(item), "start_ts": item["start_ts"], "end_ts": item["end_ts"],
                })
            return make_output(cards, [nid])

    result = pipeline.build_cards(TopUpClient(routes), notes)
    assert result.ok, result.report.text()
    assert result.data is not None
    assert len(result.data["cards"]) >= 10
    assert result.sub_calls > len(note_ids)


class ScriptedClient:
    def __init__(self, outputs: list[dict]):
        self.outputs = outputs
        self.calls = 0

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        output = self.outputs[min(self.calls, len(self.outputs) - 1)]
        self.calls += 1
        return copy.deepcopy(output)


def test_shard_validation_failure_is_retried() -> None:
    notes = pick_notes(["df_01"])
    bad = make_output([
        make_card(notes, "df_01", "bad", "顶点式的写法是什么", "y=a(x-h)^2+k 是标准式。", "easy", "definition")
    ], ["df_01"])
    good = make_output([
        make_card(notes, "df_01", "good", "顶点式的写法是什么？", "y=a(x-h)^2+k 是标准式。", "easy", "definition")
    ], ["df_01"])
    client = ScriptedClient([bad, good])

    result = pipeline.build_cards(client, notes)
    assert result.ok, result.report.text()
    assert result.sub_calls == 2
    assert result.data is not None
    assert result.data["cards"][0]["front"].endswith("？")


def test_partial_shard_salvages_individual_cards() -> None:
    notes = pick_notes(["df_01"])
    bad_card = make_card(notes, "df_01", "bad", "顶点式由哪些量组成", "由 a、h、k 三个量组成。", "medium", "formula")
    good_card = make_card(notes, "df_01", "good", "顶点式由哪些量组成？", "由 a、h、k 三个量组成。", "medium", "definition")
    output = make_output([bad_card, good_card], ["df_01"])

    result = pipeline.build_cards(ScriptedClient([output]), notes)
    assert result.ok, result.report.text()
    assert result.sub_failed == 0
    assert result.dropped_cards >= 1
    assert result.data is not None
    assert len(result.data["cards"]) == 1
    assert result.data["cards"][0]["front"].endswith("？")


def test_todos_template_fallback_keeps_assignment_card() -> None:
    notes = pick_notes(["td_01"])
    bad = make_output([
        make_card(notes, "td_01", "bad", "这次作业是什么", "课本第四十二页第三题和第五题，下周一交", "easy", "assignment")
    ], ["td_01"])
    result = pipeline.build_cards(ScriptedClient([bad]), notes)

    assert result.ok, result.report.text()
    assert result.sub_failed == 1
    assert result.data is not None
    template = next(card for card in result.data["cards"] if card["note_ref"] == "td_01")
    assert template["type"] == "assignment"
    assert template["front"] == "这次作业要完成哪几道题，什么时候交？"
    assert "课本第四十二页第三题和第五题" in template["back"]


def test_batched_cards_reduces_sub_calls() -> None:
    notes = load_json("cards_c.notes.json")
    source = load_json("cards_c.output.json")["cards"]
    all_ids = sorted({c["note_ref"] for c in source})
    by_ref: dict[str, list[dict]] = {}
    for card in source:
        by_ref.setdefault(card["note_ref"], []).append(card)

    class MultiEntryBatchClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            self.calls.append(user_content)
            matched_ids = [nid for nid in all_ids if f'"{nid}"' in user_content]
            cards = [copy.deepcopy(c) for nid in matched_ids for c in by_ref.get(nid, [])]
            return make_output(cards, matched_ids)

    client = MultiEntryBatchClient()
    result = pipeline.build_cards(client, notes, batch_size=3, budget_sec=30.0)
    assert result.ok, result.report.text()
    assert result.sub_calls == 4, f"期望 12 条按 3 条打包仅 4 次调用，实际 {result.sub_calls}"
    assert result.data is not None
    assert result.data["card_count"] == 12
    assert set(result.data["coverage"]["covered_refs"]) == set(all_ids)


def test_batched_partial_failure_isolates_missing_entry() -> None:
    notes = pick_notes(["df_01", "kp_01"])
    source = load_json("cards_c.output.json")["cards"]
    routes = {
        nid: make_output([c for c in source if c["note_ref"] == nid], [nid])
        for nid in ("df_01", "kp_01")
    }
    # RoutingClient 遇到整批时仅返回首个匹配项 df_01，缺失 kp_01 自动回退单条补齐
    client = RoutingClient(routes)
    result = pipeline.build_cards(client, notes, batch_size=2, budget_sec=30.0)
    assert result.ok, result.report.text()
    assert result.data is not None
    assert set(result.data["coverage"]["covered_refs"]) == {"df_01", "kp_01"}
    assert result.sub_calls == 2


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
