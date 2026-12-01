"""校验 contracts/*.json 与 prompts/*.md 中的 schema 逐字一致。

运行： python tests/test_schemas.py
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import extract_schemas  # noqa: E402


def test_schemas_match_prompts() -> None:
    for prompt_name, schema_name in extract_schemas.SOURCES.items():
        prompt_text = (extract_schemas.PROMPT_DIR / prompt_name).read_text(encoding="utf-8-sig")
        expected = extract_schemas.extract_schema(prompt_text)
        actual_path = extract_schemas.CONTRACT_DIR / schema_name
        assert actual_path.exists(), f"缺少 {actual_path}，请先运行 python scripts/extract_schemas.py"
        actual = actual_path.read_text(encoding="utf-8-sig")
        assert actual == expected, f"{schema_name} 与提示词中的 schema 不一致"
        assert json.loads(actual).get("$schema") == extract_schemas.DRAFT7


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
