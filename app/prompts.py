"""提示词装载与"可迁移性"守卫。

守卫目的：交付阶段只改配置不改代码，所以提示词里一旦出现具体服务地址或厂商名，
说明调用参数被硬编码进了提示词，必须在 CI 阶段拦下来。
"""
from __future__ import annotations

import sys
from pathlib import Path

_BASE_DIR = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent.parent)
PROMPT_DIR = _BASE_DIR / "prompts"

PROMPT_FILES = {
    "recon": "01-realtime-semantic-recon.md",
    "rag": "02-post-class-rag.md",
    "cards": "03-review-cards.md",
    "correction": "04-asr-correction.md",
}

FORBIDDEN_LITERALS = ("dashscope", "127.0.0.1", "localhost", "api_key=", "api-key=", "vllm.ai")


class PromptPortabilityError(RuntimeError):
    pass


def load_prompt(name: str) -> str:
    if name not in PROMPT_FILES:
        raise KeyError(f"未知提示词: {name}，可选 {list(PROMPT_FILES)}")
    path = PROMPT_DIR / PROMPT_FILES[name]
    return path.read_text(encoding="utf-8").strip()


def assert_portable(text: str, name: str = "<prompt>") -> None:
    lowered = text.lower()
    hits = [word for word in FORBIDDEN_LITERALS if word.lower() in lowered]
    if hits:
        raise PromptPortabilityError(f"提示词 {name} 含硬编码服务信息: {hits}")
