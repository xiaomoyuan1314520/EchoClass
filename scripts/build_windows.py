"""EchoClass Windows 桌面发行包构建脚本（PyInstaller --onedir）。

用法：
    python scripts/build_windows.py                 # 构建轻量桌面版 dist/EchoClass/EchoClass.exe
    python scripts/build_windows.py --zip           # 额外打成 dist/EchoClass-win64.zip 方便分发
    python scripts/build_windows.py --bundle-models # 额外打包本机缓存的 FunASR ONNX 离线权重
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"
APP_NAME = "EchoClass"

DEFAULT_FUNASR_REPO = "iic--speech_paraformer-large-contextual_asr_nat-zh-cn-16k-common-vocab8404-onnx"
DEFAULT_PUNC_REPO = "damo--punc_ct-transformer_zh-cn-common-vocab272727-onnx"

README_USER_TEXT = """EchoClass 实时课堂语义重构工作台（Windows 桌面版）
==================================================

使用步骤（3 步上手）：
1. 双击本目录中的 EchoClass.exe 启动程序；
2. 程序启动后会自动打开控制面板和浏览器工作台（首次启动如未配置大模型，会自动弹出「AI 模型与 API 设置」）：
   - 云端模式（推荐，效果最好）：选择 DeepSeek / 阿里云百炼 / 智谱 / 硅基流动或自定义 OpenAI 兼容接口，粘贴自己的 API Key，点「测试连接」通过后点「保存并生效」；
   - 本机免费离线模式：如电脑已启动 Ollama，直接点击「检测本机 Ollama」并选用本地模型，无需 API Key。
3. 新建课程（可填写专业课术语表提升识别率），点击「开始上课（麦克风）」或「导入 WAV 试跑」即可查看左侧转写字幕、中间核心要点总结与右侧实时生长思维导图。

手机扫码实时同屏（电脑主机 + 手机查看）：
- 确保手机与电脑连在同一 Wi-Fi 或个人热点下；
- 控制面板和工作台右上角「📱 手机同屏」会生成局域网二维码，手机扫码即可在竖屏三页签下实时同步看字幕、核心要点精讲与动态思维导图；
- 手机浏览器支持点击「添加到主屏幕」以全屏应用形式打开；如无法打开，请检查 Windows 防火墙是否放行 EchoClass。

数据与配置存放位置：
- %LOCALAPPDATA%\\EchoClass\\echoclass.db       （课堂历史记录与笔记）
- %LOCALAPPDATA%\\EchoClass\\user_settings.json （你填写的模型地址与 API Key，仅存本机）
- %LOCALAPPDATA%\\EchoClass\\echoclass.log      （运行日志）
"""


def _copy_cached_funasr_models(target_models_dir: Path) -> None:
    ms_models = Path.home() / ".cache" / "modelscope" / "models"
    asr_src = ms_models / DEFAULT_FUNASR_REPO / "snapshots" / "master"
    punc_src = ms_models / DEFAULT_PUNC_REPO / "snapshots" / "master"
    if not (asr_src / "model_quant.onnx").exists() or not (punc_src / "model_quant.onnx").exists():
        raise FileNotFoundError(
            "未在本机 ModelScope 缓存找到完整 FunASR / CT-Transformer ONNX 模型，请先跑一次本地 ASR 或去掉 --bundle-models。"
        )
    asr_dst = target_models_dir / "asr"
    punc_dst = target_models_dir / "punc"
    shutil.copytree(asr_src, asr_dst, dirs_exist_ok=True)
    shutil.copytree(punc_src, punc_dst, dirs_exist_ok=True)
    # 避免 model_eb.onnx 与 model_eb_quant.onnx 重复占用空间（保留 model_eb_quant.onnx 与 config）
    eb_dup = asr_dst / "model_eb.onnx"
    eb_quant = asr_dst / "model_eb_quant.onnx"
    if eb_dup.exists() and eb_quant.exists():
        eb_dup.unlink()


def build_package(*, bundle_models: bool = False, create_zip: bool = False) -> Path:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    sep = os.pathsep
    entry = ROOT / "scripts" / "desktop_app.py"
    if not entry.exists():
        raise FileNotFoundError(f"找不到桌面入口: {entry}")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        APP_NAME,
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(BUILD_DIR),
        "--specpath",
        str(BUILD_DIR),
        "--paths",
        str(ROOT),
        "--paths",
        str(ROOT / "scripts"),
    ]

    for folder in ("prompts", "config", "contracts", "web"):
        cmd.extend(["--add-data", f"{ROOT / folder}{sep}{folder}"])

    for pkg in ("jieba", "pypinyin", "genanki", "jsonschema", "jsonschema_specifications", "referencing", "librosa", "lazy_loader"):
        cmd.extend(["--collect-data", pkg])

    for pkg in ("funasr_onnx", "onnxruntime", "kaldi_native_fbank"):
        cmd.extend(["--collect-all", pkg])

    excluded = (
        "torch",
        "torchaudio",
        "torchvision",
        "faster_whisper",
        "ctranslate2",
        "av",
        "matplotlib",
        "sklearn",
        "pytest",
        "IPython",
        "jupyter",
    )
    for mod in excluded:
        cmd.extend(["--exclude-module", mod])

    hidden = [
        "asr_server",
        "net_utils",
        "segno",
        "modelscope.hub.snapshot_download",
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
        "websockets",
    ]
    for mod in hidden:
        cmd.extend(["--hidden-import", mod])

    cmd.append(str(entry))

    print("[build] running PyInstaller...", flush=True)
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    app_dir = DIST_DIR / APP_NAME
    (app_dir / "使用说明.txt").write_text(README_USER_TEXT, encoding="utf-8")

    if bundle_models:
        print("[build] bundling cached FunASR ONNX weights...", flush=True)
        _copy_cached_funasr_models(app_dir / "models")

    if create_zip:
        zip_base = DIST_DIR / f"{APP_NAME}-win64"
        zip_file = Path(shutil.make_archive(str(zip_base), "zip", root_dir=str(DIST_DIR), base_dir=APP_NAME))
        print(f"[build] zip created: {zip_file}", flush=True)

    exe_path = app_dir / f"{APP_NAME}.exe"
    print(f"[build] done: {exe_path}", flush=True)
    return exe_path


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 EchoClass Windows 桌面应用发行包")
    parser.add_argument("--bundle-models", action="store_true", help="将本机缓存的 FunASR ONNX 模型一并打入发行目录")
    parser.add_argument("--zip", action="store_true", help="在 dist/ 生成可直接分发的 EchoClass-win64.zip")
    args = parser.parse_args()
    build_package(bundle_models=args.bundle_models, create_zip=args.zip)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
