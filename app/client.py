"""模型调用层：唯一允许知道 base_url / api_key / model_name 的地方。

业务代码只调 LLMClient.chat_json(...) 与 ASRClient.transcribe_chunk(...)，
拿到的已经是校验过的 dict / 文本；地址与凭据全部来自 Settings。
底层统一使用 openai 官方 SDK，但对外接口保持不变。
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    OpenAI,
)

from .settings import Endpoint

DEGRADED_LLM = "语义重构服务暂不可用（未配置访问凭据），已切换为纯字幕模式，笔记与复习功能稍后恢复。"
DEGRADED_ASR = "语音识别服务暂不可用（未配置访问凭据），已暂停转写。"


class DegradedMode(RuntimeError):
    """凭据缺失，走降级提示而不是崩溃。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.user_message = message


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:400]}")
        self.status = status
        self.body = body


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.S)


def extract_json(text: str) -> dict:
    """把模型输出收敛成 dict：剥围栏、取首尾花括号、解析。

    异常信息仅暴露文本长度与出错位置，不携带模型输出原文。
    """
    raw = text or ""
    cleaned = _FENCE.sub("", raw).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError(f"输出中找不到 JSON 对象 (len={len(raw)}, start={start}, end={end})")
    try:
        return json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"JSON 解析失败 (len={len(raw)}, pos={exc.pos}, line={exc.lineno}, col={exc.colno})"
        ) from None


@dataclass
class ChatOptions:
    temperature: float = 0.2
    max_tokens: int = 1200
    max_retries: int = 2
    json_mode: bool = True
    timeout_sec: float | None = None
    deadline: float | None = None
    cancel_event: threading.Event | None = None


def _map_sdk_error(exc: APIError) -> ApiError:
    if isinstance(exc, APIStatusError):
        body = "" if exc.body is None else str(exc.body)
        return ApiError(exc.status_code, body)
    if isinstance(exc, (APIConnectionError, APITimeoutError)):
        return ApiError(0, str(exc))
    return ApiError(0, str(exc))


class OpenAIClient:
    """OpenAI 兼容协议调用层，底层使用官方 SDK。"""

    def __init__(self, endpoint: Endpoint, timeout: float = 20.0):
        self._lock = threading.RLock()
        self.timeout = timeout
        self.endpoint = endpoint
        self._sdk = self._build_sdk(endpoint)

    def _build_sdk(self, endpoint: Endpoint) -> OpenAI:
        return OpenAI(
            base_url=endpoint.base_url,
            api_key=endpoint.api_key or "EMPTY",
            timeout=self.timeout,
            max_retries=0,
        )

    def reconfigure(self, endpoint: Endpoint) -> None:
        """热更新当前客户端使用的端点与凭据（线程安全）。"""
        new_sdk = self._build_sdk(endpoint)
        with self._lock:
            self.endpoint = endpoint
            self._sdk = new_sdk

    def _snapshot(self) -> tuple[Endpoint, OpenAI]:
        with self._lock:
            return self.endpoint, self._sdk

    def _require_key(self, degraded_message: str) -> None:
        endpoint, _ = self._snapshot()
        if not endpoint.has_key:
            env_hint = f"（请配置环境变量 {endpoint.api_key_env}）" if endpoint.api_key_env else ""
            raise DegradedMode(f"{degraded_message}{env_hint}")

    def _effective_timeout(self, opts: ChatOptions) -> float | None:
        if opts.cancel_event is not None and opts.cancel_event.is_set():
            raise ApiError(0, "调用已取消")
        timeout = opts.timeout_sec
        if opts.deadline is None:
            return timeout
        remaining = opts.deadline - time.monotonic()
        if remaining <= 0:
            raise ApiError(0, "调用总预算已耗尽")
        cap = self.timeout if timeout is None else timeout
        return min(cap, remaining)

    # ---- 文本 / JSON ----------------------------------------------
    def _call_chat(self, base_sdk, sdk, payload: dict[str, Any], opts: ChatOptions):
        """发起请求；服务端不认识 response_format 时剔除该参数降级重发一次。

        vLLM / Ollama / 各家网关对 json_object 的支持不一致，现场不该为此改配置再重启。
        """
        try:
            return sdk.chat.completions.create(**payload)
        except APIStatusError as exc:
            if "response_format" in payload and exc.status_code in (400, 404, 422):
                retry_timeout = self._effective_timeout(opts)
                retry_sdk = base_sdk.with_options(timeout=retry_timeout) if retry_timeout is not None else sdk
                retry_payload = dict(payload)
                retry_payload.pop("response_format", None)
                print(
                    f"[client] 服务端不支持 response_format（HTTP {exc.status_code}），"
                    "已剔除该参数重发，本次仅靠提示词约束 JSON 输出。",
                    file=sys.stderr,
                )
                try:
                    return retry_sdk.chat.completions.create(**retry_payload)
                except APIError as retry_exc:
                    raise _map_sdk_error(retry_exc) from retry_exc
            raise _map_sdk_error(exc) from exc
        except APIError as exc:
            raise _map_sdk_error(exc) from exc

    def chat(self, messages: list[dict], opts: ChatOptions | None = None) -> str:
        opts = opts or ChatOptions()
        self._require_key(DEGRADED_LLM)
        endpoint, base_sdk = self._snapshot()
        effective_timeout = self._effective_timeout(opts)
        payload: dict[str, Any] = {
            "model": endpoint.model_name,
            "messages": messages,
            "temperature": opts.temperature,
            "max_tokens": opts.max_tokens,
        }
        if opts.json_mode:
            payload["response_format"] = {"type": "json_object"}
        sdk = base_sdk
        if effective_timeout is not None:
            sdk = base_sdk.with_options(timeout=effective_timeout)
        response = self._call_chat(base_sdk, sdk, payload, opts)
        try:
            return response.choices[0].message.content or ""
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise ApiError(0, f"响应结构异常 (type={type(response).__name__})") from exc

    def list_models(self, timeout_sec: float = 4.0) -> list[str]:
        """枚举当前 OpenAI 兼容服务端可用模型列表（用于探测本机推理引擎）。"""
        _, base_sdk = self._snapshot()
        try:
            resp = base_sdk.with_options(timeout=timeout_sec).models.list()
        except APIError as exc:
            raise _map_sdk_error(exc) from exc
        items = getattr(resp, "data", None) or []
        return [str(item.id) for item in items if getattr(item, "id", None)]

    def probe_connection(self, timeout_sec: float = 10.0) -> dict[str, Any]:
        """发送最小对话请求验证模型端点与凭据连通性。"""
        self._require_key(DEGRADED_LLM)
        endpoint, _ = self._snapshot()
        t0 = time.monotonic()
        self.chat(
            [{"role": "user", "content": "hi"}],
            ChatOptions(max_tokens=4, timeout_sec=timeout_sec, max_retries=0, json_mode=False),
        )
        return {
            "ok": True,
            "latency_ms": max(0, int((time.monotonic() - t0) * 1000)),
            "model": endpoint.model_name,
        }

    def chat_json(self, system_prompt: str, user_content: str,
                  opts: ChatOptions | None = None) -> dict:
        """返回已解析的 JSON；解析失败时在共享 deadline 内重试。"""
        opts = opts or ChatOptions()
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        last_error: Exception | None = None
        for attempt in range(opts.max_retries + 1):
            if attempt > 0:
                self._effective_timeout(opts)
            text = self.chat(messages, opts)
            try:
                return extract_json(text)
            except (ValueError, json.JSONDecodeError) as exc:
                last_error = exc
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                    {"role": "assistant", "content": text},
                    {"role": "user", "content": "上一条输出不是合法 JSON，或缺少必填字段。请只重新输出一个纯 JSON 对象，不要任何解释与代码围栏。"},
                ]
        raise ApiError(0, f"模型连续返回非 JSON 输出: {last_error}")

    # ---- 语音识别 --------------------------------------------------
    def transcribe_chunk(self, wav_path: str | Path, language: str = "zh",
                         prompt: str | None = None) -> str:
        """单块音频转写（官方 SDK /audio/transcriptions）。"""
        self._require_key(DEGRADED_ASR)
        endpoint, sdk = self._snapshot()
        wav_path = Path(wav_path)
        kwargs: dict[str, Any] = {
            "model": endpoint.model_name,
            "language": language,
        }
        clean_prompt = (prompt or "").strip()
        if clean_prompt:
            kwargs["prompt"] = clean_prompt
        try:
            with wav_path.open("rb") as handle:
                kwargs["file"] = handle
                response = sdk.audio.transcriptions.create(**kwargs)
        except APIError as exc:
            raise _map_sdk_error(exc) from exc
        try:
            return str(response.text or "")
        except AttributeError as exc:
            raise ApiError(0, f"响应结构异常 (type={type(response).__name__})") from exc


def build_clients(endpoint_llm: Endpoint, endpoint_asr: Endpoint,
                  timeout: float = 20.0) -> tuple[OpenAIClient, OpenAIClient]:
    """返回 (llm_client, asr_client)。两者共用同一套接口，只换 endpoint。"""
    return OpenAIClient(endpoint_llm, timeout), OpenAIClient(endpoint_asr, timeout)


def safe_call(fn, *args, fallback: str = "", **kwargs) -> str:
    """业务层的降级包装：凭据缺失或接口异常时返回可展示的提示文案。"""
    try:
        return fn(*args, **kwargs)
    except DegradedMode as exc:
        return exc.user_message
    except ApiError:
        return fallback or "模型服务暂时不可用，请稍后重试。"
