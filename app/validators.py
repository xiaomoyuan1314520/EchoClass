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
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import jieba
from jsonschema import Draft7Validator
from pypinyin import Style, pinyin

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

_SCHEMA_ROOT = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent.parent)
SCHEMA_DIR = _SCHEMA_ROOT / "contracts"
PURPOSE_CODES = {
    "notes": "R0",
    "rag": "G0",
    "cards": "C0",
    "correction": "P1",
}
KEYWORD_CODES = {
    "required":   {"notes": "R7", "rag": "G0", "cards": "C0", "correction": "P1"},
    "type":       {"notes": "R7", "rag": "G0", "cards": "C0", "correction": "P1"},
    "pattern":    {"notes": "R5", "rag": "G1", "cards": "C0", "correction": "P1"},
    "enum":       {"notes": "R0", "rag": "G0", "cards": "C0", "correction": "P1"},
    "const":      {"notes": "R0", "rag": "G0", "cards": "C0", "correction": "P1"},
    "additionalProperties": {"notes": "R0", "rag": "G0", "cards": "C0", "correction": "P1"},
    "minLength":  {"notes": "R0", "rag": "G0", "cards": "C0", "correction": "P1"},
    "maxLength":  {"notes": "R0", "rag": "G0", "cards": "C0", "correction": "P1"},
    "minimum":    {"notes": "R0", "rag": "G0", "cards": "C0", "correction": "P1"},
    "maximum":    {"notes": "R0", "rag": "G0", "cards": "C0", "correction": "P1"},
    "minItems":   {"notes": "R6", "rag": "G0", "cards": "C0", "correction": "P1"},
    "maxItems":   {"notes": "R6", "rag": "G8", "cards": "C1", "correction": "P1"},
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


def _format_schema_message(where: str, error: Any) -> str:
    v = error.validator
    inst = error.instance
    val = error.validator_value
    is_verbatim = where.endswith(".evidence") or where.endswith(".quote")
    if v == "minLength" and isinstance(inst, str):
        if is_verbatim:
            return (
                f"{where}: 长度不足（当前 {len(inst)} 字，最少需要 {val} 字；必须是单个输入片段/切片内 "
                f"≥{val} 字的逐字连续原文，禁止改写或跨段拼接；若该片段不足 {val} 字请改选其他片段或删除此条）"
            )
        return f"{where}: 长度不足（当前 {len(inst)} 字，最少需要 {val} 字，请至少扩写到 {val + 4} 字以上的完整陈述句）"
    if v == "maxLength" and isinstance(inst, str):
        if is_verbatim:
            return (
                f"{where}: 长度超限（当前 {len(inst)} 字，最多允许 {val} 字；请截取单个输入片段内"
                f"不超过 {val} 字的逐字连续原文）"
            )
        return f"{where}: 长度超限（当前 {len(inst)} 字，最多允许 {val} 字，请精简）"
    if v == "minItems" and isinstance(inst, list):
        return f"{where}: 条目不足（当前 {len(inst)} 项，最少需要 {val} 项）"
    if v == "maxItems" and isinstance(inst, list):
        return f"{where}: 条目过多（当前 {len(inst)} 项，最多允许 {val} 项）"
    if v == "enum":
        return f"{where}: 取值非法，必须为 {val} 之一"
    return f"{where}: {error.message}"


def _check_schema(purpose: str, obj: Any, rep: Report) -> None:
    validator = Draft7Validator(_schema(purpose))
    for error in validator.iter_errors(obj):
        path = tuple(str(part) for part in error.absolute_path)
        where = ".".join(path) or "<root>"
        summary = f"{error.json_path} validator={error.validator}"
        rep.error(_schema_error_code(purpose, error, path), _format_schema_message(where, error), summary)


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
    joined_transcript = norm("".join(seg_text for _, _, seg_text in segments))
    joined_no_boundary_punc = norm(
        "".join(seg_text.rstrip("。！？.!?") for _, _, seg_text in segments)
    )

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
            if (
                evidence
                and evidence not in haystack
                and evidence not in joined_transcript
                and evidence not in joined_no_boundary_punc
            ):
                rep.error(
                    "R4",
                    f"{where}.evidence 不是输入原文的连续子串: {evidence[:40]!r}"
                    "（请严格从单个片段逐字复制 8~40 字连续原文，禁止跨段拼接或改写字母标点）",
                    f"{where}.evidence not_substring len={len(evidence)}",
                )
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
# (回答中出现的示例短语, 必须在 slices 中存在的对应关键词)
_RAG_PROMPT_EXAMPLE_GUARDS = (
    ("课本第四十二页", "四十二页"),
    ("二次函数顶点式", "顶点式"),
    ("a的符号与开口方向", "开口方向"),
)
_RAG_STOPWORDS = frozenset({
    "什么", "怎么", "怎样", "如何", "为什么", "为啥", "哪个", "哪些", "多少", "哪里",
    "这节课", "本节课", "课堂", "老师", "教师", "同学", "请问", "告诉", "解释", "意思",
    "内容", "讲了", "讲到", "提到", "说过", "有没有", "是否", "是不是", "一下", "刚才",
})


def validate_rag(slices_text: str, obj: Any, raw_output: str | None = None,
                 *, question: str | None = None) -> Report:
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
            rep.error(
                "G1",
                f"{where}.quote 不是切片 {sid} 的连续子串: {quote[:40]!r}"
                "（请从该切片原文逐字复制 8~60 字连续子串，禁止改写或跨切片拼接）",
                f"{where}.quote not_substring slice={sid} len={len(quote)}",
            )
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
            rep.error("G7", "not_covered 的 citations 必须为 []；如果 SLICES 中有可引用原文，请改用 status='answered' 或 'partial'",
                      f"not_covered_non_empty_citations count={len(citations)}")
        if not answer.strip().startswith(NOT_COVERED_HEAD):
            rep.error("G7", f"not_covered 的 answer 必须以「{NOT_COVERED_HEAD}」开头且 citations 为 []；如果 SLICES 中实际提到了相关内容，请改用 status='answered' 或 'partial' 并给出对应 citations",
                      "not_covered_missing_head")
        if obj.get("missing") in (None, ""):
            rep.error("G7", "not_covered 必须给出 missing", "not_covered_missing_field")

    # 防止 7B 照抄 prompts/02 示例 B 内容（切片未出现时绝不能出现示例专属短语）
    slices_norm = norm(slices_text)
    if slices_norm:
        followups_text = " ".join(str(x) for x in (obj.get("followups") or []))
        out_norm = norm(f"{answer} {followups_text}")
        for marker, required_anchor in _RAG_PROMPT_EXAMPLE_GUARDS:
            if marker in out_norm and required_anchor not in slices_norm:
                rep.error(
                    "G1",
                    f"回答照抄了系统提示词中的示例内容「{marker}」，但本课 SLICES 中并未出现该内容；"
                    "请完全忽略提示词示例，仅依据本次 SLICES 里的真实录音内容作答",
                    "prompt_example_leak",
                )
                break

        if status == "not_covered" and question:
            q_tokens = [
                tok for tok in jieba.lcut(question)
                if len(tok) >= 2 and CJK.search(tok) and tok not in _RAG_STOPWORDS
            ]
            hits = [tok for tok in q_tokens if tok in slices_norm]
            if hits:
                rep.error(
                    "G7",
                    f"SLICES 中明确出现了问题关键词「{hits[0]}」，不得直接判为 not_covered；"
                    "请仔细阅读 SLICES 原文并改用 status='answered' 或 'partial' 并给出逐字 quote 引用",
                    "not_covered_contradicts_slices",
                )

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


# ---------------------------------------------------------------- 用途四：ASR 纠错
CORR_SEG_RE = re.compile(
    r"^#(\d+)\s+\[(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\]\s(?:[^\s:：]{1,12}[:：]\s)?(.*)$"
)
CORR_DIGITS = frozenset("0123456789零〇一二两三四五六七八九十百千万亿")
CORR_SYMBOLS = "=<>+-*/^()[]{}\\_|＞＜＝≥≤≠±×÷√²"
_ASCII_ALPHA_RE = re.compile(r"[A-Za-z]")


def parse_correction_input(raw: str) -> dict[str, Any]:
    """解析纠错输入文本，返回 glossary / context / segments / all_text。"""
    glossary: list[str] = []
    context: dict[int, str] = {}
    segments: dict[int, str] = {}
    section: str | None = None
    for line in (raw or "").splitlines():
        stripped = line.strip()
        if section is None and (stripped.startswith("GLOSSARY:") or stripped.startswith("GLOSSARY：")):
            raw_terms = line.split(":", 1)[1] if ":" in line else line.split("：", 1)[1]
            glossary = [item.strip() for item in raw_terms.split("|") if item.strip()]
            continue
        if stripped in {"CONTEXT:", "CONTEXT："}:
            section = "context"
            continue
        if stripped in {"SEGMENTS:", "SEGMENTS："}:
            section = "segments"
            continue
        if section in {"context", "segments"}:
            match = CORR_SEG_RE.match(line)
            if match:
                seq = int(match.group(1))
                body = match.group(4)
                if section == "context":
                    context[seq] = body
                else:
                    segments[seq] = body
    all_text = "\n".join([*context.values(), *segments.values()])
    return {
        "glossary": glossary,
        "context": context,
        "segments": segments,
        "all_text": all_text,
    }


def _p6_tokens(text: str) -> list[tuple[bool, str]]:
    """去空白后分词：每个汉字单独为记号，连续非汉字合并为一个记号。"""
    tokens: list[tuple[bool, str]] = []
    buf: list[str] = []
    for ch in norm(text):
        if "\u4e00" <= ch <= "\u9fff":
            if buf:
                tokens.append((False, "".join(buf)))
                buf.clear()
            tokens.append((True, ch))
        else:
            buf.append(ch)
    if buf:
        tokens.append((False, "".join(buf)))
    return tokens


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        cur = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            cur.append(min(cur[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1]


def _hanzi_pinyin_close(ch1: str, ch2: str) -> bool:
    """多音字（heteronym=True）任意无声调读音编辑距离 <= 2 即通过。"""
    if ch1 == ch2:
        return True
    p1s = pinyin(ch1, style=Style.NORMAL, heteronym=True)[0]
    p2s = pinyin(ch2, style=Style.NORMAL, heteronym=True)[0]
    return min(_levenshtein(p1, p2) for p1 in p1s for p2 in p2s) <= 2


def _is_subsequence(needle: str, haystack: str) -> bool:
    it = iter(haystack)
    return all(ch in it for ch in needle)


def validate_correction(raw_input: str, obj: Any, raw_output: str | None = None) -> Report:
    """校验 prompts/04 输出：P1~P9 为 error，W1/W2 为 warning，摘要通道严格脱敏。"""
    rep = Report()
    _check_schema("correction", obj, rep)
    if raw_output is not None and not is_pure_json(raw_output):
        rep.error("P1", "输出不是纯 JSON（含围栏或前后文字）", "not_pure_json")
    if not isinstance(obj, dict):
        return rep

    parsed = parse_correction_input(raw_input)
    glossary: list[str] = parsed["glossary"]
    context: dict[int, str] = parsed["context"]
    segments: dict[int, str] = parsed["segments"]
    all_text: str = parsed["all_text"]
    alpha_glossary = [term for term in glossary if _ASCII_ALPHA_RE.search(term)]

    edits = obj.get("edits")
    if not isinstance(edits, list):
        return rep

    per_seq_spans: dict[int, list[tuple[int, int, int]]] = {}
    per_seq_count: dict[int, int] = {}

    for index, edit in enumerate(edits):
        if not isinstance(edit, dict):
            continue
        seq = edit.get("seq")
        src = edit.get("from")
        dst = edit.get("to")
        if not (isinstance(seq, int) and not isinstance(seq, bool)
                and isinstance(src, str) and isinstance(dst, str)):
            continue

        pair = f"({src!r}->{dst!r})"
        delete_hint = '请直接删除这条违规补丁，只保留通过校验的条目；若无合规补丁请输出 "edits": []'

        # P9 首尾空白与换行/制表符检查
        if (not src or not dst or src != src.strip() or dst != dst.strip()
                or any(ch in text for text in (src, dst) for ch in ("\n", "\r", "\t"))):
            rep.error("P9", f"edits[{index}] {pair} 的 from 或 to 首尾含空白或含换行/制表符，{delete_hint}",
                      f"edits[{index}] invalid_whitespace")

        # P2 seq 必须在 SEGMENTS 段
        if seq not in segments:
            if seq in context:
                rep.error("P2", f"edits[{index}].seq={seq} {pair} 来自 CONTEXT 段，禁止输出补丁，{delete_hint}",
                          f"edits[{index}] seq_in_context seq={seq}")
            else:
                rep.error("P2", f"edits[{index}].seq={seq} {pair} 在 SEGMENTS 段中不存在，{delete_hint}",
                          f"edits[{index}] seq_not_found seq={seq}")
        else:
            per_seq_count[seq] = per_seq_count.get(seq, 0) + 1
            body = segments[seq]
            hits = body.count(src) if src else 0
            if hits == 0:
                rep.error("P3", f"edits[{index}] seq={seq} {pair} 中未找到 from（须逐字复制含标点空格），{delete_hint}",
                          f"edits[{index}] from_not_found seq={seq} len={len(src)}")
            elif hits > 1:
                rep.error("P3", f"edits[{index}] seq={seq} {pair} 中 from 命中 {hits} 次，须扩展至唯一或删除该条",
                          f"edits[{index}] from_ambiguous seq={seq} hits={hits} len={len(src)}")
            else:
                start = body.find(src)
                per_seq_spans.setdefault(seq, []).append((start, start + len(src), index))

        # P4 from != to 且互不为子串
        if src == dst or (src and dst and (src in dst or dst in src)):
            rep.error("P4", f"edits[{index}] {pair} from 与 to 相等或互为子串，{delete_hint}",
                      f"edits[{index}] identity_or_substring from_len={len(src)} to_len={len(dst)}")

        # P6 音近与 W1 带字母术语豁免
        if any(term in dst for term in alpha_glossary):
            rep.warn("W1", f"edits[{index}] seq={seq} 命中带字母术语表豁免 P6",
                     f"edits[{index}] alpha_glossary_p6_exempt seq={seq}")
        else:
            tok1, tok2 = _p6_tokens(src), _p6_tokens(dst)
            if len(tok1) != len(tok2):
                rep.error("P6", f"edits[{index}] {pair} 音近记号长度不一致 ({len(tok1)} vs {len(tok2)})，{delete_hint}",
                          f"edits[{index}] p6_token_length_mismatch len1={len(tok1)} len2={len(tok2)}")
            else:
                diff_count = 0
                non_hanzi_bad = False
                pinyin_bad = False
                for (is_c1, t1), (is_c2, t2) in zip(tok1, tok2):
                    if t1 != t2:
                        diff_count += 1
                    if is_c1 and is_c2:
                        if not _hanzi_pinyin_close(t1, t2):
                            pinyin_bad = True
                    elif t1 != t2:
                        non_hanzi_bad = True
                if non_hanzi_bad:
                    rep.error("P6", f"edits[{index}] {pair} 非汉字记号（如标点/字母）未能逐字一致，禁止改标点/字母，{delete_hint}",
                              f"edits[{index}] p6_non_hanzi_mismatch")
                if pinyin_bad:
                    rep.error("P6", f"edits[{index}] {pair} 对应汉字无声调拼音编辑距离超过 2，{delete_hint}",
                              f"edits[{index}] p6_pinyin_distance_exceeded")
                if diff_count > 3:
                    rep.error("P6", f"edits[{index}] {pair} 字不同的位置达 {diff_count} 个（超过上限 3），{delete_hint}",
                              f"edits[{index}] p6_diff_positions_exceeded count={diff_count}")

        # P7 数字保真
        d_from = "".join(ch for ch in src if ch in CORR_DIGITS)
        d_to = "".join(ch for ch in dst if ch in CORR_DIGITS)
        if d_from and not _is_subsequence(d_from, d_to):
            rep.error("P7", f"edits[{index}] {pair} 改动或删减了 from 中的数字字符，{delete_hint}",
                      f"edits[{index}] p7_digit_fidelity from_digits={len(d_from)} to_digits={len(d_to)}")

        # P8 符号保真
        if any(dst.count(sym) > src.count(sym) for sym in CORR_SYMBOLS):
            rep.error("P8", f"edits[{index}] {pair} to 中保真符号数量超过 from，{delete_hint}",
                      f"edits[{index}] p8_symbol_fidelity")

        # W2 无锚建议提示
        in_glossary = any(term in dst for term in glossary if term)
        in_context_or_seg = bool(dst and dst in all_text)
        if not in_glossary and not in_context_or_seg:
            rep.warn("W2", f"edits[{index}] seq={seq} 为无锚补丁，仅作为建议展示",
                     f"edits[{index}] unanchored_suggestion seq={seq} to_len={len(dst)}")

    # P5 同 seq 最多 3 条且位置互不重叠
    for seq, count in per_seq_count.items():
        if count > 3:
            rep.error("P5", f"seq={seq} 输出了 {count} 条补丁，超过上限 3",
                      f"seq={seq} edit_limit_exceeded count={count}")
    for seq, spans in per_seq_spans.items():
        ordered = sorted(spans, key=lambda item: (item[0], item[1], item[2]))
        for i in range(len(ordered) - 1):
            _, prev_end, prev_idx = ordered[i]
            cur_start, _, cur_idx = ordered[i + 1]
            if prev_end > cur_start:
                rep.error("P5", f"seq={seq} 中 edits[{prev_idx}] 与 edits[{cur_idx}] 位置重叠",
                          f"seq={seq} overlapping_spans edits={prev_idx},{cur_idx}")
    return rep
