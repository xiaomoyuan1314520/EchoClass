"""三用途流水线：提示词 + 调用层 + 校验器的组装点。

业务代码（ASR 流、滚动窗口、前端 API）只需要调用这里的三个函数，
不直接碰 base_url / api_key / model_name，也不直接拼提示词。
"""
from __future__ import annotations

import copy
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Literal

from . import validators
from .client import ApiError, ChatOptions, DegradedMode, OpenAIClient
from .payload import (compose_cards_input, compose_correction_input,
                      compose_rag_input, compose_window_input)
from .prompts import load_prompt
from .retrieval import select_slices

RECON_BUDGET = 20.0
RAG_BUDGET = 20.0
CORRECTION_BUDGET = 10.0

DEFAULT_OPTIONS = {
    "recon": ChatOptions(temperature=0.2, max_tokens=1200, timeout_sec=RECON_BUDGET),
    "rag": ChatOptions(temperature=0.1, max_tokens=900, timeout_sec=RAG_BUDGET),
    "cards": ChatOptions(temperature=0.3, max_tokens=2500, timeout_sec=120.0),
    "correction": ChatOptions(temperature=0.0, max_tokens=600, timeout_sec=CORRECTION_BUDGET, json_mode=True),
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
    sub_calls: int = 0
    dropped_cards: int = 0
    sub_failed: int = 0
    difficulty_calibrated: bool = False

    @property
    def errors(self) -> list[str]:
        return self.report.errors


def _attempt(client: OpenAIClient, prompt: str, user_content: str,
             validate: Callable[[dict], validators.Report],
             opts: ChatOptions, max_attempts: int = 2,
             normalize: Callable[[dict], tuple[dict, bool, bool]] | None = None,
             budget_sec: float | None = None,
             stop_event: threading.Event | None = None) -> PipelineResult:
    content = user_content
    last_report = validators.Report()
    last_data: dict | None = None
    was_normalized = False
    deadline = (time.monotonic() + budget_sec) if budget_sec is not None else opts.deadline
    attempts_done = 0
    for attempt in range(1, max_attempts + 1):
        if stop_event is not None and stop_event.is_set():
            if attempts_done == 0:
                return PipelineResult(ok=False, report=last_report, attempts=0,
                                      message="服务正在停止，已取消模型调用", reason="api_error")
            break
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if attempts_done == 0:
                    return PipelineResult(ok=False, report=last_report, attempts=0,
                                          message="模型服务调用超时（预算耗尽）", reason="api_error")
                break
            single_cap = opts.timeout_sec if opts.timeout_sec is not None else remaining
            call_opts = replace(
                opts,
                timeout_sec=min(single_cap, remaining),
                deadline=deadline,
                cancel_event=stop_event or opts.cancel_event,
            )
        else:
            call_opts = replace(opts, cancel_event=stop_event or opts.cancel_event)
        attempts_done = attempt
        try:
            data = client.chat_json(prompt, content, call_opts)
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
                              attempts=attempts_done or max_attempts, reason="ok",
                              was_normalized=was_normalized)
    return PipelineResult(ok=False, report=last_report, attempts=attempts_done or max_attempts,
                          message="语义校验未通过，已返回空结果", reason="invalid",
                          was_normalized=was_normalized)


def recon_window(client: OpenAIClient, window_start: float, window_end: float,
                 segments: list[dict], max_attempts: int = 2,
                 budget_sec: float = RECON_BUDGET,
                 stop_event: threading.Event | None = None) -> PipelineResult:
    """用途一：30 秒滚动窗口 → 结构化笔记 JSON（含重试总预算封顶）。"""
    raw = compose_window_input(window_start, window_end, segments)
    return _attempt(client, load_prompt("recon"), raw,
                    lambda data: validators.validate_notes(raw, data),
                    DEFAULT_OPTIONS["recon"], max_attempts,
                    budget_sec=budget_sec, stop_event=stop_event)


def correct_window(client: OpenAIClient, segments: Iterable[object], *,
                   context: Iterable[object] = (),
                   glossary: Iterable[str] = (),
                   max_attempts: int = 2,
                   budget_sec: float = CORRECTION_BUDGET,
                   stop_event: threading.Event | None = None) -> PipelineResult:
    """用途四：窗口 ASR 错字纠正旁路（temperature=0、max_tokens=600、10s 总预算）。"""
    raw = compose_correction_input(segments, context=context, glossary=glossary)
    return _attempt(client, load_prompt("correction"), raw,
                    lambda data: validators.validate_correction(raw, data),
                    DEFAULT_OPTIONS["correction"], max_attempts,
                    budget_sec=budget_sec, stop_event=stop_event)


def answer_question(client: OpenAIClient, question: str, notes: dict,
                    slices: list[dict], max_attempts: int = 2,
                    pretrim: bool = True,
                    budget_sec: float = RAG_BUDGET,
                    stop_event: threading.Event | None = None) -> PipelineResult:
    """用途二：课后追问 → 带课堂时间戳回链的答案（含重试总预算封顶）。"""
    if pretrim:
        slices = select_slices(question, notes, slices).selected
    raw = compose_rag_input(question, notes, slices)
    slices_text = raw[raw.find("SLICES:"):] if "SLICES:" in raw else ""
    return _attempt(client, load_prompt("rag"), raw,
                    lambda data: validators.validate_rag(slices_text, data),
                    DEFAULT_OPTIONS["rag"], max_attempts,
                    budget_sec=budget_sec, stop_event=stop_event)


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


_DIFFICULTY_SPLIT_RE = re.compile(r"[，,、；;]")
_CONDITION_WORDS = ("如果", "当", "若", "除非")


def _back_elements(back: str) -> int:
    parts = [part.strip() for part in _DIFFICULTY_SPLIT_RE.split(back) if part.strip()]
    conditions = sum(back.count(word) for word in _CONDITION_WORDS)
    return max(len(parts), 1) + conditions


def _calibrate_difficulty(data: dict) -> bool:
    cards = [card for card in data.get("cards", []) if isinstance(card, dict)]
    if not cards:
        return False
    before = [card.get("difficulty") for card in cards]
    counts = [_back_elements(str(card.get("back", ""))) for card in cards]
    lengths = [len(str(card.get("back", ""))) for card in cards]

    hard_index = max(range(len(cards)), key=lambda index: (counts[index], lengths[index]))
    cards[hard_index]["difficulty"] = "hard"

    easy_candidates = [
        index for index in range(len(cards))
        if index != hard_index and counts[index] <= 1 and lengths[index] <= 25
    ]
    easy_candidates.sort(key=lambda index: (lengths[index], counts[index], index))
    easy_indices = easy_candidates[:2]
    if len(easy_indices) < 2:
        for index in sorted(
            (i for i in range(len(cards)) if i != hard_index and i not in easy_indices),
            key=lambda i: (lengths[i], counts[i], i),
        ):
            easy_indices.append(index)
            if len(easy_indices) >= 2:
                break
    for index in easy_indices:
        cards[index]["difficulty"] = "easy"

    if not any(card.get("difficulty") == "medium" for card in cards):
        for index in range(len(cards)):
            if index != hard_index and index not in easy_indices[:2]:
                cards[index]["difficulty"] = "medium"
                break
    return before != [card.get("difficulty") for card in cards]


class _PrefetchedClient:
    def __init__(self, first: dict, delegate: OpenAIClient):
        self.first = first
        self.delegate = delegate
        self.calls = 0

    def chat_json(self, prompt: str, content: str, opts=None) -> dict:
        self.calls += 1
        if self.calls == 1:
            return copy.deepcopy(self.first)
        return self.delegate.chat_json(prompt, content, opts)


_CARD_CATEGORY_RANK = {"definitions": 0, "emphasis": 1, "key_points": 2, "todos": 3}


def _card_entries(notes: dict) -> list[dict]:
    refs = validators.index_note_refs(notes)
    entries: list[dict] = []
    for category in _CARD_CATEGORY_RANK:
        for item in notes.get(category) or []:
            if not isinstance(item, dict):
                continue
            note_id = str(item.get("id") or "")
            if note_id not in refs:
                continue
            text = refs[note_id]["text"]
            info = len(text) + (3 if item.get("formula_or_latex") else 0)
            info += sum(char.isdigit() for char in text)
            entries.append({"id": note_id, "category": category, "item": item, "info": info})
    entries.sort(key=lambda entry: (_CARD_CATEGORY_RANK[entry["category"]], -entry["info"], entry["id"]))
    return entries


def _single_notes(entry: dict) -> dict:
    return {entry["category"]: [entry["item"]]}


def _single_content(entry: dict, hint: str | None = None) -> str:
    content = compose_cards_input(_single_notes(entry)) + "\n\n单条目模式"
    if hint:
        content += f"\n{hint}"
    return content


def _looks_like_batch_output(data: dict, note_id: str) -> bool:
    if not isinstance(data, dict):
        return True
    cards = data.get("cards")
    if not isinstance(cards, list):
        return True
    refs = {str(card.get("note_ref")) for card in cards if isinstance(card, dict)}
    return bool(refs - {note_id})


@dataclass
class _ShardOutcome:
    cards: list[dict]
    calls: int
    dropped: int = 0
    failed: bool = False
    errors: tuple[str, ...] = ()
    error_summaries: tuple[str, ...] = ()


def _exception_summary(exc: Exception) -> str:
    if isinstance(exc, ApiError):
        return f"ApiError(status={exc.status})"
    return type(exc).__name__


def _validate_shard(data: dict, entry: dict) -> tuple[list[dict], validators.Report]:
    single = _single_notes(entry)
    normalized, _, _ = _normalize_cards(data, single)
    report = validators.validate_cards(single, normalized)
    cards = [
        card for card in normalized.get("cards", [])
        if isinstance(card, dict) and str(card.get("note_ref")) == entry["id"]
    ]
    return cards, report


def _fallback_cards(data: dict, entry: dict) -> tuple[list[dict], int]:
    single = _single_notes(entry)
    kept: list[dict] = []
    dropped = 0
    raw_cards = data.get("cards") if isinstance(data, dict) else None
    for card in raw_cards if isinstance(raw_cards, list) else []:
        if not isinstance(card, dict):
            dropped += 1
            continue
        candidate = {
            "schema_version": "1.0",
            "card_count": 1,
            "cards": [card],
            "coverage": {
                "sufficient": False,
                "covered_refs": [entry["id"]],
                "uncovered_refs": [],
                "shortfall_reason": "单条目模式",
            },
        }
        normalized, _, _ = _normalize_cards(candidate, single)
        report = validators.validate_cards(single, normalized)
        if report.ok and normalized.get("cards"):
            kept.append(copy.deepcopy(normalized["cards"][0]))
        else:
            dropped += 1
    return kept, dropped


def _rescue_shard(data: dict, entry: dict, client: OpenAIClient, prompt: str,
                  calls_used: int, max_attempts: int = 2,
                  hint: str | None = None) -> _ShardOutcome:
    base = _single_content(entry, hint)
    content = base
    errors: tuple[str, ...] = ()
    error_summaries: tuple[str, ...] = ()
    for attempt in range(calls_used, max_attempts + 1):
        cards, report = _validate_shard(data, entry)
        if report.ok:
            return _ShardOutcome(cards, calls_used)
        errors = tuple(report.errors)
        error_summaries = report.log_summary()
        if attempt >= max_attempts:
            break
        content = (
            f"{base}\n\n上一次输出未通过单条目校验，请只修正以下问题后重新输出完整 JSON：\n"
            + "\n".join(f"- {message}" for message in errors[:8])
        )
        try:
            data = client.chat_json(prompt, content, DEFAULT_OPTIONS["cards"])
        except Exception as exc:  # noqa: BLE001
            calls_used += 1
            safe = _exception_summary(exc)
            return _ShardOutcome([], calls_used, failed=True,
                                 errors=(safe,), error_summaries=(safe,))
        calls_used += 1

    kept, dropped = _fallback_cards(data, entry)
    return _ShardOutcome(kept, calls_used, dropped, failed=not kept,
                         errors=errors, error_summaries=error_summaries)


def _call_shard(client: OpenAIClient, prompt: str, entry: dict,
                hint: str | None = None, max_attempts: int = 2) -> _ShardOutcome:
    try:
        data = client.chat_json(prompt, _single_content(entry, hint), DEFAULT_OPTIONS["cards"])
    except Exception as exc:  # noqa: BLE001
        safe = _exception_summary(exc)
        return _ShardOutcome([], 1, failed=True, errors=(safe,), error_summaries=(safe,))
    return _rescue_shard(data, entry, client, prompt, 1, max_attempts, hint)


def _todo_template_card(entry: dict) -> dict:
    item = entry["item"]
    text = str(item.get("text") or "")
    due = str(item.get("due_hint") or "")
    back = f"{text} {due}".strip()
    return {
        "id": "c01",
        "type": "assignment",
        "front": "这次作业要完成哪几道题，什么时候交？",
        "back": back,
        "difficulty": "easy",
        "note_ref": entry["id"],
        "evidence": text[:60],
        "start_ts": item["start_ts"],
        "end_ts": item["end_ts"],
    }


def _merge_cards(existing: list[dict], candidates: list[dict]) -> int:
    dropped = 0
    for card in candidates:
        body = validators.grams(str(card.get("back", "")))
        duplicated = any(
            len(body & validators.grams(str(kept.get("back", "")))) > 2
            for kept in existing
        )
        if duplicated:
            dropped += 1
        else:
            existing.append(copy.deepcopy(card))
    return dropped


def build_cards(client: OpenAIClient, notes: dict, max_attempts: int = 2) -> PipelineResult:
    """用途三：按条目分片并发生成，代码合并后做确定性规范化。"""
    raw = compose_cards_input(notes)
    prompt = load_prompt("cards")
    report = validators.Report()
    entries = _card_entries(notes)
    if not entries:
        return PipelineResult(ok=False, report=report, message="没有可生成卡片的笔记条目",
                              reason="invalid")

    first_entry = entries[0]
    try:
        first_data = client.chat_json(prompt, _single_content(first_entry), DEFAULT_OPTIONS["cards"])
    except DegradedMode as exc:
        return PipelineResult(ok=False, report=report, attempts=1, message=exc.user_message,
                              reason="degraded", sub_calls=1)
    except ApiError as exc:
        return PipelineResult(ok=False, report=report, attempts=1,
                              message=f"模型服务调用失败：{exc.status}",
                              reason="api_error", sub_calls=1)
    sub_calls = 1
    if _looks_like_batch_output(first_data, first_entry["id"]):
        prefetched = _PrefetchedClient(first_data, client)
        result = _attempt(prefetched, prompt, raw,
                          lambda data: validators.validate_cards(notes, data),
                          DEFAULT_OPTIONS["cards"], max_attempts,
                          normalize=lambda data: _normalize_cards(data, notes))
        result.sub_calls = prefetched.calls
        return result

    merged: list[dict] = []
    dropped = 0
    sub_failed = 0

    def absorb(outcome: _ShardOutcome, entry: dict, limit: int | None = None) -> None:
        nonlocal dropped, sub_failed
        cards = outcome.cards[:limit] if limit is not None else outcome.cards
        dropped += outcome.dropped
        dropped += _merge_cards(merged, cards)
        if outcome.failed:
            sub_failed += 1
            detail = outcome.error_summaries[0] if outcome.error_summaries else "no_usable_card"
            report.warn(
                "C0",
                f"单条目 {entry['id']} 生成失败，保留 {len(cards)} 张：{detail}",
                f"shard_failed ref={entry['id']} kept={len(cards)} reason={detail}",
            )
            if entry["category"] == "todos" and not cards:
                merged.append(_todo_template_card(entry))

    first_outcome = _rescue_shard(first_data, first_entry, client, prompt, 1, max_attempts)
    sub_calls = first_outcome.calls
    absorb(first_outcome, first_entry)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            pool.submit(_call_shard, client, prompt, entry, None, max_attempts): index
            for index, entry in enumerate(entries[1:], start=1)
        }
        outcomes: dict[int, _ShardOutcome] = {}
        for future in as_completed(futures):
            outcomes[futures[future]] = future.result()
    for index in sorted(outcomes):
        sub_calls += outcomes[index].calls
        absorb(outcomes[index], entries[index])

    top_up_rounds = 0
    while len(merged) < 10 and top_up_rounds < 2 and len(entries) >= 3:
        counts = Counter(str(card.get("note_ref")) for card in merged)
        candidates = [entry for entry in entries if counts[entry["id"]] < 3]
        if not candidates:
            break
        need = 10 - len(merged)
        batch = candidates[:max(1, (need + 2) // 3)]
        for entry in batch:
            if len(merged) >= 10:
                break
            capacity = 3 - counts[entry["id"]]
            outcome = _call_shard(
                client, prompt, entry, "请补充该条目另一个侧面，避免与已有卡片同义。", max_attempts
            )
            sub_calls += outcome.calls
            dropped += outcome.dropped
            kept = outcome.cards[:capacity]
            dropped += _merge_cards(merged, kept)
            counts[entry["id"]] += len(kept)
            if outcome.failed:
                detail = outcome.error_summaries[0] if outcome.error_summaries else "no_usable_card"
                report.warn(
                    "C0",
                    f"补齐 {entry['id']} 失败：{detail}",
                    f"top_up_failed ref={entry['id']} reason={detail}",
                )
        top_up_rounds += 1

    final = {
        "schema_version": "1.0",
        "card_count": len(merged),
        "cards": merged,
        "coverage": {
            "sufficient": False,
            "covered_refs": [],
            "uncovered_refs": [],
            "shortfall_reason": "单条目模式" if len(entries) == 1 else None,
        },
    }
    normalized, was_normalized, _ = _normalize_cards(final, notes)
    final_report = validators.validate_cards(notes, normalized)
    difficulty_calibrated = False
    if any(message.startswith("[C9]") for message in final_report.errors):
        difficulty_calibrated = _calibrate_difficulty(normalized)
        if difficulty_calibrated:
            final_report = validators.validate_cards(notes, normalized)
    for warning in report.warnings:
        final_report.warnings.append(warning)
    for warning_summary in report.warning_summaries:
        final_report.warning_summaries.append(warning_summary)
    if final_report.ok:
        return PipelineResult(ok=True, data=normalized, report=final_report,
                              attempts=sub_calls, reason="ok", was_normalized=was_normalized,
                              sub_calls=sub_calls, dropped_cards=dropped, sub_failed=sub_failed,
                              difficulty_calibrated=difficulty_calibrated)
    return PipelineResult(ok=False, report=final_report, attempts=sub_calls,
                          message="语义校验未通过，已返回空结果", reason="invalid",
                          was_normalized=was_normalized, sub_calls=sub_calls,
                          dropped_cards=dropped, sub_failed=sub_failed,
                          difficulty_calibrated=difficulty_calibrated)
