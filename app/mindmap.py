"""整课 AI 逻辑思维导图引擎：通读整课连续转写与笔记，过滤碎句噪音并生成 2~3 层主题结构树。

严格遵守架构约定：
- 不修改 prompts/01~04；
- 不包含任何硬编码模型名、地址或 HTTP 调用，模型访问统一经由 OpenAIClient.chat_json；
- 缺 Key 走 DegradedMode，不崩溃、不静默吞掉。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Iterable

from .client import ApiError, ChatOptions, DegradedMode, OpenAIClient

VALID_KINDS = ("theorem", "concept", "formula", "emphasis", "todo")

MINDMAP_SYSTEM_PROMPT = """你是一位专门服务听障学生的课堂知识结构化整理专家。你的任务是把一段可能被语音识别切碎、含口语杂音和同音误识别的整课课堂转写，真正读懂后整理成一棵逻辑清晰、重点突出、能一眼看懂的 2~3 层思维导图 JSON。

必须严格遵守以下规则：
1. 【必须输出纯 JSON 对象】禁止 Markdown 代码块、禁止解释文字。结构固定为：
{
  "title": "本课核心主题（4~16字）",
  "branches": [
    {
      "label": "一级主题分支（如：定理一：单调性判定，4~18字）",
      "kind": "theorem | concept | formula | emphasis | todo",
      "summary": "一句话讲清本模块的完整前提条件与核心结论（14~48字）",
      "start_ts": 0.0,
      "end_ts": 42.4,
      "children": [
        {
          "label": "二级核心要点（必须完整自洽，兼顾条件与结论，8~32字）",
          "start_ts": 12.6,
          "end_ts": 38.8,
          "children": [
            {
              "label": "三级补充条件/公式/结论（可选，4~22字）",
              "start_ts": 12.6,
              "end_ts": 18.6
            }
          ]
        }
      ]
    }
  ]
}
2. 【跨断句理解与去噪】语音识别按几秒切块，常把同一句话拆到相邻片段，还可能带有口误（如“删掉今天”）或同音字错误（如“连去→连续”“可到→可导”“f次x→f'(x)”“凹凸弧→凸弧/凹弧”“对涂的→凸的”“利姆→lim”）。你必须结合上下文读懂老师真正要讲的定理、定义与结论，过滤无意义碎句，在节点中写出正确、通顺的书面表达。
3. 【忠于本课，不编造跨章内容】只能整理本次输入里真正讲到的知识点，绝不捏造课上未讲过的新章节或虚构作业。
4. 【按知识逻辑组织，而非按时间流水账】顶层 2~8 个逻辑分支（branches），每个分支下 1~6 个凝练子节点（children），关键公式或前提条件可拆到第 3 层叶子（0~4 个）。禁止直接照抄破碎的转写短句凑数。
5. 【时间戳溯源】每个节点的 start_ts 与 end_ts 必须取自该知识点所覆盖输入片段的真实时间范围（start_ts <= end_ts），方便听障学生点击导图节点跳回左侧课堂原话。
6. 【增量生长，保留已有知识脉络】当输入包含 PREVIOUS_MINDMAP 时，说明课堂正在继续推进。你必须保留前面已经稳定的主干与知识点（仅修正明显错别字或补充新讲细节），把新讲内容挂载为新的 branches 或对应分支下的新 children，禁止为了压缩篇幅而删掉前文讲过的章节或要点。"""

_PUNCT_ONLY_RE = re.compile(r"^[\W_]+$")


@dataclass
class MindmapResult:
    ok: bool
    data: dict | None = None
    message: str | None = None
    reason: str = "ok"  # "ok" | "degraded" | "api_error" | "invalid" | "empty"
    segment_count: int = 0


def _seg_fields(seg: Any) -> tuple[float, float, str]:
    if isinstance(seg, dict):
        return float(seg.get("start_ts", 0.0)), float(seg.get("end_ts", 0.0)), str(seg.get("text") or "")
    return float(getattr(seg, "start_ts", 0.0)), float(getattr(seg, "end_ts", 0.0)), str(getattr(seg, "text", "") or "")


def _clean_text(text: str) -> str:
    return re.sub(r"〔建议：[^〕]+〕", "", str(text or "")).strip()


def _format_previous_mindmap(previous_mindmap: dict | None) -> list[str]:
    if not isinstance(previous_mindmap, dict):
        return []
    branches = previous_mindmap.get("branches")
    if not isinstance(branches, list) or not branches:
        return []
    out: list[str] = ["PREVIOUS_MINDMAP:"]
    title = str(previous_mindmap.get("title") or "").strip()
    if title:
        out.append(f"- 主题: {title}")
    for br in branches[:10]:
        if not isinstance(br, dict):
            continue
        label = str(br.get("label") or "").strip()
        if not label:
            continue
        kind = str(br.get("kind") or "concept").strip()
        s = float(br.get("start_ts", 0.0) or 0.0)
        e = float(br.get("end_ts", s) or s)
        out.append(f"  * [{kind} {s:.1f}-{e:.1f}] {label}")
        for ch in (br.get("children") or [])[:6]:
            if not isinstance(ch, dict):
                continue
            ch_label = str(ch.get("label") or "").strip()
            if ch_label:
                leaf_labels = [
                    str(lf.get("label") or "").strip()
                    for lf in (ch.get("children") or [])[:4]
                    if isinstance(lf, dict) and str(lf.get("label") or "").strip()
                ]
                suffix = f" ({'；'.join(leaf_labels)})" if leaf_labels else ""
                out.append(f"    - {ch_label}{suffix}")
    return out if len(out) > 1 else []


def compose_mindmap_input(
    title: str,
    segments: Iterable[Any],
    *,
    notes: dict | None = None,
    glossary: Iterable[str] | None = None,
    previous_mindmap: dict | None = None,
    max_chars: int = 8000,
) -> str:
    """将整课转写分段、已有笔记与历史导图大纲拼装为导图整理输入（过长时保留开头定调 + 最新尾部）。"""
    rows: list[tuple[float, float, str]] = []
    for seg in segments:
        start_ts, end_ts, text = _seg_fields(seg)
        cleaned = _clean_text(text)
        if cleaned:
            rows.append((start_ts, end_ts, cleaned))

    lines = [f"TITLE: {str(title or '本节课堂').strip() or '本节课堂'}"]
    terms = [str(g).strip() for g in (glossary or ()) if str(g).strip()]
    if terms:
        lines.append("GLOSSARY: " + " | ".join(terms))

    formatted = [f"[{s:.1f}-{e:.1f}] {t}" for s, e, t in rows]
    total_chars = sum(len(item) + 1 for item in formatted)
    lines.append("TRANSCRIPT:")
    if total_chars <= max_chars or len(formatted) <= 8:
        lines.extend(formatted)
    else:
        head_budget = max(400, int(max_chars * 0.25))
        tail_budget = max(800, max_chars - head_budget)
        head_lines: list[str] = []
        used = 0
        head_idx = 0
        for idx, item in enumerate(formatted):
            if used + len(item) + 1 > head_budget and head_lines:
                break
            head_lines.append(item)
            used += len(item) + 1
            head_idx = idx + 1

        tail_lines: list[str] = []
        used_tail = 0
        for item in reversed(formatted[head_idx:]):
            if used_tail + len(item) + 1 > tail_budget and tail_lines:
                break
            tail_lines.append(item)
            used_tail += len(item) + 1
        tail_lines.reverse()

        lines.extend(head_lines)
        if len(head_lines) + len(tail_lines) < len(formatted):
            lines.append("... (中间转写已略去，请优先整合核心定义与最新讲解) ...")
        lines.extend(tail_lines)

    if isinstance(notes, dict):
        note_lines: list[str] = []
        for item in (notes.get("key_points") or [])[:12]:
            if isinstance(item, dict) and item.get("text"):
                note_lines.append(f"- 要点: {item['text']}")
        for item in (notes.get("definitions") or [])[:10]:
            if isinstance(item, dict) and (item.get("term") or item.get("statement")):
                note_lines.append(f"- 定义: {item.get('term', '')}: {item.get('statement', '')}")
        for item in (notes.get("emphasis") or [])[:8]:
            if isinstance(item, dict) and item.get("text"):
                note_lines.append(f"- 强调: {item['text']}")
        for item in (notes.get("todos") or [])[:6]:
            if isinstance(item, dict) and item.get("text"):
                note_lines.append(f"- 待办: {item['text']}")
        if note_lines:
            lines.append("EXISTING_NOTES:")
            lines.extend(note_lines)

    prev_lines = _format_previous_mindmap(previous_mindmap)
    if prev_lines:
        lines.extend(prev_lines)

    return "\n".join(lines)


def _clean_label(value: Any, *, max_len: int = 44) -> str | None:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text or _PUNCT_ONLY_RE.match(text):
        return None
    if len(text) < 2 and not re.search(r"[A-Za-z0-9\u0391-\u03C9]", text):
        return None
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _clamp_span(
    node: dict[str, Any],
    fallback_start: float,
    fallback_end: float,
    min_ts: float,
    max_ts: float,
) -> tuple[float, float]:
    try:
        s = float(node.get("start_ts"))
    except (TypeError, ValueError):
        s = fallback_start
    try:
        e = float(node.get("end_ts"))
    except (TypeError, ValueError):
        e = fallback_end
    s = max(min_ts, min(max_ts, s))
    e = max(min_ts, min(max_ts, e))
    if e < s:
        s, e = e, s
    return round(s, 2), round(e, 2)


def _sanitize_mindmap(
    raw: Any,
    *,
    fallback_title: str,
    min_ts: float,
    max_ts: float,
) -> dict | None:
    if not isinstance(raw, dict):
        return None
    raw_branches = raw.get("branches")
    if not isinstance(raw_branches, list) or not raw_branches:
        return None

    clean_title = _clean_label(raw.get("title"), max_len=24) or _clean_label(fallback_title, max_len=24) or "本节课堂"
    branches: list[dict] = []

    for br in raw_branches[:10]:
        if not isinstance(br, dict):
            continue
        br_label = _clean_label(br.get("label"), max_len=28)
        if not br_label:
            continue
        kind = str(br.get("kind") or "concept").strip().lower()
        if kind not in VALID_KINDS:
            kind = "concept"
        br_summary = _clean_label(br.get("summary"), max_len=72)
        br_s, br_e = _clamp_span(br, min_ts, max_ts, min_ts, max_ts)

        children_l2: list[dict] = []
        raw_children = br.get("children")
        if isinstance(raw_children, list):
            for ch in raw_children[:8]:
                if not isinstance(ch, dict):
                    continue
                ch_label = _clean_label(ch.get("label"), max_len=64)
                if not ch_label:
                    continue
                ch_s, ch_e = _clamp_span(ch, br_s, br_e, min_ts, max_ts)

                leaves_l3: list[dict] = []
                raw_leaves = ch.get("children")
                if isinstance(raw_leaves, list):
                    for lf in raw_leaves[:5]:
                        if not isinstance(lf, dict):
                            continue
                        lf_label = _clean_label(lf.get("label"), max_len=56)
                        if not lf_label:
                            continue
                        lf_s, lf_e = _clamp_span(lf, ch_s, ch_e, min_ts, max_ts)
                        leaves_l3.append({
                            "label": lf_label,
                            "start_ts": lf_s,
                            "end_ts": lf_e,
                        })

                children_l2.append({
                    "label": ch_label,
                    "start_ts": ch_s,
                    "end_ts": ch_e,
                    "children": leaves_l3,
                })

        if not children_l2 and len(raw_branches) > 1:
            # 空分支保留仅在它自身有完整表述时
            if len(br_label) < 6:
                continue

        if children_l2 and (br.get("start_ts") is None or br.get("end_ts") is None):
            br_s = min(c["start_ts"] for c in children_l2)
            br_e = max(c["end_ts"] for c in children_l2)

        branches.append({
            "label": br_label,
            "kind": kind,
            "summary": br_summary,
            "start_ts": br_s,
            "end_ts": br_e,
            "children": children_l2,
        })

    if not branches:
        return None
    return {"title": clean_title, "branches": branches}


def _branch_bigrams(branch: dict[str, Any]) -> set[str]:
    parts: list[str] = [str(branch.get("label") or "")]
    for ch in branch.get("children") or ():
        if not isinstance(ch, dict):
            continue
        parts.append(str(ch.get("label") or ""))
        for lf in ch.get("children") or ():
            if isinstance(lf, dict):
                parts.append(str(lf.get("label") or ""))
    joined = re.sub(r"[\s\W_]+", "", "".join(parts).lower())
    if not joined:
        return set()
    if len(joined) < 2:
        return {joined}
    return {joined[i : i + 2] for i in range(len(joined) - 1)}


def _is_branch_covered(old_br: dict[str, Any], new_branches: list[dict[str, Any]]) -> bool:
    old_s = float(old_br.get("start_ts", 0.0) or 0.0)
    old_e = float(old_br.get("end_ts", old_s) or old_s)
    old_dur = max(0.0, old_e - old_s)
    old_bg = _branch_bigrams(old_br)

    for new_br in new_branches:
        new_s = float(new_br.get("start_ts", 0.0) or 0.0)
        new_e = float(new_br.get("end_ts", new_s) or new_s)
        overlap = min(old_e, new_e) - max(old_s, new_s)
        if old_dur > 5.0 and overlap > 0.0 and (overlap / old_dur) >= 0.35:
            return True
        if old_bg:
            new_bg = _branch_bigrams(new_br)
            if new_bg and (len(old_bg & new_bg) / len(old_bg)) >= 0.35:
                return True
    return False


def _clone_branch(branch: dict[str, Any]) -> dict[str, Any]:
    return {
        "label": branch.get("label", ""),
        "kind": branch.get("kind", "concept"),
        "summary": branch.get("summary"),
        "start_ts": float(branch.get("start_ts", 0.0) or 0.0),
        "end_ts": float(branch.get("end_ts", 0.0) or 0.0),
        "children": [
            {
                "label": ch.get("label", ""),
                "start_ts": float(ch.get("start_ts", 0.0) or 0.0),
                "end_ts": float(ch.get("end_ts", 0.0) or 0.0),
                "children": [
                    {
                        "label": lf.get("label", ""),
                        "start_ts": float(lf.get("start_ts", 0.0) or 0.0),
                        "end_ts": float(lf.get("end_ts", 0.0) or 0.0),
                    }
                    for lf in (ch.get("children") or ())
                    if isinstance(lf, dict)
                ],
            }
            for ch in (branch.get("children") or ())
            if isinstance(ch, dict)
        ],
    }


def _merge_preserved_branches(
    previous_mindmap: dict | None,
    current_mindmap: dict,
    *,
    max_branches: int = 10,
) -> dict:
    """防止增量刷新时大模型遗漏早期已绘分支：未覆盖的旧分支自动保留并按时间序合并。"""
    current_branches = [_clone_branch(br) for br in (current_mindmap.get("branches") or []) if isinstance(br, dict)]
    if not isinstance(previous_mindmap, dict):
        return {"title": current_mindmap["title"], "branches": current_branches[:max_branches]}

    prev_branches = [br for br in (previous_mindmap.get("branches") or []) if isinstance(br, dict)]
    if not prev_branches:
        return {"title": current_mindmap["title"], "branches": current_branches[:max_branches]}

    preserved = [
        _clone_branch(old_br)
        for old_br in prev_branches
        if not _is_branch_covered(old_br, current_branches)
    ]
    room = max(0, max_branches - len(current_branches))
    kept_preserved = preserved[:room]
    merged = kept_preserved + current_branches
    merged.sort(key=lambda br: float(br.get("start_ts", 0.0) or 0.0))
    return {"title": current_mindmap["title"], "branches": merged[:max_branches]}


def generate_mindmap(
    client: OpenAIClient,
    title: str,
    segments: Iterable[Any],
    *,
    notes: dict | None = None,
    glossary: Iterable[str] | None = None,
    previous_mindmap: dict | None = None,
    budget_sec: float = 28.0,
) -> MindmapResult:
    """调用大模型整理整课知识结构，输出逻辑思维导图 JSON。"""
    seg_list = [seg for seg in segments if _clean_text(_seg_fields(seg)[2])]
    if not seg_list:
        return MindmapResult(ok=False, reason="empty", message="尚无有效转写内容，无法生成思维导图。", segment_count=0)

    bounds = [_seg_fields(seg) for seg in seg_list]
    min_ts = min(s for s, _, _ in bounds)
    max_ts = max(e for _, e, _ in bounds)
    if max_ts < min_ts:
        max_ts = min_ts

    user_content = compose_mindmap_input(
        title,
        seg_list,
        notes=notes,
        glossary=glossary,
        previous_mindmap=previous_mindmap,
    )
    deadline = time.monotonic() + max(5.0, float(budget_sec))
    last_reason = "invalid"
    last_msg = "未能整理出有效的思维导图结构，请稍后重试。"

    for _ in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 2.0:
            break
        opts = ChatOptions(
            temperature=0.2,
            max_tokens=2400,
            timeout_sec=min(remaining, 22.0),
            deadline=deadline,
            json_mode=True,
        )
        try:
            raw = client.chat_json(MINDMAP_SYSTEM_PROMPT, user_content, opts)
        except DegradedMode as exc:
            return MindmapResult(ok=False, reason="degraded", message=str(exc), segment_count=len(seg_list))
        except ApiError as exc:
            last_reason = "api_error"
            last_msg = f"模型服务调用失败：{exc.status}"
            continue
        except (ValueError, TypeError):
            last_reason = "invalid"
            last_msg = "模型未返回合法的思维导图 JSON，请重试。"
            continue

        cleaned = _sanitize_mindmap(raw, fallback_title=title, min_ts=min_ts, max_ts=max_ts)
        if cleaned is not None:
            merged = _merge_preserved_branches(previous_mindmap, cleaned)
            return MindmapResult(
                ok=True,
                data=merged,
                reason="ok",
                message=None,
                segment_count=len(seg_list),
            )
        last_reason = "invalid"
        last_msg = "模型输出的思维导图分支为空，请重试。"

    return MindmapResult(ok=False, reason=last_reason, message=last_msg, segment_count=len(seg_list))


POLISH_SYSTEM_PROMPT = """你是一位专门服务听障学生的课堂实时字幕校对助手。你的任务是根据课程题目、专业术语表与相邻上下文，修复远场语音识别中常见的同音错字、学科名词误听与口语卡顿重复，输出通顺、清晰、易读的「纠错展示」字幕。

必须严格遵守以下规则：
1. 【只输出纯 JSON 对象】禁止 Markdown 代码块或任何解释文字。格式固定为：
{"items": [{"seq": 1, "text": "修复后的该段文字"}]}
2. 【结合上下文大胆修错字、绝不臆造新观点】
   - 把远场听糊的学科名词、数学口语、常见同音错字按语义改准确（例如：把明显误听的同音词、英文符号音译如“赛因x/散音/cosine”规范成 sin x / cos x / f(x) / dx 等清晰表达）；
   - 去掉“这个这这这”“那个啊嗯”等无意义口语卡顿词，保留老师原话逻辑；
   - 严禁编造原句完全没有提及的定理、步骤或结论；如果是完全听不出含义的极短杂音碎句，必须保持原样或略微整理，不要瞎猜整段教学内容。
3. 【严格对齐 seq】每个返回的 item 只能使用输入 PENDING 中出现的 seq，并确保 text 非空且长度克制。"""


def polish_segments(
    client: OpenAIClient,
    title: str,
    segments: Iterable[Any],
    *,
    glossary: Iterable[str] | None = None,
    context_before: Iterable[Any] = (),
    budget_sec: float = 18.0,
) -> dict[str, Any]:
    """调用大模型结合上下文与术语表对一批待润色分段做语义顺句修复。"""
    target_rows: list[tuple[int, str]] = []
    raw_by_seq: dict[int, str] = {}
    for seg in segments:
        if isinstance(seg, dict):
            seq = int(seg.get("seq", 0))
            raw_text = _clean_text(seg.get("raw_text") or seg.get("text") or "")
        else:
            seq = int(getattr(seg, "seq", 0))
            raw_text = _clean_text(getattr(seg, "raw_text", None) or getattr(seg, "text", "") or "")
        if seq > 0 and raw_text:
            target_rows.append((seq, raw_text))
            raw_by_seq[seq] = raw_text

    if not target_rows:
        return {"ok": True, "reason": "empty", "updates": {}, "message": None}

    lines = [f"TITLE: {str(title or '本节课堂').strip() or '本节课堂'}"]
    terms = [str(g).strip() for g in (glossary or ()) if str(g).strip()]
    if terms:
        lines.append("GLOSSARY: " + " | ".join(terms))

    ctx_lines: list[str] = []
    for seg in context_before:
        if isinstance(seg, dict):
            c_seq = int(seg.get("seq", 0))
            c_text = _clean_text(seg.get("text") or seg.get("raw_text") or "")
        else:
            c_seq = int(getattr(seg, "seq", 0))
            c_text = _clean_text(getattr(seg, "text", None) or getattr(seg, "raw_text", "") or "")
        if c_seq > 0 and c_text:
            ctx_lines.append(f"#{c_seq}: {c_text}")
    if ctx_lines:
        lines.append("CONTEXT_BEFORE (只读参考，不要改写):")
        lines.extend(ctx_lines)

    lines.append("PENDING (逐条修复):")
    for seq, raw_text in target_rows:
        lines.append(f"#{seq}: {raw_text}")

    deadline = time.monotonic() + max(4.0, float(budget_sec))
    opts = ChatOptions(
        temperature=0.1,
        max_tokens=1600,
        timeout_sec=min(float(budget_sec), 16.0),
        max_retries=1,
        deadline=deadline,
        json_mode=True,
    )
    try:
        resp = client.chat_json(POLISH_SYSTEM_PROMPT, "\n".join(lines), opts)
    except DegradedMode as exc:
        return {"ok": False, "reason": "degraded", "updates": {}, "message": str(exc)}
    except (ApiError, ValueError, TypeError) as exc:
        return {"ok": False, "reason": "api_error", "updates": {}, "message": str(exc)}

    raw_items = resp.get("items") if isinstance(resp, dict) else None
    if not isinstance(raw_items, list):
        return {"ok": False, "reason": "invalid", "updates": {}, "message": "润色返回缺少 items"}

    updates: dict[int, str] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            seq = int(item.get("seq"))
        except (TypeError, ValueError):
            continue
        if seq not in raw_by_seq:
            continue
        orig = raw_by_seq[seq]
        clean_text = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()
        if not clean_text or _PUNCT_ONLY_RE.match(clean_text):
            continue
        max_allowed = max(int(len(orig) * 2.5) + 24, 48)
        if len(clean_text) > max_allowed:
            continue
        if clean_text != orig:
            updates[seq] = clean_text
    return {"ok": True, "reason": "ok", "updates": updates, "message": None}
