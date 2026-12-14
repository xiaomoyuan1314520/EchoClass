"""EchoClass Windows 桌面启动器：单进程内同时托管本地 FunASR 与课堂工作台。

默认流程：
1. 分配空闲本机回环端口（优先 8000 / 8080，已被占用时自动顺延），避免双终端手动启动；
2. 优先读取 %LOCALAPPDATA%\\EchoClass\\user_settings.json（开发模式读写 data/user_settings.json）；
3. 若首次启动尚未保存用户配置，自动探测本机推理引擎；未检测到时默认选用预设首项并进入“未配 Key 引导”，
   界面打开后自动弹出「模型设置」窗口，贴入 DeepSeek 或任意 OpenAI 兼容 API Key 即可使用；
4. 弹出简洁控制面板窗口（支持一键打开工作台、打开数据目录、优雅退出，并自动打开浏览器）。
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _resource_root() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent


def _executable_dir() -> Path:
    if _is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _resolve_data_dir(custom: str | None) -> Path:
    if custom:
        return Path(custom).resolve()
    if _is_frozen():
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            return Path(local_appdata) / "EchoClass"
        return Path.home() / ".echoclass"
    return Path(__file__).resolve().parent.parent / "data"


def _setup_windowed_stdio(log_path: Path) -> None:
    """PyInstaller --windowed 下 stdout/stderr 为 None，重定向到日志文件避免 uvicorn 崩溃。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = None
    if sys.stdout is None or sys.stderr is None:
        log_handle = log_path.open("a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_handle
        if sys.stderr is None:
            sys.stderr = log_handle
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


RES_ROOT = _resource_root()
SCRIPTS_DIR = RES_ROOT / "scripts"
for _p in (str(RES_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import uvicorn  # noqa: E402

import asr_server  # noqa: E402
from app.client import OpenAIClient  # noqa: E402
from app.settings import (  # noqa: E402
    Endpoint,
    Settings,
    apply_user_overrides,
    load_presets,
    load_settings,
    load_user_overrides,
)
from app.web import create_app  # noqa: E402


def _pick_free_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as fallback:
        fallback.bind(("127.0.0.1", 0))
        return int(fallback.getsockname()[1])


def _wait_http_ok(url: str, timeout_sec: float = 12.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=1.0) as resp:
                if resp.status < 500:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.12)
    return False


def _detect_initial_settings(
    *,
    profile: str | None,
    asr_port: int,
    user_config_path: Path,
) -> tuple[Settings, str, Endpoint, str]:
    base = load_settings(profile or "mixed")
    local_asr = Endpoint(
        base_url=f"http://127.0.0.1:{asr_port}/v1",
        model_name=base.asr.model_name,
        api_key="EMPTY",
        api_key_env=None,
    )
    settings = Settings(profile=base.profile, asr=local_asr, llm=base.llm)

    overrides = load_user_overrides(user_config_path)
    if overrides is not None:
        return (
            apply_user_overrides(settings, overrides),
            str(overrides.get("preset") or ""),
            local_asr,
            str(overrides.get("asr_preset") or ""),
        )

    presets = load_presets()
    local_preset = next((p for p in presets if p.get("local") is True and p.get("base_url")), None)
    if local_preset is not None:
        probe_ep = Endpoint(
            base_url=str(local_preset["base_url"]).rstrip("/"),
            model_name="probe",
            api_key="EMPTY",
            api_key_env=None,
        )
        try:
            models = OpenAIClient(probe_ep, timeout=1.5).list_models(timeout_sec=1.5)
        except Exception:  # noqa: BLE001
            models = []
        if models:
            return (
                Settings(
                    profile=settings.profile,
                    asr=local_asr,
                    llm=Endpoint(
                        base_url=probe_ep.base_url,
                        model_name=models[0],
                        api_key="EMPTY",
                        api_key_env=None,
                    ),
                ),
                str(local_preset.get("id") or ""),
                local_asr,
                "",
            )

    if settings.llm.has_key:
        return settings, "", local_asr, ""

    first_cloud = next(
        (p for p in presets if p.get("local") is not True and p.get("base_url") and p.get("model_name")),
        None,
    )
    if first_cloud is not None:
        return (
            Settings(
                profile=settings.profile,
                asr=local_asr,
                llm=Endpoint(
                    base_url=str(first_cloud["base_url"]).rstrip("/"),
                    model_name=str(first_cloud["model_name"]),
                    api_key="",
                    api_key_env=None,
                ),
            ),
            str(first_cloud.get("id") or ""),
            local_asr,
            "",
        )
    return settings, "", local_asr, ""


def _resolve_bundled_models() -> tuple[str | None, str | None]:
    exe_dir = _executable_dir()
    for root in (exe_dir, RES_ROOT):
        asr_dir = root / "models" / "asr"
        punc_dir = root / "models" / "punc"
        asr_ok = str(asr_dir) if (asr_dir / "model_quant.onnx").exists() else None
        punc_ok = str(punc_dir) if (punc_dir / "model_quant.onnx").exists() else None
        if asr_ok or punc_ok:
            return asr_ok, punc_ok
    return None, None


class _ThreadSafeServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        return


def _start_uvicorn_thread(
    asgi_app,
    *,
    host: str,
    port: int,
    name: str,
) -> tuple[_ThreadSafeServer, threading.Thread]:
    config = uvicorn.Config(
        asgi_app,
        host=host,
        port=port,
        log_level="warning",
        log_config=None,
        access_log=False,
    )
    server = _ThreadSafeServer(config)
    thread = threading.Thread(target=server.run, name=name, daemon=True)
    thread.start()
    return server, thread


def _open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win") and hasattr(os, "startfile"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        webbrowser.open(path.as_uri())


def _run_tk_panel(
    *,
    web_url: str,
    data_dir: Path,
    asr_state: dict[str, str],
    no_browser: bool,
    on_quit,
) -> None:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("EchoClass 桌面控制面板")
    root.geometry("460x260")
    root.resizable(False, False)

    frame = ttk.Frame(root, padding=18)
    frame.pack(fill=tk.BOTH, expand=True)

    ttk.Label(frame, text="EchoClass · 实时课堂语义重构工作台", font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
    ttk.Label(frame, text=f"工作台地址：{web_url}", foreground="#0b5fff").pack(anchor="w", pady=(6, 2))

    asr_var = tk.StringVar(value=f"语音识别：{asr_state['status']}")
    ttk.Label(frame, textvariable=asr_var).pack(anchor="w", pady=2)

    ttk.Label(
        frame,
        text="提示：首次使用可在浏览器右上角「⚙ 模型设置」填写 DeepSeek 等任意 API Key。",
        wraplength=420,
        foreground="#475467",
    ).pack(anchor="w", pady=(6, 12))

    btn_row = ttk.Frame(frame)
    btn_row.pack(fill=tk.X, pady=(6, 0))
    ttk.Button(btn_row, text="打开课堂工作台", command=lambda: webbrowser.open(web_url)).pack(side=tk.LEFT, padx=(0, 8))
    ttk.Button(btn_row, text="打开数据目录", command=lambda: _open_folder(data_dir)).pack(side=tk.LEFT, padx=(0, 8))

    def shutdown_and_close() -> None:
        on_quit()
        root.destroy()

    ttk.Button(btn_row, text="退出 EchoClass", command=shutdown_and_close).pack(side=tk.RIGHT)
    root.protocol("WM_DELETE_WINDOW", shutdown_and_close)

    def poll_status() -> None:
        asr_var.set(f"语音识别：{asr_state['status']}")
        root.after(500, poll_status)

    root.after(400, poll_status)
    if not no_browser:
        root.after(250, lambda: webbrowser.open(web_url))
    root.mainloop()


def main() -> int:
    import multiprocessing

    multiprocessing.freeze_support()

    parser = argparse.ArgumentParser(description="EchoClass Windows 桌面一体化启动器")
    parser.add_argument("--profile", default=None, help="基础配置档（默认 mixed）")
    parser.add_argument("--port", type=int, default=8080, help="Web 工作台优先端口")
    parser.add_argument("--asr-port", type=int, default=8000, help="内置 FunASR 优先端口")
    parser.add_argument("--data-dir", default=None, help="数据与用户配置目录")
    parser.add_argument("--user-config", default=None, help="用户模型配置 JSON 路径")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--headless", action="store_true", help="无窗口模式（用于命令行/冒烟验证）")
    parser.add_argument("--skip-asr", action="store_true", help="跳过内置 FunASR 加载（用于轻量健康检查）")
    args = parser.parse_args()

    data_dir = _resolve_data_dir(args.data_dir)
    _setup_windowed_stdio(data_dir / "echoclass.log")

    user_config_path = Path(args.user_config).resolve() if args.user_config else (data_dir / "user_settings.json")
    asr_port = _pick_free_port(args.asr_port)
    web_port = _pick_free_port(args.port)
    if web_port == asr_port:
        web_port = _pick_free_port(web_port + 1)

    settings, current_preset, local_asr, current_asr_preset = _detect_initial_settings(
        profile=args.profile,
        asr_port=asr_port,
        user_config_path=user_config_path,
    )

    asr_state = {"status": "已跳过（轻量检查模式）" if args.skip_asr else "后台加载中（CPU ONNX）…"}
    servers: list[_ThreadSafeServer] = []
    threads: list[threading.Thread] = []

    if not args.skip_asr:
        asr_srv, asr_th = _start_uvicorn_thread(
            asr_server.app,
            host="127.0.0.1",
            port=asr_port,
            name="echoclass-asr-http",
        )
        servers.append(asr_srv)
        threads.append(asr_th)

        def load_asr_backend() -> None:
            try:
                model_dir, punc_dir = _resolve_bundled_models()
                backend = asr_server.create_backend(
                    backend="funasr",
                    model="paraformer-zh",
                    device="cpu",
                    enable_punc=True,
                    model_dir=model_dir,
                    punc_model_dir=punc_dir,
                )
                asr_server._backend = backend
                asr_state["status"] = "已就绪（FunASR CPU ONNX）"
            except Exception as exc:  # noqa: BLE001
                asr_state["status"] = f"加载失败（{type(exc).__name__}）"
                print(f"[desktop] ASR load failed: {exc}", file=sys.stderr, flush=True)

        threading.Thread(target=load_asr_backend, name="echoclass-asr-loader", daemon=True).start()

    web_host = "127.0.0.1"
    web_dir = RES_ROOT / "web"
    db_path = data_dir / "echoclass.db"
    web_app = create_app(
        settings,
        store_path=db_path,
        static_dir=web_dir,
        user_config_path=user_config_path,
        current_preset=current_preset,
        default_asr=local_asr,
        current_asr_preset=current_asr_preset,
    )
    web_srv, web_th = _start_uvicorn_thread(
        web_app,
        host=web_host,
        port=web_port,
        name="echoclass-web-http",
    )
    servers.append(web_srv)
    threads.append(web_th)

    web_url = f"http://{web_host}:{web_port}/"
    asr_url = f"http://127.0.0.1:{asr_port}/"
    _wait_http_ok(f"{web_url}healthz", timeout_sec=15.0)
    print(f"READY web_url={web_url} asr_url={asr_url}", flush=True)

    def stop_all() -> None:
        for srv in servers:
            srv.should_exit = True
        for th in threads:
            th.join(timeout=3.0)

    if args.headless:
        try:
            while web_th.is_alive():
                time.sleep(0.3)
        except KeyboardInterrupt:
            pass
        finally:
            stop_all()
        return 0

    try:
        _run_tk_panel(
            web_url=web_url,
            data_dir=data_dir,
            asr_state=asr_state,
            no_browser=args.no_browser,
            on_quit=stop_all,
        )
    finally:
        stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
