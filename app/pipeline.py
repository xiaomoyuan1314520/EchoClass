"""三用途流水线：提示词 + 调用层 + 校验器的组装点。

业务代码（ASR 流、滚动窗口、前端 API）只需要调用这里的三个函数，
不直接碰 base_url / api_key / model_name，也不直接拼提示词。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from . import validators
from .client import ApiError, ChatOptions, DegradedMode, OpenAIClient
from .payload import compose_cards_input, compose_rag_input, compose_window_input
from .prompts import load_prompt
from .retrieval import select_slices

DEFAULT_OPTIONS = {
    "recon": ChatOptions(temperature=0.2, max_tokens=1200, timeout_sec=20.0),
    "rag": ChatOptions(temperature=0.1, max_tokens=900, timeout_sec=20.0),
    "cards": ChatOptions(temperature=0.3, max_tokens=2500, timeout_sec=60.0),
}


@dataclass
class PipelineResult:
    ok: bool
    data: dict | None = None
    report: validators.Report = field(default_factory=validators.Report)
    attempts: int = 0
    message: str | None = None          # 降级或失败时给前端的展示文案
    reason: Literal["ok", "degraded", "api_error", "invalid"] = "ok"
    was_normalized: bool = False

    @property
    def errors(self) -> list[str]:
        return self.report.errors


def _attempt(client: OpenAIClient, prompt: str, user_content: str,
             validate: Callable[[dict], validators.Report],
             opts: ChatOptions, max_attempts: int = 2,
             normalize: Callable[[dict], tuple[dict, bool, bool]] | None = None) -> PipelineResult:
    content = user_content
    last_report = validators.Report()
    last_data: dict | None = None
    was_normalized = False
    for attempt in range(1, max_attempts + 1):
        try:
            data = client.chat_json(prompt, content, opts)
        except DegradedMode as exc:
            return PipelineResult(ok=False, report=last_report, attempts=attempt,
                                  message=exc.user_message, reason="degraded")
        except ApiError as exc:
            return PipelineResult(ok=False, report=last_report, attempts=attempt,
                                  message=f"模型服务调用失败：{exc.status}", reason="api_error")
        force_retry = False
        if normalize is not None:
            data, was_normalized, force_retry = normalize(data)
        report = validate(data)
        last_data = data
        if report.ok and not (force_retry and attempt < max_attempts):
            return PipelineResult(ok=True, data=data, report=report, attempts=attempt,
                                  reason="ok", was_normalized=was_normalized)
        if report.ok:
            last_report = report
            continue
        last_report = report
        # 把机器能判定的失败原因回灌给模型，只重试一次
        content = (
            f"{user_content}\n\n"
            "上一次输出未通过机器校验，请修正以下问题后重新输出完整 JSON：\n"
            + "\n".join(f"- {err}" for err in report.errors[:8])
        )
    if last_report.ok:
        return PipelineResult(ok=True, data=last_data, report=last_report,
                              attempts=max_attempts, reason="ok",
                              was_normalized=was_normalized)
    return PipelineResult(ok=False, report=last_report, attempts=max_attempts,
                          message="语义校验未通过，已返回空结果", reason="invalid",
                          was_normalized=was_normalized)


def recon_window(client: OpenAIClient, window_start: float, window_end: float,
                 segments: list[dict], max_attempts: int = 2) -> PipelineResult:
    """用途一：30 秒滚动窗口 → 结构化笔记 JSON。"""
    raw = compose_window_input(window_start, window_end, segments)
    return _attempt(client, load_prompt("recon"), raw,
                    lambda data: validators.validate_notes(raw, data),
                    DEFAULT_OPTIONS["recon"], max_attempts)


def answer_question(client: OpenAIClient, question: str, notes: dict,
                    slices: list[dict], max_attempts: int = 2,
                    pretrim: bool = True) -> PipelineResult:
    """用途二：课后追问 → 带课堂时间戳回链的答案。"""
    if pretrim:
        slices = select_slices(question, notes, slices).selected
    raw = compose_rag_input(question, notes, slices)
    slices_text = raw[raw.find("SLICES:"):] if "SLICES:" in raw else ""
    return _attempt(client, load_prompt("rag"), raw,
                    lambda data: validators.validate_rag(slices_text, data),
                    DEFAULT_OPTIONS["rag"], max_attempts)


def _normalize_cards(data: dict, notes: dict) -> tuple[dict, bool, bool]:
    """只做排序、计数、覆盖度与 sufficient 的确定性重算。"""
    if not isinstance(data, dict):
        return data, False, False
    original = copy.deepcopy(data)
    original_cards = original.get("cards")
    force_retry = isinstance(original_cards, list) and original.get("card_count") != len(original_cards)
    cards = data.get("cards")
    if isinstance(cards, list):
        def sort_key(card):
            try:
                start = float(card.get("start_ts", 0.0))
            except (TypeError, ValueError):
                start = 0.0
            try:
                priority = validators.TYPE_PRIORITY.index(card.get("type"))
            except ValueError:
                priority = len(validators.TYPE_PRIORITY)
            return start, priority

        data["cards"] = sorted(cards, key=sort_key)
        for index, card in enumerate(data["cards"], start=1):
            if isinstance(card, dict):
                card["id"] = f"c{index:02d}"
        data["card_count"] = len(data["cards"])

        coverage = data.get("coverage")
        if isinstance(coverage, dict):
            refs = set(validators.index_note_refs(notes))
            used = {
                str(card.get("note_ref"))
                for card in data["cards"] if isinstance(card, dict)
            } & refs
            coverage["covered_refs"] = sorted(used)
            coverage["uncovered_refs"] = sorted(refs - used)
            sufficient = len(data["cards"]) >= 10
            coverage["sufficient"] = sufficient
            if sufficient:
                coverage["shortfall_reason"] = None
            elif not coverage.get("shortfall_reason"):
                coverage["shortfall_reason"] = f"卡片数 {len(data['cards'])} 张，未达到 10 张下限"
    return data, original != data, force_retry


def build_cards(client: OpenAIClient, notes: dict, max_attempts: int = 2) -> PipelineResult:
    """用途三：整节课笔记 → Anki 式复习卡片；校验前先做确定性规范化。"""
    raw = compose_cards_input(notes)
    return _attempt(client, load_prompt("cards"), raw,
                    lambda data: validators.validate_cards(notes, data),
                    DEFAULT_OPTIONS["cards"], max_attempts,
                    normalize=lambda data: _normalize_cards(data, notes))
