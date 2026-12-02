"""从 prompts/*.md 抽取 draft-07 JSON Schema 到 contracts/*.json。

prompts 只读；本脚本只读取提示词并覆盖生成 contracts/ 下的 schema 文件。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROMPT_DIR = ROOT / "prompts"
CONTRACT_DIR = ROOT / "contracts"
DRAFT7 = "http://json-schema.org/draft-07/schema#"

SOURCES = {
    "01-realtime-semantic-recon.md": "notes.schema.json",
    "02-post-class-rag.md": "rag.schema.json",
    "03-review-cards.md": "cards.schema.json",
    "04-asr-correction.md": "correction.schema.json",
}
FENCE_RE = re.compile(r"```json\s*\n(.*?)\n```", re.S)


class ExtractionError(RuntimeError):
    pass


def _balanced_objects(text: str) -> list[str]:
    objects: list[str] = []
    start: int | None = None
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                objects.append(text[start:index + 1])
                start = None
    return objects


def extract_schema(text: str) -> str:
    """恰好返回一个 draft-07 schema 原文；0 个或多个都报错。"""
    fenced = [block.strip() for block in FENCE_RE.findall(text)]
    candidates = fenced or _balanced_objects(text)
    schemas = []
    for raw in candidates:
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("$schema") == DRAFT7:
            schemas.append(raw)
    if len(schemas) != 1:
        raise ExtractionError(f"期望 1 个 draft-07 schema 块，实际 {len(schemas)} 个")
    return schemas[0]


def main() -> int:
    CONTRACT_DIR.mkdir(parents=True, exist_ok=True)
    for prompt_name, schema_name in SOURCES.items():
        text = (PROMPT_DIR / prompt_name).read_text(encoding="utf-8-sig")
        schema = extract_schema(text)
        (CONTRACT_DIR / schema_name).write_text(schema, encoding="utf-8")
        print(f"{prompt_name} -> contracts/{schema_name}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ExtractionError as exc:
        print(f"schema 抽取失败: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
