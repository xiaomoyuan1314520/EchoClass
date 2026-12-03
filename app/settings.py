"""配置装载：dev / dcu 两套 profile 只换配置，不动业务代码。

约定：
- 业务代码只依赖 Settings / Endpoint 结构体，不出现任何具体地址；
- api_key 允许缺省（缺省时 client 走降级路径，不抛异常崩溃）；
- dev 用 DASHSCOPE_API_KEY 环境变量，dcu 用字面量 "EMPTY"。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
PROFILES = ("dev", "local", "mixed", "dcu")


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
