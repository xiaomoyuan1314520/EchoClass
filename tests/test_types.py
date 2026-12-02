"""TS 类型交付产物契约：index.d.ts 必须覆盖三份 schema 的 required 字段。

只检查提交产物，不依赖本机 node/npm；环境缺 node 时也能运行。
"""
from __future__ import annotations

import json
import re
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTRACTS = ROOT / "contracts"
SOURCES = {
    "notes.schema.json": "Notes",
    "rag.schema.json": "Rag",
    "cards.schema.json": "Cards",
    "correction.schema.json": "Correction",
}


def _interface_block(text: str, name: str) -> str:
    match = re.search(rf"export interface {name} \{{(.*?)\n\}}", text, re.S)
    assert match, f"index.d.ts 缺少 export interface {name}"
    return match.group(1)


def test_types_contract() -> None:
    target = CONTRACTS / "index.d.ts"
    assert target.exists(), "缺少 contracts/index.d.ts，请先运行 scripts/gen_types.mjs"
    text = target.read_text(encoding="utf-8")

    for schema_name, type_name in SOURCES.items():
        schema = json.loads((CONTRACTS / schema_name).read_text(encoding="utf-8-sig"))
        block = _interface_block(text, type_name)
        for field in schema["required"]:
            pattern = rf"^\s+{re.escape(field)}\??:"
            assert re.search(pattern, block, re.M), f"{type_name} 缺少 required 字段 {field}"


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
