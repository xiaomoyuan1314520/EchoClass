"""把上游数据拼成三份提示词约定的输入格式。

三处输入格式必须与 prompts/*.md 的【输入说明】逐字对齐，
格式漂移会让后校验规则（R2/R4、G1/G2、C2/C3）失效，所以集中在这里。
"""
from __future__ import annotations

import json
from typing import Iterable


def _fmt_ts(value: float) -> str:
    return f"{value:.1f}"


def _speaker_prefix(speaker: object) -> str:
    value = str(speaker or "").strip()
    if value and value not in {"未知", "unknown", "UNKNOWN"}:
        return f"{value}: "
    return ""


def compose_window_input(window_start: float, window_end: float,
                         segments: Iterable[dict]) -> str:
    """用途一输入：WINDOW 头 + 每行 `[start-end] [说话人: ]文本`。

    speaker 为空/未知时省略前缀，触发提示词 01 的“标记缺失”分支。
    segments: [{"start_ts":128.0,"end_ts":131.2,"speaker":"老师","text":"..."}]
    """
    lines = [f"WINDOW: {_fmt_ts(window_start)}-{_fmt_ts(window_end)}"]
    for seg in segments:
        prefix = _speaker_prefix(seg.get("speaker"))
        lines.append(
            f"[{_fmt_ts(seg['start_ts'])}-{_fmt_ts(seg['end_ts'])}] {prefix}{seg['text']}"
        )
    return "\n".join(lines)


def compose_rag_input(question: str, notes: dict, slices: Iterable[dict]) -> str:
    """用途二输入：QUESTION / NOTES / SLICES 三段。

    slices: [{"id":"S1","start_ts":128.0,"end_ts":131.2,"speaker":"老师","text":"..."}]
    """
    blocks = ["QUESTION:", f"  {question.strip()}", "", "NOTES:", "  " + json.dumps(notes, ensure_ascii=False),
              "", "SLICES:"]
    for item in slices:
        prefix = _speaker_prefix(item.get("speaker"))
        blocks.append(
            f"  [{item['id']}] {_fmt_ts(item['start_ts'])}-{_fmt_ts(item['end_ts'])} {prefix}{item['text']}"
        )
    return "\n".join(blocks)


def compose_cards_input(notes: dict) -> str:
    """用途三输入：单个笔记 JSON 对象。"""
    return json.dumps(notes, ensure_ascii=False, indent=2)
