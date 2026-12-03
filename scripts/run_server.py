"""启动 EchoClass 完整 Web 后端与前端工作台入口。

前置（使用 local / mixed / dcu 档时先另开终端启动 FunASR 服务）：
    python scripts/asr_server.py --backend funasr --port 8000

启动 Web 服务：
    python scripts/run_server.py --profile local --port 8080
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.settings import load_settings  # noqa: E402
from app.web import create_app  # noqa: E402


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="EchoClass 实时课堂 Web 服务")
    parser.add_argument("--profile", default=None, help="dev / local / mixed / dcu（默认读 ECHOCLASS_PROFILE 或 dev）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default=str(ROOT / "data" / "echoclass.db"), help="SQLite 课程数据库路径")
    parser.add_argument("--web-dir", default=str(ROOT / "web"), help="静态前端目录")
    args = parser.parse_args()

    settings = load_settings(args.profile)
    print(f"[echoclass] profile={settings.profile}", flush=True)
    print(f"[echoclass] llm={settings.llm.redacted()}", flush=True)
    print(f"[echoclass] asr={settings.asr.redacted()}", flush=True)
    print(f"[echoclass] web_url=http://{args.host}:{args.port}/", flush=True)

    app = create_app(settings, store_path=Path(args.db), static_dir=Path(args.web_dir))
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
