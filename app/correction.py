"""确定性 ASR 纠错补丁引擎：锚点分类、三档应用与笔记展示替换。

所有确定性逻辑（锚点判定、唯一子串定位、无锚建议渲染、笔记 evidence 展示替换）
均在此处由代码完成，模型只输出 {seq, from, to}。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Iterable, Literal

AnchorType = Literal["glossary", "context", "none"]
ApplyMode = Literal["display", "anchored_only", "all"]

_NOTE_CATEGORIES = ("key_points", "definitions", "emphasis", "todos", "prequestion")


@dataclass(frozen=True)
class ClassifiedEdit:
    seq: int
    src: str
    dst: str
    anchor: AnchorType


def _seg_field(seg: Any, name: str, default: Any = None) -> Any:
    if isinstance(seg, dict):
        return seg.get(name, default)
    return getattr(seg, name, default)


def _base_text(seg: Any) -> str:
    raw = _seg_field(seg, "raw_text", None)
    if raw not in (None, ""):
        return str(raw)
    return str(_seg_field(seg, "text", "") or "")


def classify_edits(edits: Iterable[dict], *,
                   glossary: Iterable[str] = (),
                   context_texts: Iterable[str] = (),
                   segment_texts: Iterable[str] = ()) -> list[ClassifiedEdit]:
    """按优先级 glossary > context > none 对纠错补丁分类。"""
    terms = [str(term).strip() for term in glossary if str(term).strip()]
    corpus = "\n".join([*(str(t) for t in context_texts), *(str(t) for t in segment_texts)])
    result: list[ClassifiedEdit] = []
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        seq = int(edit["seq"])
        src = str(edit["from"])
        dst = str(edit["to"])
        if any(term in dst for term in terms):
            anchor: AnchorType = "glossary"
        elif dst and dst in corpus:
            anchor = "context"
        else:
            anchor = "none"
        result.append(ClassifiedEdit(seq=seq, src=src, dst=dst, anchor=anchor))
    return result


def apply_edits_to_text(text: str, edits: Iterable[ClassifiedEdit], *,
                        mode: ApplyMode = "display") -> str:
    """将同片段的多条补丁按原文区间从右到左确定性替换。"""
    if not text:
        return text
    spans: list[tuple[int, int, ClassifiedEdit]] = []
    for edit in edits:
        if mode == "anchored_only" and edit.anchor == "none":
            continue
        if not edit.src or text.count(edit.src) != 1:
            continue
        start = text.find(edit.src)
        spans.append((start, start + len(edit.src), edit))

    if not spans:
        return text

    # 检查并过滤潜在重叠区间，随后按起点降序从右到左替换，避免下标偏移。
    ordered_asc = sorted(spans, key=lambda item: (item[0], item[1]))
    non_overlapping: list[tuple[int, int, ClassifiedEdit]] = []
    last_end = -1
    for start, end, edit in ordered_asc:
        if start >= last_end:
            non_overlapping.append((start, end, edit))
            last_end = end

    out = text
    for start, end, edit in reversed(non_overlapping):
        if mode == "display" and edit.anchor == "none":
            replacement = f"{edit.src}〔建议：{edit.dst}〕"
        else:
            replacement = edit.dst
        out = out[:start] + replacement + out[end:]
    return out


def apply_edits_to_segments(segments: Iterable[Any],
                            classified: Iterable[ClassifiedEdit], *,
                            mode: ApplyMode = "anchored_only") -> dict[int, str]:
    """返回每个发生变化的 {seq: 新文本} 映射；始终以 raw_text 为替换起点。"""
    by_seq: dict[int, list[ClassifiedEdit]] = {}
    for edit in classified:
        by_seq.setdefault(edit.seq, []).append(edit)

    updated: dict[int, str] = {}
    for seg in segments:
        seq = int(_seg_field(seg, "seq"))
        edits = by_seq.get(seq)
        if not edits:
            continue
        base = _base_text(seg)
        new_text = apply_edits_to_text(base, edits, mode=mode)
        if new_text != base:
            updated[seq] = new_text
    return updated


def apply_edits_to_notes_display(notes: dict | None,
                                 classified: Iterable[ClassifiedEdit], *,
                                 raw_segments: Iterable[Any] | None = None) -> dict | None:
    """深拷贝 notes 并按 display 策略更新所有条目的 evidence 展示文本。"""
    if notes is None:
        return None
    out = copy.deepcopy(notes)
    edits_list = list(classified)
    if not edits_list:
        return out

    seg_bounds: dict[int, tuple[float, float]] = {}
    if raw_segments is not None:
        for seg in raw_segments:
            seq = int(_seg_field(seg, "seq"))
            seg_bounds[seq] = (float(_seg_field(seg, "start_ts")), float(_seg_field(seg, "end_ts")))

    for category in _NOTE_CATEGORIES:
        items = out.get(category)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            evidence = item.get("evidence")
            if not isinstance(evidence, str) or not evidence:
                continue
            candidates = edits_list
            if seg_bounds and isinstance(item.get("start_ts"), (int, float)) and isinstance(item.get("end_ts"), (int, float)):
                item_start = float(item["start_ts"])
                item_end = float(item["end_ts"])
                filtered = [
                    edit for edit in edits_list
                    if edit.seq in seg_bounds
                    and seg_bounds[edit.seq][1] > item_start - 1e-6
                    and seg_bounds[edit.seq][0] < item_end + 1e-6
                ]
                if filtered:
                    candidates = filtered
            item["evidence"] = apply_edits_to_text(evidence, candidates, mode="display")
    return out
