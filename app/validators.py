"""契约校验器：把三份提示词里的 R / G / C 规则落成可执行断言。

设计原则：
- 只做"机器能判定"的部分 → errors（可卡住重试）；
- 语义级要求（是否编造、难度是否合理、覆盖是否充分）→ warnings（人工/灰度比对）。

用法：
    from app.validators import validate_notes, validate_rag, validate_cards
    report = validate_notes(raw_input_text, model_output_dict)
    if not report.ok: ...重试...
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from jsonschema import Draft7Validator

CJK = re.compile(r"[\u4e00-\u9fff]")
SEG_RE = re.compile(
    r"^\s*\[(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\]\s*(?:[^\s:：]{1,12}[:：]\s*)?(.*)$", re.M
)
WINDOW_RE = re.compile(r"WINDOW\s*[:：]\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)")
SLICE_RE = re.compile(
    r"^\s*\[(S\d+)\]\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*(?:[^\s:：]{1,12}[:：]\s*)?(.*)$", re.M
)

NOT_COVERED_HEAD = "这节课没讲到。"
PARTIAL_TAIL = "其余部分这节课没讲到。"

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "contracts"
PURPOSE_CODES = {
    "notes": "R0",
    "rag": "G0",
    "cards": "C0",
}
KEYWORD_CODES = {
    "required":   {"notes": "R7", "rag": "G0", "cards": "C0"},
    "type":       {"notes": "R7", "rag": "G0", "cards": "C0"},
    "pattern":    {"notes": "R5", "rag": "G1", "cards": "C0"},
    "enum":       {"notes": "R0", "rag": "G0", "cards": "C0"},
    "const":      {"notes": "R0", "rag": "G0", "cards": "C0"},
    "additionalProperties": {"notes": "R0", "rag": "G0", "cards": "C0"},
    "minLength":  {"notes": "R0", "rag": "G0", "cards": "C0"},
    "maxLength":  {"notes": "R0", "rag": "G0", "cards": "C0"},
    "minimum":    {"notes": "R0", "rag": "G0", "cards": "C0"},
    "maximum":    {"notes": "R0", "rag": "G0", "cards": "C0"},
    "minItems":   {"notes": "R6", "rag": "G0", "cards": "C0"},
    "maxItems":   {"notes": "R6", "rag": "G8", "cards": "C1"},
}
PROPERTY_CODES = {
    ("rag", ("conflict",)): "G11",
    ("rag", ("citations",)): "G8",
}


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error_summaries: list[str] = field(default_factory=list)
    warning_summaries: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def error(self, code: str, message: str, summary: str | None = None) -> None:
        self.errors.append(f"[{code}] {message}")
        safe = summary if summary is not None else "rule_violation"
        self.error_summaries.append(f"[{code}] {safe}")

    def warn(self, code: str, message: str, summary: str | None = None) -> None:
        self.warnings.append(f"[{code}] {message}")
        safe = summary if summary is not None else "rule_warning"
        self.warning_summaries.append(f"[{code}] {safe}")

    def log_summary(self) -> tuple[str, ...]:
        """脱敏后的错误摘要，仅含规则码、路径、下标与长度，供日志/对外出口使用。"""
        return tuple(self.error_summaries)

    def warning_summary(self) -> tuple[str, ...]:
        """脱敏后的告警摘要，供日志/对外出口使用。"""
        return tuple(self.warning_summaries)

    def summary_text(self) -> str:
        lines = [f"errors={len(self.error_summaries)} warnings={len(self.warning_summaries)}"]
        lines += [f"  E {e}" for e in self.error_summaries]
        lines += [f"  W {w}" for w in self.warning_summaries]
        return "\n".join(lines)

    def text(self) -> str:
        lines = [f"errors={len(self.errors)} warnings={len(self.warnings)}"]
        lines += [f"  E {e}" for e in self.errors]
        lines += [f"  W {w}" for w in self.warnings]
        return "\n".join(lines)


# ---------------------------------------------------------------- helpers
def norm(text: str | None) -> str:
    """去掉所有空白，保留标点与字符，用于子串比对。"""
    return re.sub(r"\s+", "", text or "")


def is_pure_json(raw: str) -> bool:
    stripped = (raw or "").strip()
    return stripped.startswith("{") and stripped.endswith("}") and "```" not in stripped


def cjk_only(text: str) -> str:
    return "".join(CJK.findall(text or ""))


def grams(text: str, n: int = 4) -> set[str]:
    body = cjk_only(text)
    return {body[i:i + n] for i in range(len(body) - n + 1)}


def hhmmss(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def parse_window(raw: str) -> tuple[float, float] | None:
    m = WINDOW_RE.search(raw or "")
    return (float(m.group(1)), float(m.group(2))) if m else None


def parse_segments(raw: str) -> list[tuple[float, float, str]]:
    return [(float(a), float(b), t) for a, b, t in SEG_RE.findall(raw or "")]


def parse_slices(raw: str) -> dict[str, dict]:
    return {
        sid: {"start": float(a), "end": float(b), "text": t}
        for sid, a, b, t in SLICE_RE.findall(raw or "")
    }


def _near(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(float(a) - float(b)) <= tol


@lru_cache(maxsize=None)
def _schema(purpose: str) -> dict:
    path = SCHEMA_DIR / f"{purpose}.schema.json"
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _schema_error_code(purpose: str, error: Any, path: tuple[str, ...]) -> str:
    override = PROPERTY_CODES.get((purpose, path))
    if override:
        return override
    return KEYWORD_CODES.get(error.validator, {}).get(purpose, PURPOSE_CODES[purpose])


def _check_schema(purpose: str, obj: Any, rep: Report) -> None:
    validator = Draft7Validator(_schema(purpose))
    for error in validator.iter_errors(obj):
        path = tuple(str(part) for part in error.absolute_path)
        where = ".".join(path) or "<root>"
        summary = f"{error.json_path} validator={error.validator}"
        rep.error(_schema_error_code(purpose, error, path), f"{where}: {error.message}", summary)


# ---------------------------------------------------------------- 用途一
NOTE_CATEGORIES = {
    "key_points": "kp",
    "definitions": "df",
    "emphasis": "em",
    "todos": "td",
    "prequestion": "pq",
}


def validate_notes(raw_input: str, obj: Any) -> Report:
    rep = Report()
    _check_schema("notes", obj, rep)
    if not isinstance(obj, dict):
        return rep

    w_start, w_end = obj.get("window_start_ts"), obj.get("window_end_ts")
    if not isinstance(w_start, (int, float)) or not isinstance(w_end, (int, float)):
        return rep
    w_start, w_end = float(w_start), float(w_end)

    parsed = parse_window(raw_input)
    if parsed is None:
        rep.warn("R1", "输入缺少 WINDOW 行，窗口边界无法核验", "window_header_missing")
    elif not _near(w_start, parsed[0]) or not _near(w_end, parsed[1]):
        rep.error(
            "R1",
            f"窗口边界与 WINDOW 行不一致: 输出 {w_start}-{w_end} vs 输入 {parsed[0]}-{parsed[1]}",
            f"window_bounds_mismatch out={w_start}-{w_end} in={parsed[0]}-{parsed[1]}",
        )

    segments = parse_segments(raw_input)
    pairs = {(round(a, 1), round(b, 1)) for a, b, _ in segments}
    haystack = norm(raw_input)

    total = 0
    seen_ids: set[str] = set()
    seen_evidence_by_category: dict[str, dict[str, str]] = {}
    cross_evidence: dict[str, list[tuple[str, str, str]]] = {}

    for category, prefix in NOTE_CATEGORIES.items():
        items = obj.get(category)
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items, start=1):
            total += 1
            where = f"{category}[{index}]"
            if not isinstance(item, dict):
                continue

            item_id = str(item.get("id", ""))
            expected_id = f"{prefix}_{index:02d}"
            if item_id != expected_id:
                rep.error("R5", f"{where}.id 应为 {expected_id}，实际 {item_id!r}",
                          f"{where}.id expected={expected_id}")
            if item_id in seen_ids:
                rep.error("R5", f"{where}.id 重复: {item_id}", f"{where}.id duplicate")
            seen_ids.add(item_id)

            text = str(item.get("text") or item.get("statement") or "")
            evidence = norm(str(item.get("evidence", "")))
            if evidence and evidence not in haystack:
                rep.error("R4", f"{where}.evidence 不是输入原文的连续子串: {evidence[:20]!r}",
                          f"{where}.evidence not_substring len={len(evidence)}")
            if evidence:
                bucket = seen_evidence_by_category.setdefault(category, {})
                if evidence in bucket:
                    rep.error("R5", f"{where}.evidence 与 {bucket[evidence]} 重复（同类）",
                              f"{where}.evidence duplicate_in_category ref={bucket[evidence]}")
                else:
                    bucket[evidence] = where

                current_grams = grams(text)
                for prev_category, prev_where, prev_text in cross_evidence.get(evidence, []):
                    if prev_category == category:
                        continue
                    prev_grams = grams(prev_text)
                    if not current_grams or not prev_grams:
                        continue
                    ratio = len(current_grams & prev_grams) / min(len(current_grams), len(prev_grams))
                    if ratio > 0.6:
                        rep.error(
                            "R5",
                            f"{where}.text 与 {prev_where}.text 跨类别改写重合率 {ratio:.0%}",
                            f"{where}.text cross_category_overlap ref={prev_where} ratio={ratio:.0%}",
                        )
                cross_evidence.setdefault(evidence, []).append((category, where, text))

            start, end = item.get("start_ts"), item.get("end_ts")
            if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
                continue
            if not _near(w_start, start) and (round(start, 1), round(end, 1)) not in pairs:
                rep.error("R2", f"{where} 时间戳 {start}-{end} 不来自任何输入片段",
                          f"{where} ts_not_from_segments")
            if not (w_start - 1e-6 <= start < end <= w_end + 1e-6):
                rep.error("R3", f"{where} 不满足 window_start ≤ start < end ≤ window_end",
                          f"{where} ts_out_of_window")

            digits_text = set(re.findall(r"\d+", text))
            digits_ev = set(re.findall(r"\d+", str(item.get("evidence", ""))))
            if digits_text - digits_ev:
                extra_digits = sorted(digits_text - digits_ev)
                rep.warn("R8", f"{where} text 中的数字未出现在 evidence 里: {extra_digits}",
                         f"{where} extra_digits count={len(extra_digits)}")

    if total > 12:
        rep.error("R6", f"条目总数 {total} 超过上限 12", f"total_items_exceeded count={total}")

    if obj.get("coverage") == "empty" and total > 0:
        rep.error("R9", "coverage=empty 但存在条目", f"coverage_empty_nonempty count={total}")
    if total == 0 and obj.get("coverage") in {"full", "partial"}:
        rep.error("R9", f"无任何条目却标注 coverage={obj.get('coverage')!r}",
                  "coverage_nonempty_zero_items")
    if segments and total and obj.get("coverage") == "full":
        rep.warn("R9", "coverage=full 需确认没有丢弃任何片段（机器无法核验）",
                 "coverage_full_unverifiable")
    return rep


# ---------------------------------------------------------------- 用途二
WEAK_WORDS = ("可能", "大概", "一般来说", "可以理解为", "应该是")


def validate_rag(slices_text: str, obj: Any, raw_output: str | None = None) -> Report:
    rep = Report()
    _check_schema("rag", obj, rep)
    if raw_output is not None and not is_pure_json(raw_output):
        rep.error("G12", "输出不是纯 JSON（含围栏或前后文字）", "not_pure_json")
    if not isinstance(obj, dict):
        return rep

    status = obj.get("status")
    answer = str(obj.get("answer") or "")
    slices = parse_slices(slices_text)
    if not slices:
        rep.warn("G1", "未能从 SLICES 段解析出切片，报价无法核验", "slices_missing")

    citations = obj.get("citations")
    if not isinstance(citations, list):
        citations = []

    directs: list[int] = []
    for index, cite in enumerate(citations):
        where = f"citations[{index}]"
        if not isinstance(cite, dict):
            continue
        sid = str(cite.get("slice_id", ""))
        if sid not in slices:
            rep.error("G1", f"{where}.slice_id {sid!r} 在 SLICES 中不存在",
                      f"{where}.slice_id not_found")
            continue
        src = slices[sid]
        if not (_near(cite.get("start_ts", -1), src["start"]) and _near(cite.get("end_ts", -1), src["end"])):
            rep.error("G2", f"{where} 时间戳与切片 {sid} 不一致",
                      f"{where} ts_mismatch slice={sid}")
        expected_label = f"{hhmmss(src['start'])}~{hhmmss(src['end'])}"
        if str(cite.get("time_label", "")) != expected_label:
            rep.error("G3", f"{where}.time_label 应为 {expected_label}，实际 {cite.get('time_label')!r}",
                      f"{where}.time_label mismatch expected={expected_label}")
        quote = norm(str(cite.get("quote", "")))
        if quote and quote not in norm(src["text"]):
            rep.error("G1", f"{where}.quote 不是切片 {sid} 的连续子串: {quote[:20]!r}",
                      f"{where}.quote not_substring slice={sid} len={len(quote)}")
        if cite.get("relation") == "direct":
            directs.append(index)
        elif cite.get("relation") != "supporting":
            rep.error("G8", f"{where}.relation 取值非法: {cite.get('relation')!r}",
                      f"{where}.relation invalid")

    # G5 / G6 / G7 三态自洽
    if status == "answered":
        if not directs:
            rep.error("G5", "answered 至少需要 1 条 relation=direct 的引用",
                      "answered_missing_direct")
        if PARTIAL_TAIL in answer:
            rep.error("G5", "answered 不应出现「其余部分这节课没讲到。」",
                      "answered_contains_partial_tail")
        if obj.get("missing") is not None:
            rep.warn("G6", "answered 时 missing 建议为 null", "answered_non_null_missing")
    elif status == "partial":
        if not citations:
            rep.error("G6", "partial 至少需要 1 条引用", "partial_missing_citations")
        if not answer.rstrip().endswith(PARTIAL_TAIL):
            rep.error("G6", f"partial 的 answer 必须以「{PARTIAL_TAIL}」收尾",
                      "partial_missing_tail")
        if obj.get("missing") in (None, ""):
            rep.error("G6", "partial 必须给出 missing", "partial_missing_field")
    elif status == "not_covered":
        if citations:
            rep.error("G7", "not_covered 的 citations 必须为 []",
                      f"not_covered_non_empty_citations count={len(citations)}")
        if not answer.strip().startswith(NOT_COVERED_HEAD):
            rep.error("G7", f"not_covered 的 answer 必须以「{NOT_COVERED_HEAD}」开头",
                      "not_covered_missing_head")
        if obj.get("missing") in (None, ""):
            rep.error("G7", "not_covered 必须给出 missing", "not_covered_missing_field")

    if directs:
        if len(directs) != 1:
            rep.error("G8", f"必须有且仅有 1 条 direct，实际 {len(directs)}",
                      f"direct_count_invalid count={len(directs)}")
        if directs[0] != 0:
            rep.error("G8", "direct 引用必须排在 citations 首位", "direct_not_first")

    # G9：不得整段复制切片原文
    answer_norm = norm(answer)
    for sid, src in slices.items():
        body = norm(src["text"])
        for i in range(0, max(len(body) - 25 + 1, 0)):
            if body[i:i + 25] in answer_norm:
                rep.error("G9", f"answer 中出现 ≥25 字的切片 {sid} 原文片段",
                          f"answer_copies_slice slice={sid} min_len=25")
                break

    for word in WEAK_WORDS:
        if word in answer:
            rep.warn("G4", f"answer 出现无依据风险词「{word}」，需人工确认是否有 citation 支撑",
                     "answer_contains_weak_word")
    return rep


# ---------------------------------------------------------------- 用途三
DIFFICULTIES = {"easy", "medium", "hard"}
TYPE_PRIORITY = ["definition", "formula", "procedure", "discrimination", "emphasis", "assignment"]
SELF_REF = ("如图", "上表", "同上", "见上文", "PPT", "刚才那个", "老师演示")
YES_NO = ("是不是", "对不对", "有没有", "能否", "可否", "是否")
WH_WORDS = ("什么", "哪", "怎么", "怎样", "如何", "多少", "几", "为什么", "写出", "说明", "列举", "哪些")


def index_note_refs(notes: dict) -> dict[str, dict]:
    refs: dict[str, dict] = {}
    for category in ("key_points", "definitions", "emphasis", "todos"):
        for item in notes.get(category) or []:
            if not isinstance(item, dict) or "id" not in item:
                continue
            refs[str(item["id"])] = {
                "text": str(item.get("text") or item.get("statement") or ""),
                "start": item.get("start_ts"),
                "end": item.get("end_ts"),
                "category": category,
            }
    return refs


def validate_cards(notes: dict, obj: Any, raw_output: str | None = None) -> Report:
    rep = Report()
    _check_schema("cards", obj, rep)
    if raw_output is not None and not is_pure_json(raw_output):
        rep.error("C12", "输出不是纯 JSON（含围栏或前后文字）", "not_pure_json")
    if not isinstance(obj, dict):
        return rep

    refs = index_note_refs(notes)
    cards = obj.get("cards")
    if not isinstance(cards, list):
        cards = []
    if obj.get("card_count") != len(cards):
        rep.error("C1", f"card_count={obj.get('card_count')} 与 cards 长度 {len(cards)} 不一致",
                  f"card_count_mismatch actual={len(cards)}")

    seen_ids: set[str] = set()
    per_ref: dict[str, int] = {}
    used_refs: set[str] = set()
    types_present: set[str] = set()
    difficulties: list[str] = []
    keyed: list[tuple[float, int, int]] = []

    for index, card in enumerate(cards, start=1):
        where = f"cards[{index}]"
        if not isinstance(card, dict):
            continue

        expected_id = f"c{index:02d}"
        if card.get("id") != expected_id:
            rep.error("C1", f"{where}.id 应为 {expected_id}，实际 {card.get('id')!r}",
                      f"{where}.id expected={expected_id}")
        if card.get("id") in seen_ids:
            rep.error("C1", f"{where}.id 重复: {card.get('id')}", f"{where}.id duplicate")
        seen_ids.add(card.get("id"))

        note_ref = str(card.get("note_ref", ""))
        if note_ref not in refs:
            rep.error("C2", f"{where}.note_ref {note_ref!r} 不在输入笔记中",
                      f"{where}.note_ref not_found")
            continue
        ref = refs[note_ref]
        used_refs.add(note_ref)
        per_ref[note_ref] = per_ref.get(note_ref, 0) + 1

        evidence = norm(str(card.get("evidence", "")))
        if evidence and evidence not in norm(ref["text"]):
            rep.error("C2", f"{where}.evidence 不是 {note_ref} 原文子串: {evidence[:20]!r}",
                      f"{where}.evidence not_substring ref={note_ref} len={len(evidence)}")
        if ref["start"] is not None and not (
            _near(card.get("start_ts", -1), ref["start"]) and _near(card.get("end_ts", -1), ref["end"])
        ):
            rep.error("C3", f"{where} 时间戳与 {note_ref} 不一致",
                      f"{where} ts_mismatch ref={note_ref}")

        front, back = str(card.get("front", "")), str(card.get("back", ""))
        if not front.rstrip().endswith(("？", "?")):
            rep.error("C6", f"{where}.front 必须以问号结尾", f"{where}.front missing_question_mark")

        leaked = grams(back) & set(cjk_only(front)[i:i + 4] for i in range(max(len(cjk_only(front)) - 3, 0)))
        if leaked:
            rep.error("C5", f"{where} front 泄题，与 back 共享汉字短语: {sorted(leaked)[:3]}",
                      f"{where} front_leaks_back shared_grams={len(leaked)}")
        front_chars, back_chars = set(cjk_only(front)), set(cjk_only(back))
        if front_chars:
            ratio = len(front_chars & back_chars) / len(front_chars)
            if ratio > 0.6:
                rep.warn("C5", f"{where} front/back 汉字重合率 {ratio:.0%} 偏高",
                         f"{where} front_back_overlap ratio={ratio:.0%}")

        if "{{c" in front or "::}}" in front or "____" in front:
            rep.error("C6", f"{where}.front 含挖空/填空语法", f"{where}.front cloze_syntax")
        if re.search(r"[AB][\.、]", front):
            rep.error("C6", f"{where}.front 含选择题选项", f"{where}.front choice_options")
        if any(word in front for word in YES_NO):
            rep.error("C6", f"{where}.front 是是非问句", f"{where}.front yes_no_question")
        if front.rstrip().endswith("吗？") and not any(w in front for w in WH_WORDS):
            rep.error("C6", f"{where}.front 是无疑问词的「吗？」句", f"{where}.front ma_question")
        if front.count("？") > 1:
            rep.error("C6", f"{where}.front 一卡多问", f"{where}.front multiple_questions")

        for phrase in SELF_REF:
            if phrase in front or phrase in back:
                rep.error("C11", f"{where} 含自指表达「{phrase}」", f"{where} self_reference")

        card_type = card.get("type")
        if card_type in TYPE_PRIORITY:
            types_present.add(card_type)
        difficulty = card.get("difficulty")
        if difficulty in DIFFICULTIES:
            difficulties.append(difficulty)

        try:
            keyed.append((float(card.get("start_ts")), TYPE_PRIORITY.index(card_type), index))
        except (TypeError, ValueError):
            pass

    for note_ref, count in per_ref.items():
        if count > 3:
            rep.error("C7", f"{note_ref} 生成了 {count} 张卡，超过上限 3",
                      f"note_ref_limit_exceeded ref={note_ref} count={count}")

    # C7：跨卡 back 重复度
    backs = [(c.get("id"), str(c.get("back", ""))) for c in cards if isinstance(c, dict)]
    for i in range(len(backs)):
        for j in range(i + 1, len(backs)):
            shared = grams(backs[i][1]) & grams(backs[j][1])
            if len(shared) > 2:
                rep.error("C7", f"{backs[i][0]} 与 {backs[j][0]} 的 back 重复（共享 {len(shared)} 个汉字短语）",
                          f"duplicate_back pair={i + 1},{j + 1} shared_grams={len(shared)}")

    # C10 排序
    if keyed != sorted(keyed):
        rep.error("C10", "cards 未按 start_ts 升序（同时间按 type 优先级）排列", "cards_not_sorted")

    # C8 覆盖度
    coverage = obj.get("coverage")
    if not isinstance(coverage, dict):
        return rep
    covered = set(coverage.get("covered_refs") or [])
    uncovered = set(coverage.get("uncovered_refs") or [])
    if covered != used_refs:
        rep.error("C8", f"covered_refs 与实际引用不一致: 声明 {sorted(covered)} vs 实际 {sorted(used_refs)}",
                  f"covered_refs_mismatch declared={len(covered)} actual={len(used_refs)}")
    expected_uncovered = set(refs) - used_refs
    if uncovered != expected_uncovered:
        rep.error("C8", f"uncovered_refs 应为 {sorted(expected_uncovered)}，实际 {sorted(uncovered)}",
                  f"uncovered_refs_mismatch expected={len(expected_uncovered)} actual={len(uncovered)}")
    sufficient = bool(coverage.get("sufficient"))
    if sufficient != (len(cards) >= 10):
        rep.error("C8", f"sufficient 应为 {len(cards) >= 10}（卡片数 {len(cards)}）",
                  f"sufficient_mismatch count={len(cards)}")
    if not sufficient and coverage.get("shortfall_reason") in (None, ""):
        rep.error("C8", "sufficient=false 必须给 shortfall_reason", "shortfall_reason_missing")

    # C9 分布（仅在 ≥10 张时强制）
    if len(cards) >= 10:
        if set(difficulties) != DIFFICULTIES:
            rep.error("C9", f"≥10 张卡时三档难度必须齐全，实际 {sorted(set(difficulties))}",
                      f"difficulty_tiers_incomplete tiers={len(set(difficulties))}")
        if difficulties.count("hard") < 1:
            rep.error("C9", "≥10 张卡时 hard 至少 1 张", "difficulty_hard_missing")
        if difficulties.count("easy") < 2:
            rep.error("C9", "≥10 张卡时 easy 至少 2 张",
                      f"difficulty_easy_shortfall count={difficulties.count('easy')}")

    # 类别覆盖
    if any(r["category"] == "definitions" for r in refs.values()) and "definition" not in types_present:
        rep.error("C9", "笔记含 definitions，但没有 definition 类型卡", "missing_definition_card")
    if any(r["category"] == "todos" for r in refs.values()) and "assignment" not in types_present:
        rep.error("C9", "笔记含 todos，但没有 assignment 类型卡", "missing_assignment_card")
    return rep
