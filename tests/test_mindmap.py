"""整课 AI 逻辑思维导图单元测试（纯单测，不依赖外部模型）。

运行： python tests/test_mindmap.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.client import ApiError, DegradedMode  # noqa: E402
from app.mindmap import (  # noqa: E402
    _sanitize_mindmap,
    compose_mindmap_input,
    generate_mindmap,
)
from app.prompts import FORBIDDEN_LITERALS  # noqa: E402


def test_compose_mindmap_input_truncates_middle_when_over_budget() -> None:
    segs = [
        {"start_ts": i * 5.0, "end_ts": (i + 1) * 5.0, "text": f"第{i:02d}段讲解微积分定理与连续条件。" + "推导" * 20}
        for i in range(18)
    ]
    notes = {
        "key_points": [{"text": "单调性由导数符号决定"}],
        "definitions": [{"term": "凹弧", "statement": "中点函数值小于端点平均值"}],
    }
    raw = compose_mindmap_input("高数导数应用", segs, notes=notes, glossary=["可导", "凹凸性"], max_chars=900)
    assert "TITLE: 高数导数应用" in raw
    assert "GLOSSARY: 可导 | 凹凸性" in raw
    assert "第00段讲解微积分定理" in raw
    assert "第17段讲解微积分定理" in raw
    assert "中间转写已略去" in raw
    assert "EXISTING_NOTES:" in raw and "单调性由导数符号决定" in raw


def test_sanitize_mindmap_cleans_invalid_nodes_and_clamps_timestamps() -> None:
    assert _sanitize_mindmap({"title": "t", "branches": []}, fallback_title="默认", min_ts=0.0, max_ts=10.0) is None
    raw = {
        "title": "   ",
        "branches": [
            {
                "label": "定理一：单调性判定",
                "kind": "unknown_kind",
                "summary": "若闭区间连续开区间可导且导数非负仅有限点为零则函数在闭区间单调递增。" * 3,
                "start_ts": -5.0,
                "end_ts": 999.0,
                "children": [
                    {
                        "label": "。",
                        "start_ts": 1.0,
                        "end_ts": 2.0,
                    },
                    {
                        "label": "若一阶导数非负且仅在有限点为零，则函数在闭区间上单调递增且成立条件明确。" * 2,
                        "start_ts": 20.0,
                        "end_ts": 5.0,
                        "children": [{"label": "仅有限点处等号成立", "start_ts": 10.0, "end_ts": 12.0}],
                    },
                ],
            }
        ],
    }
    cleaned = _sanitize_mindmap(raw, fallback_title="高数课程", min_ts=0.0, max_ts=42.4)
    assert cleaned is not None
    assert cleaned["title"] == "高数课程"
    br = cleaned["branches"][0]
    assert br["kind"] == "concept"
    assert br["summary"] is not None and br["summary"].endswith("…") and len(br["summary"]) == 72
    assert br["start_ts"] == 0.0 and br["end_ts"] == 42.4
    assert len(br["children"]) == 1
    ch = br["children"][0]
    assert ch["label"].endswith("…") and len(ch["label"]) == 64
    assert ch["start_ts"] == 5.0 and ch["end_ts"] == 20.0
    assert ch["children"][0]["label"] == "仅有限点处等号成立"


def test_generate_mindmap_degrades_without_key_and_retries_once() -> None:
    segs = [
        {"start_ts": 0.0, "end_ts": 6.0, "text": "设函数在闭区间上连续且开区间内可导。"},
        {"start_ts": 6.0, "end_ts": 12.0, "text": "若导数大于等于零则单调递增。"},
    ]

    class _DegradedClient:
        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            raise DegradedMode("缺少 DASHSCOPE_API_KEY")

    res_empty = generate_mindmap(_DegradedClient(), "高数", [])
    assert res_empty.ok is False and res_empty.reason == "empty"

    res_deg = generate_mindmap(_DegradedClient(), "高数", segs)
    assert res_deg.ok is False and res_deg.reason == "degraded"
    assert "DASHSCOPE_API_KEY" in (res_deg.message or "")

    class _RetryClient:
        def __init__(self) -> None:
            self.calls = 0

        def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
            self.calls += 1
            if self.calls == 1:
                raise ApiError(502, "upstream busy")
            return {
                "title": "函数单调性判定",
                "branches": [
                    {
                        "label": "定理一：单调性与导数符号",
                        "kind": "theorem",
                        "start_ts": 0.0,
                        "end_ts": 12.0,
                        "children": [
                            {
                                "label": "导数非负且仅有限点为零则单调递增",
                                "start_ts": 6.0,
                                "end_ts": 12.0,
                            }
                        ],
                    }
                ],
            }

    cli = _RetryClient()
    res_ok = generate_mindmap(cli, "高数", segs)
    assert res_ok.ok is True and res_ok.segment_count == 2 and cli.calls == 2
    assert res_ok.data["branches"][0]["label"] == "定理一：单调性与导数符号"


def test_mindmap_module_has_no_forbidden_literals() -> None:
    text = (ROOT / "app" / "mindmap.py").read_text(encoding="utf-8")
    for literal in FORBIDDEN_LITERALS:
        assert literal not in text, f"app/mindmap.py 不应出现硬编码字面量 {literal!r}"
    assert "import openai" not in text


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
