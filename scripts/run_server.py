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
SCRIPTS_DIR = ROOT / "scripts"
for _p in (str(ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import net_utils  # noqa: E402
from app.settings import (  # noqa: E402
    apply_user_overrides,
    default_user_config_path,
    load_settings,
    load_user_overrides,
)
from app.web import create_app  # noqa: E402


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="EchoClass 实时课堂 Web 服务")
    parser.add_argument("--profile", default=None, help="dev / local / mixed / dcu（默认读 ECHOCLASS_PROFILE 或 dev）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--lan", action="store_true", help="绑定 0.0.0.0，允许同局域网手机扫码同屏")
    parser.add_argument("--https", action="store_true", help="生成自签 HTTPS 证书（允许手机端开启麦克风）")
    parser.add_argument("--db", default=str(ROOT / "data" / "echoclass.db"), help="SQLite 课程数据库路径")
    parser.add_argument("--web-dir", default=str(ROOT / "web"), help="静态前端目录")
    parser.add_argument("--user-config", default=None, help="用户自定义模型配置 JSON 路径")
    args = parser.parse_args()

    host = "0.0.0.0" if args.lan else args.host
    lan_info = net_utils.build_lan_info(host, args.port, https=args.https)
    ssl_kwargs: dict[str, str] = {}
    if args.https:
        cert_path, key_path = net_utils.ensure_self_signed_cert(ROOT / "data" / "certs")
        ssl_kwargs = {"ssl_certfile": str(cert_path), "ssl_keyfile": str(key_path)}

    user_config_path = Path(args.user_config) if args.user_config else default_user_config_path()
    overrides = load_user_overrides(user_config_path)
    settings = apply_user_overrides(load_settings(args.profile), overrides)
    current_preset = str((overrides or {}).get("preset") or "")
    scheme = "https" if args.https else "http"
    print(f"[echoclass] profile={settings.profile}", flush=True)
    print(f"[echoclass] llm={settings.llm.redacted()}", flush=True)
    print(f"[echoclass] asr={settings.asr.redacted()}", flush=True)
    print(f"[echoclass] web_url={scheme}://127.0.0.1:{args.port}/", flush=True)
    if lan_info.get("lan_enabled"):
        print(f"[echoclass] lan_url={lan_info.get('primary_url', '')}", flush=True)

    app = create_app(
        settings,
        store_path=Path(args.db),
        static_dir=Path(args.web_dir),
        user_config_path=user_config_path,
        current_preset=current_preset,
        lan_info=lan_info,
    )
    uvicorn.run(app, host=host, port=args.port, log_level="info", **ssl_kwargs)


if __name__ == "__main__":
    main()
