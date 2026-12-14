"""配置装载：dev / dcu 两套 profile 只换配置，不动业务代码。

约定：
- 业务代码只依赖 Settings / Endpoint 结构体，不出现任何具体地址；
- api_key 允许缺省（缺省时 client 走降级路径，不抛异常崩溃）；
- dev 用 DASHSCOPE_API_KEY 环境变量，dcu 用字面量 "EMPTY"。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


def resource_root() -> Path:
    """定位只读资源根目录（兼容源码运行与 PyInstaller 解包目录）。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent


CONFIG_DIR = resource_root() / "config"
PROFILES = ("dev", "local", "mixed", "dcu")


def default_user_config_path() -> Path:
    """定位可写的用户模型配置覆盖文件。"""
    override = os.environ.get("ECHOCLASS_USER_CONFIG", "").strip()
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            return Path(local_appdata) / "EchoClass" / "user_settings.json"
        return Path.home() / ".echoclass" / "user_settings.json"
    return Path(__file__).resolve().parent.parent / "data" / "user_settings.json"


class ConfigError(RuntimeError):
    """配置缺失或结构非法。"""


@dataclass(frozen=True)
class Endpoint:
    base_url: str
    model_name: str
    api_key: str
    api_key_env: str | None

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    def redacted(self) -> str:
        key = "***" if self.api_key else "<missing>"
        return f"{self.base_url} model={self.model_name} key={key}"


@dataclass(frozen=True)
class Settings:
    profile: str
    asr: Endpoint
    llm: Endpoint


def _resolve_key(raw: dict) -> tuple[str, str | None]:
    """返回 (api_key, api_key_env)。环境变量优先，其次字面量，最后空串。"""
    env_name = raw.get("api_key_env")
    if env_name:
        value = os.environ.get(env_name, "")
        if value:
            return value, env_name
        literal = raw.get("api_key")
        if literal:
            return str(literal), env_name
        return "", env_name
    if raw.get("api_key"):
        return str(raw["api_key"]), None
    return "", None


def _endpoint(raw: dict, kind: str) -> Endpoint:
    if not isinstance(raw, dict):
        raise ConfigError(f"配置缺少 {kind} 段")
    base_url = str(raw.get("base_url") or "").strip()
    model_name = str(raw.get("model_name") or "").strip()
    if not base_url:
        raise ConfigError(f"{kind}.base_url 为空，无法建立连接")
    if not model_name:
        raise ConfigError(f"{kind}.model_name 为空，禁止在业务代码里硬编码模型名")
    api_key, api_key_env = _resolve_key(raw)
    return Endpoint(base_url=base_url.rstrip("/"), model_name=model_name,
                    api_key=api_key, api_key_env=api_key_env)


def load_settings(profile: str | None = None, path: str | Path | None = None) -> Settings:
    """按 profile 或显式路径装载配置。profile 可用 ECHOCLASS_PROFILE 覆盖。"""
    profile = profile or os.environ.get("ECHOCLASS_PROFILE") or "dev"
    if path is None:
        if profile not in PROFILES:
            raise ConfigError(f"未知 profile: {profile}，可选 {PROFILES}")
        path = CONFIG_DIR / f"{profile}.json"
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"配置文件不存在: {path}")
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    return Settings(
        profile=str(raw.get("profile") or profile),
        asr=_endpoint(raw.get("asr", {}), "asr"),
        llm=_endpoint(raw.get("llm", {}), "llm"),
    )


def load_presets() -> list[dict]:
    """加载外置模型厂商预设（地址与模型名仅存于 config/presets.json）。"""
    path = CONFIG_DIR / "presets.json"
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    presets = raw.get("presets")
    return list(presets) if isinstance(presets, list) else []


def load_asr_presets() -> list[dict]:
    """加载外置语音识别（ASR）引擎预设。"""
    path = CONFIG_DIR / "presets.json"
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    presets = raw.get("asr_presets")
    return list(presets) if isinstance(presets, list) else []


def mask_api_key(key: str) -> str:
    """对界面展示的凭据做不可逆脱敏。"""
    clean = str(key or "").strip()
    if not clean:
        return ""
    if clean == "EMPTY":
        return "EMPTY"
    if len(clean) <= 8:
        return "****"
    return f"{clean[:4]}...{clean[-4:]}"


def load_user_overrides(path: str | Path) -> dict | None:
    """读取用户保存的模型覆盖配置；不存在或损坏时返回 None。"""
    target = Path(path)
    if not target.exists():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def save_user_overrides(path: str | Path, data: dict) -> Path:
    """原子写入用户模型配置覆盖文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload_text = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".user_settings_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload_text)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def apply_user_overrides(settings: Settings, overrides: dict | None) -> Settings:
    """将 user_settings.json 内的 llm / asr 端点覆盖应用到 Settings。"""
    if not isinstance(overrides, dict):
        return settings

    next_llm = settings.llm
    llm_raw = overrides.get("llm")
    if isinstance(llm_raw, dict):
        base_url = str(llm_raw.get("base_url") or "").strip().rstrip("/")
        model_name = str(llm_raw.get("model_name") or "").strip()
        if base_url and model_name:
            next_llm = Endpoint(
                base_url=base_url,
                model_name=model_name,
                api_key=str(llm_raw.get("api_key") or "").strip(),
                api_key_env=None,
            )

    next_asr = settings.asr
    asr_preset_id = str(overrides.get("asr_preset") or "").strip()
    local_asr_ids = {
        str(p.get("id") or "").strip()
        for p in load_asr_presets()
        if p.get("local") is True and str(p.get("id") or "").strip()
    }
    asr_raw = overrides.get("asr")
    if asr_preset_id not in local_asr_ids and isinstance(asr_raw, dict):
        asr_url = str(asr_raw.get("base_url") or "").strip().rstrip("/")
        asr_model = str(asr_raw.get("model_name") or "").strip()
        if asr_url and asr_model:
            next_asr = Endpoint(
                base_url=asr_url,
                model_name=asr_model,
                api_key=str(asr_raw.get("api_key") or "").strip(),
                api_key_env=None,
            )

    return Settings(
        profile=settings.profile,
        asr=next_asr,
        llm=next_llm,
    )
