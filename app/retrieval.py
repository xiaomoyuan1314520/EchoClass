"""RAG 检索预裁剪：把 prompts/02【检索裁剪规则】落成纯函数。

服务端预裁剪永不交空集；prompts/02 规则 5 的 not_covered 由模型依据切片内容自行判断。
jieba 在模块导入时预热一次，避免首个真实请求承担建词典开销。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import jieba

jieba.initialize()

TRIGGER_SLICES = 60
TRIGGER_CHARS = 6000
KEEP_CHARS = 3000
KEEP_SLICES = 40
NOTE_LIMIT = 3
CONTEXT_PADDING_SECONDS = 30
LOOSE_LIMIT = 20
RECENT_LIMIT = 30
CHAR_TOP_LIMIT = 10

CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
EN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_+\-]*")
NOTE_CATEGORIES = ("key_points", "definitions", "emphasis", "todos", "prequestion")
LOOSE_TOKENS = {
    "交", "写", "做", "考", "讲", "问", "看", "算", "听", "背", "抄",
    "读", "改", "查", "找", "用", "记", "答",
}


@dataclass(frozen=True)
class RetrievalResult:
    selected: list[dict]
    debug: dict = field(default_factory=dict)
    not_found: bool = False


def _keywords(text: object) -> set[str]:
    raw = "" if text is None else str(text)
    words: set[str] = set()
    for token in jieba.lcut(raw):
        token = token.strip()
        if len(token) >= 2:
            words.add(token)
    words.update(EN_WORD.findall(raw))
    for run in CJK_RUN.findall(raw):
        for size in (2, 3, 4):
            for index in range(len(run) - size + 1):
                words.add(run[index:index + size])
    return words


def _loose_tokens(question: object) -> set[str]:
    return {char for char in str(question or "") if char in LOOSE_TOKENS}


def _note_text(item: dict) -> str:
    for key in ("text", "statement", "term"):
        value = item.get(key)
        if value:
            return str(value)
    return ""


def _note_entries(notes: dict) -> list[dict]:
    entries: list[dict] = []
    if not isinstance(notes, dict):
        return entries
    for category in NOTE_CATEGORIES:
        items = notes.get(category)
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            entries.append({
                "id": str(item.get("id") or f"{category}_{index:02d}"),
                "text": _note_text(item),
                "keywords": _keywords(_note_text(item)),
                "start_ts": item.get("start_ts"),
                "end_ts": item.get("end_ts"),
            })
    return entries


def _slice_id(item: dict, index: int) -> str:
    return str(item.get("id") or item.get("slice_id") or f"S{index + 1}")


def _slice_text(item: dict) -> str:
    return str(item.get("text") or "")


def _slice_time(item: dict) -> tuple[float, float]:
    try:
        return float(item.get("start_ts", 0.0)), float(item.get("end_ts", 0.0))
    except (TypeError, ValueError):
        return 0.0, 0.0


def _weighted_hits(text: str, strict: set[str], loose: set[str]) -> int:
    strict_hits = len(_keywords(text) & strict)
    loose_hits = sum(1 for token in loose if token in text)
    return strict_hits * 2 + loose_hits


def _char_overlap(text: str, question: object) -> int:
    chars = {char for char in str(question or "") if not char.isspace()}
    return sum(1 for char in chars if char in text)


def _ordered(indices) -> list[int]:
    seen: set[int] = set()
    result: list[int] = []
    for index in sorted(indices):
        if index not in seen:
            seen.add(index)
            result.append(index)
    return result


def _char_count(slices: list[dict], indices: list[int]) -> int:
    return sum(len(_slice_text(slices[index])) for index in indices)


def _trim_to_budget(slices: list[dict], indices: list[int], hits: dict[int, int],
                    limit: int = KEEP_SLICES) -> list[int]:
    indices = _ordered(indices)
    if not indices:
        return []
    if len(indices) <= limit and _char_count(slices, indices) <= KEEP_CHARS:
        return indices

    hit_ids = set(hits)
    ranked = sorted(
        indices,
        key=lambda index: (0 if index in hit_ids else 1, -hits.get(index, 0), index),
    )
    kept: list[int] = []
    kept_chars = 0
    for index in ranked:
        if len(kept) >= limit:
            break
        chars = len(_slice_text(slices[index]))
        if kept and kept_chars + chars > KEEP_CHARS:
            continue
        kept.append(index)
        kept_chars += chars
    return _ordered(kept or ranked[:1])


def select_slices(question: str, notes: dict, slices: list[dict]) -> RetrievalResult:
    """按提示词规则预裁剪切片；输入列表不被修改，且非空输入永不返回空集。"""
    total_slices = len(slices)
    total_chars = sum(len(_slice_text(item)) for item in slices)
    ids = [_slice_id(item, index) for index, item in enumerate(slices)]
    debug = {
        "bypass": False,
        "fallback": "strict",
        "matched_notes": [],
        "matched_slice_ids": [],
        "total_slices": total_slices,
        "total_chars": total_chars,
        "kept_chars": 0,
    }

    if total_slices <= TRIGGER_SLICES and total_chars <= TRIGGER_CHARS:
        debug.update(bypass=True, matched_slice_ids=list(ids), kept_chars=total_chars)
        return RetrievalResult(list(slices), debug, not_found=not slices)

    question_keywords = _keywords(question)
    loose = _loose_tokens(question)
    matched_notes: list[tuple[int, dict]] = []
    for entry in _note_entries(notes):
        score = len(question_keywords & entry["keywords"])
        if score:
            matched_notes.append((score, entry))
    matched_notes.sort(key=lambda pair: -pair[0])
    top_notes = matched_notes[:NOTE_LIMIT]
    debug["matched_notes"] = [entry["id"] for _, entry in top_notes]

    all_keywords = set(question_keywords)
    for _, entry in top_notes:
        all_keywords.update(entry["keywords"])

    windows: list[tuple[float, float]] = []
    for _, entry in top_notes:
        start, end = entry["start_ts"], entry["end_ts"]
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            windows.append((float(start) - CONTEXT_PADDING_SECONDS,
                            float(end) + CONTEXT_PADDING_SECONDS))

    indices: list[int] = []
    hits: dict[int, int] = {}
    if windows:
        for index, item in enumerate(slices):
            start, end = _slice_time(item)
            if any(start <= window_end and end >= window_start for window_start, window_end in windows):
                indices.append(index)
        hits = {index: _weighted_hits(_slice_text(slices[index]), all_keywords, loose)
                for index in indices}

    not_found = False
    if not indices:
        hits = {
            index: score
            for index, item in enumerate(slices)
            if (score := _weighted_hits(_slice_text(item), question_keywords, loose)) > 0
        }
        if hits:
            debug["fallback"] = "loose"
            indices = _ordered(
                neighbor
                for index in hits
                for neighbor in (index - 1, index, index + 1)
                if 0 <= neighbor < total_slices
            )
            indices = _trim_to_budget(slices, indices, hits, LOOSE_LIMIT)
        else:
            debug["fallback"] = "recent"
            char_hits = {
                index: _char_overlap(_slice_text(item), question)
                for index, item in enumerate(slices)
            }
            top_char = sorted(char_hits, key=lambda index: (-char_hits[index], index))[:CHAR_TOP_LIMIT]
            recent = list(range(max(0, total_slices - RECENT_LIMIT), total_slices))
            indices = _ordered(set(top_char) | set(recent))
            hits = {index: char_hits[index] for index in top_char}
            not_found = not any(char_hits.values())

    indices = _trim_to_budget(slices, indices, hits)
    debug["matched_slice_ids"] = [ids[index] for index in indices]
    debug["kept_chars"] = _char_count(slices, indices)
    return RetrievalResult([slices[index] for index in indices], debug, not_found)
