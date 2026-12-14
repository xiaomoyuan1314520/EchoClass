"""EchoClass FastAPI + WebSocket 实时课堂与课后服务网关。

严格保持业务边界：只组装 Settings / Service / LessonStore / pipeline / anki，
不包含模型地址、凭据字面量或 HTTP 客户端实现。
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST
from pydantic import BaseModel, Field

from . import anki, pipeline
from . import mindmap as mindmap_mod
from .audio_source import AudioSource, VadConfig
from .client import ApiError, ChatOptions, DegradedMode, OpenAIClient, build_clients
from .metrics import MetricsRecorder
from .scheduler import WINDOW_CHAR_BUDGET, WINDOW_SECONDS
from .settings import (
    Endpoint,
    Settings,
    load_asr_presets,
    load_presets,
    mask_api_key,
    save_user_overrides,
)
from .store import LessonStore


class CreateLessonRequest(BaseModel):
    title: str = Field(default="实时课堂", max_length=80)
    glossary: list[str] | str = Field(default_factory=list)
    enable_correction: bool = True


class AskQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)


class UpdateSettingsRequest(BaseModel):
    preset: str = Field(default="", max_length=64)
    base_url: str = Field(min_length=1, max_length=300)
    model_name: str = Field(min_length=1, max_length=120)
    api_key: str | None = Field(default=None, max_length=300)
    keep_existing_key: bool = True
    asr_preset: str | None = Field(default=None, max_length=64)
    asr_base_url: str | None = Field(default=None, max_length=300)
    asr_model_name: str | None = Field(default=None, max_length=120)
    asr_api_key: str | None = Field(default=None, max_length=300)
    asr_keep_existing_key: bool = True


class TestSettingsRequest(BaseModel):
    preset: str = Field(default="", max_length=64)
    base_url: str = Field(min_length=1, max_length=300)
    model_name: str = Field(min_length=1, max_length=120)
    api_key: str | None = Field(default=None, max_length=300)
    keep_existing_key: bool = True


class DetectLocalRequest(BaseModel):
    base_url: str | None = Field(default=None, max_length=300)


class SuggestGlossaryRequest(BaseModel):
    title: str = Field(min_length=1, max_length=80)


def parse_glossary(raw: list[str] | str | None) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        tokens = (
            raw.replace("\r", "\n")
            .replace("|", "\n")
            .replace("，", "\n")
            .replace(",", "\n")
            .splitlines()
        )
    else:
        tokens = [str(item) for item in raw]
    seen: set[str] = set()
    result: list[str] = []
    for item in tokens:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result


def _endpoint_key_hint(label: str, endpoint: Endpoint) -> str | None:
    if endpoint.has_key:
        return None
    hint = f"（请配置 {endpoint.api_key_env}）" if endpoint.api_key_env else ""
    return f"{label} 缺少访问凭据{hint}"


def _default_vad_config() -> VadConfig:
    return VadConfig(
        min_chunk=2.4,
        max_chunk=8.0,
        silence_threshold=160,
        silence_run=0.75,
        adaptive=True,
        noise_margin=1.7,
    )


def _is_local_endpoint(endpoint: Endpoint, preset_id: str = "") -> bool:
    clean_url = endpoint.base_url.strip().rstrip("/")
    clean_preset = str(preset_id or "").strip()
    for preset in (*load_presets(), *load_asr_presets()):
        if preset.get("local") is not True:
            continue
        p_id = str(preset.get("id") or "").strip()
        p_url = str(preset.get("base_url") or "").strip().rstrip("/")
        if (clean_preset and clean_preset == p_id) or (p_url and clean_url == p_url):
            return True
    host = (urlparse(clean_url).hostname or "").strip()
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _infer_asr_preset_id(endpoint: Endpoint) -> str:
    clean_url = endpoint.base_url.strip().rstrip("/")
    presets = load_asr_presets()
    for p in presets:
        p_url = str(p.get("base_url") or "").strip().rstrip("/")
        if p_url and p_url == clean_url:
            return str(p.get("id") or "")
    if _is_local_endpoint(endpoint):
        local_p = next((p for p in presets if p.get("local") is True), None)
        if local_p:
            return str(local_p.get("id") or "")
    custom_p = next((p for p in reversed(presets) if p.get("local") is not True), None)
    return str(custom_p.get("id") or "") if custom_p else ""


class LessonManager:
    """管理当前实时课程 Service、SQLite 持久化、WS 订阅者与课后任务。"""

    def __init__(
        self,
        settings: Settings,
        store: LessonStore,
        *,
        llm_client: OpenAIClient | None = None,
        asr_client: OpenAIClient | None = None,
        service_factory: Callable[..., Any] | None = None,
        user_config_path: str | Path | None = None,
        current_preset: str = "",
        default_asr: Endpoint | None = None,
        current_asr_preset: str = "",
    ) -> None:
        self._settings = settings
        self._store = store
        default_llm, built_asr = build_clients(settings.llm, settings.asr)
        self._llm_client = llm_client or default_llm
        self._asr_client = asr_client or built_asr
        self._service_factory = service_factory
        self._user_config_path = Path(user_config_path) if user_config_path is not None else None
        self._current_preset = str(current_preset or "")
        self._default_asr = default_asr or settings.asr
        self._current_asr_preset = str(current_asr_preset or "") or _infer_asr_preset_id(settings.asr)
        self._lock = threading.RLock()
        self._active_lesson_id: str | None = None
        self._active_service: Any | None = None
        self._last_metrics = MetricsRecorder()
        self._subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop | None, Callable[[dict], None]]]] = {}
        self._card_jobs: dict[str, dict[str, Any]] = {}
        self._mindmap_inflight: set[str] = set()
        self._polish_inflight: set[str] = set()

    @property
    def store(self) -> LessonStore:
        return self._store

    @property
    def active_lesson_id(self) -> str | None:
        with self._lock:
            return self._active_lesson_id

    def _build_live_service(self, *, lesson_id: str, glossary: list[str], enable_correction: bool):
        from .service import build_service

        def on_view(view: dict) -> None:
            self._handle_window_view(lesson_id, view)

        def on_segment(seg: Any) -> None:
            self._handle_segment(lesson_id, seg)

        source = AudioSource(speaker="", vad=_default_vad_config())
        if self._service_factory is not None:
            return self._service_factory(
                self._settings,
                llm_client=self._llm_client,
                asr_client=self._asr_client,
                source=source,
                push_callback=on_view,
                segment_callback=on_segment,
                enable_correction=enable_correction,
                glossary=glossary,
            )
        return build_service(
            self._settings,
            llm_client=self._llm_client,
            asr_client=self._asr_client,
            source=source,
            push_callback=on_view,
            segment_callback=on_segment,
            enable_correction=enable_correction,
            glossary=glossary,
        )

    def _handle_segment(self, lesson_id: str, seg: Any) -> None:
        self._store.upsert_segments(lesson_id, [seg])
        seg_dict = asdict(seg) if not isinstance(seg, dict) else dict(seg)
        self._broadcast(lesson_id, {
            "type": "segment",
            "lesson_id": lesson_id,
            "segment": seg_dict,
        })

    def _handle_window_view(self, lesson_id: str, view: dict) -> None:
        self._store.append_window_view(lesson_id, view)
        with self._lock:
            svc = self._active_service if self._active_lesson_id == lesson_id else None
        if svc is not None and hasattr(svc, "segments"):
            self._store.upsert_segments(lesson_id, svc.segments())
        self._broadcast(lesson_id, {"type": "window", "lesson_id": lesson_id, "view": view})

    def _broadcast(self, lesson_id: str, event: dict) -> None:
        with self._lock:
            subs = list(self._subscribers.get(lesson_id, ()))
        for loop, callback in subs:
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(callback, event)
            else:
                callback(event)

    def subscribe(
        self,
        lesson_id: str,
        callback: Callable[[dict], None],
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> Callable[[], None]:
        entry = (loop, callback)
        with self._lock:
            self._subscribers.setdefault(lesson_id, set()).add(entry)

        def unsubscribe() -> None:
            with self._lock:
                bucket = self._subscribers.get(lesson_id)
                if bucket is not None:
                    bucket.discard(entry)
                    if not bucket:
                        self._subscribers.pop(lesson_id, None)

        return unsubscribe

    def start_lesson(
        self,
        title: str,
        glossary: Iterable[str] | str = (),
        enable_correction: bool = True,
    ) -> dict:
        terms = parse_glossary(list(glossary) if not isinstance(glossary, str) else glossary)
        with self._lock:
            if self._active_lesson_id is not None:
                self.stop_lesson(self._active_lesson_id)
            lesson = self._store.create_lesson(
                title=title,
                glossary=terms,
                enable_correction=enable_correction,
            )
            lid = lesson["lesson_id"]
            service = self._build_live_service(
                lesson_id=lid,
                glossary=terms,
                enable_correction=enable_correction,
            )
            self._active_lesson_id = lid
            self._active_service = service
            service.start()
        return lesson

    def stop_lesson(self, lesson_id: str) -> dict:
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        with self._lock:
            svc = self._active_service if self._active_lesson_id == lesson_id else None
        if svc is None and lesson.get("status") == "ended":
            return lesson
        if svc is not None:
            svc.stop(flush=True)
            if hasattr(svc, "segments"):
                self._store.upsert_segments(lesson_id, svc.segments())
            with self._lock:
                if hasattr(svc, "metrics"):
                    self._last_metrics = svc.metrics
                if self._active_lesson_id == lesson_id:
                    self._active_lesson_id = None
                    self._active_service = None
        ended_at = time.time()
        self._store.update_lesson_status(lesson_id, "ended", ended_at=ended_at)
        updated = self._store.get_lesson(lesson_id)
        assert updated is not None
        self._broadcast(lesson_id, {"type": "status", "lesson_id": lesson_id, "status": "ended"})
        return updated

    def delete_lesson(self, lesson_id: str) -> bool:
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        with self._lock:
            svc = self._active_service if self._active_lesson_id == lesson_id else None
            if self._active_lesson_id == lesson_id:
                self._active_lesson_id = None
                self._active_service = None
            self._card_jobs.pop(lesson_id, None)
            self._subscribers.pop(lesson_id, None)
        if svc is not None:
            try:
                svc.stop(timeout=2.0, flush=False)
            except Exception:  # noqa: BLE001
                pass
        return self._store.delete_lesson(lesson_id)

    def clear_qa_history(self, lesson_id: str) -> int:
        if self._store.get_lesson(lesson_id) is None:
            raise KeyError(lesson_id)
        return self._store.clear_qa_history(lesson_id)

    def feed_pcm(self, lesson_id: str, frame: bytes) -> bool:
        if not frame:
            return False
        with self._lock:
            if self._active_lesson_id != lesson_id or self._active_service is None:
                return False
            svc = self._active_service
        svc.feed_pcm(frame)
        return True

    def reconnect_audio(self, lesson_id: str) -> bool:
        with self._lock:
            if self._active_lesson_id != lesson_id or self._active_service is None:
                return False
            svc = self._active_service
        if hasattr(svc, "reconnect_audio"):
            svc.reconnect_audio()
        return True

    def sync_live_segments(self, lesson_id: str) -> None:
        with self._lock:
            svc = self._active_service if self._active_lesson_id == lesson_id else None
        if svc is not None and hasattr(svc, "segments"):
            self._store.upsert_segments(lesson_id, svc.segments())

    def get_lesson_detail(self, lesson_id: str) -> dict | None:
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            return None
        self.sync_live_segments(lesson_id)
        views = self._store.get_window_views(lesson_id)
        segments = self._store.get_segments(lesson_id)
        qa_history = self._store.get_qa_history(lesson_id)
        cards = self._store.get_cards(lesson_id)
        with self._lock:
            card_job = dict(self._card_jobs.get(lesson_id) or {"status": "done" if cards else "idle"})
        return {
            "lesson": lesson,
            "window_views": views,
            "merged_notes": self._store.get_merged_notes(lesson_id),
            "segments": segments,
            "qa_history": qa_history,
            "cards": cards,
            "card_job": card_job,
            "mindmap": self._store.get_mindmap(lesson_id),
        }

    def ask_question(self, lesson_id: str, question: str) -> dict:
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        self.sync_live_segments(lesson_id)
        slices = self._store.get_lesson_slices(lesson_id, merge_short=True)
        if not slices:
            msg = "本课尚无转写片段，请先完成至少一段语音录入后再提问。"
            return self._store.append_qa(lesson_id, question, False, None, msg)
        notes = self._store.get_merged_notes(lesson_id)
        result = pipeline.answer_question(
            self._llm_client,
            question,
            notes,
            slices,
            pretrim=True,
        )
        msg = result.message
        if result.ok and result.report.warnings:
            warn_text = "；".join(result.report.warning_summary()[:3])
            msg = f"提示：{warn_text}" if not msg else f"{msg}；{warn_text}"
        entry = self._store.append_qa(lesson_id, question, result.ok, result.data, msg)
        entry["reason"] = result.reason
        entry["warnings"] = result.report.warning_summary()
        return entry

    def generate_mindmap(self, lesson_id: str) -> dict:
        """结合整课连续转写与已有笔记，调用大模型整理逻辑思维导图并缓存。"""
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        self.sync_live_segments(lesson_id)
        segments = self._store.get_segments(lesson_id)
        notes = self._store.get_merged_notes(lesson_id)
        cached = self._store.get_mindmap(lesson_id)
        with self._lock:
            if lesson_id in self._mindmap_inflight:
                return {"ok": True, "reason": "busy", "message": "导图正在生成中", "mindmap": cached}
            self._mindmap_inflight.add(lesson_id)
        try:
            prev_data = cached.get("data") if isinstance(cached, dict) else None
            res = mindmap_mod.generate_mindmap(
                self._llm_client,
                lesson["title"],
                segments,
                notes=notes,
                glossary=lesson.get("glossary") or (),
                previous_mindmap=prev_data,
            )
            if res.ok and res.data is not None:
                saved = self._store.save_mindmap(lesson_id, res.data, res.segment_count)
                self._broadcast(lesson_id, {"type": "mindmap", "lesson_id": lesson_id, "mindmap": saved})
                return {"ok": True, "reason": "ok", "message": None, "mindmap": saved}
            return {"ok": False, "reason": res.reason, "message": res.message, "mindmap": cached}
        finally:
            with self._lock:
                self._mindmap_inflight.discard(lesson_id)

    def polish_lesson_segments(self, lesson_id: str, *, after_seq: int = 0, limit: int = 16) -> dict:
        """结合课程题目与术语表对增量转写字幕做语义顺句修复（只更新 text，保留 raw_text）。"""
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        if not lesson.get("enable_correction", True):
            return {"ok": True, "updated": [], "last_seq": after_seq}
        self.sync_live_segments(lesson_id)
        all_segs = self._store.get_segments(lesson_id)
        pending = [
            seg for seg in all_segs
            if int(seg["seq"]) > after_seq and str(seg.get("text") or "") == str(seg.get("raw_text") or "")
        ][: max(1, int(limit))]
        if not pending:
            tail_seq = max((int(seg["seq"]) for seg in all_segs), default=after_seq)
            return {"ok": True, "updated": [], "last_seq": tail_seq}

        first_seq = int(pending[0]["seq"])
        context_before = [seg for seg in all_segs if int(seg["seq"]) < first_seq][-2:]
        max_seq = max(int(seg["seq"]) for seg in pending)

        with self._lock:
            if lesson_id in self._polish_inflight:
                return {"ok": True, "reason": "busy", "updated": [], "last_seq": after_seq}
            self._polish_inflight.add(lesson_id)
        try:
            res = mindmap_mod.polish_segments(
                self._llm_client,
                lesson["title"],
                pending,
                glossary=lesson.get("glossary") or (),
                context_before=context_before,
            )
            if not res.get("ok"):
                return {
                    "ok": False,
                    "reason": res.get("reason"),
                    "message": res.get("message"),
                    "updated": [],
                    "last_seq": after_seq,
                }
            updates = res.get("updates") or {}
            updated_rows = self._store.update_segment_texts(lesson_id, updates) if updates else []
            if updated_rows:
                self._broadcast(
                    lesson_id,
                    {"type": "segments_polished", "lesson_id": lesson_id, "segments": updated_rows},
                )
            return {"ok": True, "updated": updated_rows, "last_seq": max_seq}
        finally:
            with self._lock:
                self._polish_inflight.discard(lesson_id)

    def reconstruct_lesson(self, lesson_id: str) -> dict:
        """对整课已转写片段按窗口预算离线补做结构化笔记重构。"""
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        self.sync_live_segments(lesson_id)
        segs = self._store.get_segments(lesson_id)
        if not segs:
            return {"ok": False, "windows_added": 0, "message": "本课尚无转写片段，无法整理笔记。"}

        batches: list[list[dict]] = []
        cur: list[dict] = []
        cur_chars = 0
        cur_start: float | None = None
        for seg in segs:
            txt = str(seg.get("raw_text") or seg.get("text") or "").strip()
            if not txt:
                continue
            s_ts = float(seg["start_ts"])
            e_ts = float(seg["end_ts"])
            if cur and (cur_chars + len(txt) > WINDOW_CHAR_BUDGET or (e_ts - (cur_start or s_ts)) > WINDOW_SECONDS):
                batches.append(cur)
                cur = []
                cur_chars = 0
                cur_start = None
            if cur_start is None:
                cur_start = s_ts
            cur.append(seg)
            cur_chars += len(txt)
        if cur:
            batches.append(cur)

        new_views: list[dict] = []
        last_message: str | None = None
        for batch in batches:
            w_start = min(float(s["start_ts"]) for s in batch)
            w_end = max(float(s["end_ts"]) for s in batch)
            payload_segs = [
                {
                    "start_ts": float(s["start_ts"]),
                    "end_ts": float(s["end_ts"]),
                    "speaker": str(s.get("speaker") or ""),
                    "text": str(s.get("raw_text") or s.get("text") or ""),
                }
                for s in batch
            ]
            res = pipeline.recon_window(
                self._llm_client,
                w_start,
                w_end,
                payload_segs,
                max_attempts=3,
                budget_sec=max(pipeline.RECON_BUDGET, 25.0),
            )
            if res.ok and res.data is not None:
                view = {
                    "window_start": w_start,
                    "window_end": w_end,
                    "seq_range": [int(batch[0]["seq"]), int(batch[-1]["seq"])],
                    "data": res.data,
                    "banners": [],
                }
                new_views.append(view)
            else:
                last_message = res.message
        if new_views:
            self._store.replace_window_views(lesson_id, new_views)
            self._broadcast(
                lesson_id,
                {"type": "snapshot", "lesson_id": lesson_id, "window_views": new_views, "segments": segs},
            )
            try:
                self.generate_mindmap(lesson_id)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": True, "windows_added": len(new_views), "message": f"已整理 {len(new_views)} 个窗口笔记"}
        try:
            mm_res = self.generate_mindmap(lesson_id)
            if mm_res.get("ok"):
                return {"ok": True, "windows_added": 0, "message": "已基于整课语义更新核心要点精讲与思维导图"}
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "windows_added": 0, "message": last_message or "笔记整理未通过校验，请重试。"}

    def _run_cards_job(self, lesson_id: str, notes: dict, *, auto_reconstruct: bool = False) -> None:
        try:
            if auto_reconstruct:
                with self._lock:
                    self._card_jobs[lesson_id] = {
                        "status": "running",
                        "ok": None,
                        "message": "当前暂无结构化笔记，正在先整理课堂笔记再生成复习卡片…",
                        "updated_at": time.time(),
                    }
                self.reconstruct_lesson(lesson_id)
                notes = self._store.get_merged_notes(lesson_id)

            has_notes = any(
                bool(notes.get(cat))
                for cat in ("key_points", "definitions", "emphasis", "todos")
            )
            if not has_notes:
                msg = "整理本课笔记后仍无有效知识点条目，无法生成复习卡片（可尝试切换更高精度模型后重试）。"
                self._store.save_cards(lesson_id, False, None, msg)
                with self._lock:
                    self._card_jobs[lesson_id] = {
                        "status": "error",
                        "ok": False,
                        "reason": "invalid",
                        "message": msg,
                        "updated_at": time.time(),
                    }
                return

            with self._lock:
                self._card_jobs[lesson_id] = {
                    "status": "running",
                    "ok": None,
                    "message": "正在分批生成复习卡片（7B 模型约需 60~90 秒）…",
                    "updated_at": time.time(),
                }
            result = pipeline.build_cards(self._llm_client, notes)
            msg = result.message
            if result.report.warnings:
                warn_text = "；".join(result.report.warning_summary()[:3])
                msg = f"{msg}；{warn_text}" if msg else warn_text
            self._store.save_cards(lesson_id, result.ok, result.data, msg)
            with self._lock:
                self._card_jobs[lesson_id] = {
                    "status": "done" if result.ok else "error",
                    "ok": result.ok,
                    "reason": result.reason,
                    "message": msg,
                    "sub_calls": result.sub_calls,
                    "sub_failed": result.sub_failed,
                    "updated_at": time.time(),
                }
        except Exception as exc:  # noqa: BLE001
            err_msg = f"卡片生成异常：{type(exc).__name__}"
            self._store.save_cards(lesson_id, False, None, err_msg)
            with self._lock:
                self._card_jobs[lesson_id] = {
                    "status": "error",
                    "ok": False,
                    "reason": "api_error",
                    "message": err_msg,
                    "updated_at": time.time(),
                }

    def start_cards_job(self, lesson_id: str, *, blocking: bool = False) -> dict:
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        with self._lock:
            existing = self._card_jobs.get(lesson_id)
            if existing and existing.get("status") == "running":
                return self.get_cards_state(lesson_id)
        notes = self._store.get_merged_notes(lesson_id)
        has_notes = any(
            bool(notes.get(cat))
            for cat in ("key_points", "definitions", "emphasis", "todos")
        )
        need_reconstruct = False
        if not has_notes:
            self.sync_live_segments(lesson_id)
            if not self._store.get_segments(lesson_id):
                msg = "本课尚无转写片段和笔记，请先录音或导入 WAV 后再生成复习卡片。"
                self._store.save_cards(lesson_id, False, None, msg)
                job = {"status": "error", "ok": False, "reason": "invalid", "message": msg, "updated_at": time.time()}
                with self._lock:
                    self._card_jobs[lesson_id] = job
                return self.get_cards_state(lesson_id)
            need_reconstruct = True

        init_msg = "正在先整理本课笔记，随后生成复习卡片…" if need_reconstruct else "正在生成复习卡片…"
        with self._lock:
            self._card_jobs[lesson_id] = {"status": "running", "ok": None, "message": init_msg, "updated_at": time.time()}
        if blocking:
            self._run_cards_job(lesson_id, notes, auto_reconstruct=need_reconstruct)
            return self.get_cards_state(lesson_id)
        thread = threading.Thread(
            target=self._run_cards_job,
            args=(lesson_id, notes),
            kwargs={"auto_reconstruct": need_reconstruct},
            name=f"echoclass-cards-{lesson_id}",
            daemon=True,
        )
        thread.start()
        return self.get_cards_state(lesson_id)

    def get_cards_state(self, lesson_id: str) -> dict:
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        cached = self._store.get_cards(lesson_id)
        with self._lock:
            job = dict(self._card_jobs.get(lesson_id) or {
                "status": ("done" if (cached and cached["ok"]) else ("error" if cached else "idle")),
                "ok": cached["ok"] if cached else None,
                "message": cached["message"] if cached else None,
            })
        return {"job": job, "cards": cached}

    def export_anki_bytes(self, lesson_id: str) -> tuple[str, bytes]:
        lesson = self._store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(lesson_id)
        cached = self._store.get_cards(lesson_id)
        data = cached.get("data") if cached else None
        cards = data.get("cards") if isinstance(data, dict) else None
        if not cards:
            raise ValueError("尚未生成有效复习卡片，请先点击“生成复习卡片”。")
        with tempfile.TemporaryDirectory(prefix="echoclass_apkg_") as tmp:
            out_path = Path(tmp) / f"echoclass_{lesson_id}.apkg"
            anki.build_apkg(cards, lesson_id=lesson_id, deck_name=f"EchoClass::{lesson['title']}", out_path=out_path)
            payload_bytes = out_path.read_bytes()
        return f"echoclass_{lesson_id}.apkg", payload_bytes

    def _resolve_llm_endpoint(self, req: UpdateSettingsRequest | TestSettingsRequest) -> tuple[Endpoint, str]:
        base_url = str(req.base_url or "").strip().rstrip("/")
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise ValueError("接口地址必须以 http:// 或 https:// 开头")
        model_name = str(req.model_name or "").strip()
        if not model_name:
            raise ValueError("模型名称不能为空")
        preset_id = str(req.preset or "").strip()
        presets = load_presets()
        matched_preset = next((p for p in presets if p.get("id") == preset_id), None)
        raw_key = str(req.api_key or "").strip()
        if raw_key:
            api_key = raw_key
        elif req.keep_existing_key and self._settings.llm.api_key:
            api_key = self._settings.llm.api_key
        elif matched_preset is not None and matched_preset.get("requires_key") is False:
            api_key = "EMPTY"
        else:
            api_key = ""
        return Endpoint(base_url=base_url, model_name=model_name, api_key=api_key, api_key_env=None), preset_id

    def _resolve_asr_endpoint(self, req: UpdateSettingsRequest) -> tuple[Endpoint, str, bool]:
        if req.asr_preset is None and req.asr_base_url is None:
            return self._settings.asr, self._current_asr_preset, _is_local_endpoint(self._settings.asr, self._current_asr_preset)

        asr_preset_id = str(req.asr_preset or "").strip()
        asr_presets = load_asr_presets()
        matched = next((p for p in asr_presets if p.get("id") == asr_preset_id), None)
        if matched is not None and matched.get("local") is True:
            return self._default_asr, str(matched.get("id") or ""), True

        base_url = str(req.asr_base_url or (matched.get("base_url") if matched else "") or "").strip().rstrip("/")
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise ValueError("语音识别接口地址必须以 http:// 或 https:// 开头")
        model_name = str(req.asr_model_name or (matched.get("model_name") if matched else "") or "").strip()
        if not model_name:
            raise ValueError("语音识别模型名称不能为空")

        raw_key = str(req.asr_api_key or "").strip()
        if raw_key:
            api_key = raw_key
        elif (
            req.asr_keep_existing_key
            and self._settings.asr.api_key
            and self._settings.asr.api_key != "EMPTY"
        ):
            api_key = self._settings.asr.api_key
        elif matched is not None and matched.get("requires_key") is False:
            api_key = "EMPTY"
        else:
            api_key = ""
        return Endpoint(base_url=base_url, model_name=model_name, api_key=api_key, api_key_env=None), asr_preset_id, False

    def get_settings_view(self) -> dict:
        with self._lock:
            settings = self._settings
            current_preset = self._current_preset
            current_asr_preset = self._current_asr_preset
            cfg_path = self._user_config_path
        presets = load_presets()
        asr_presets = load_asr_presets()
        llm = settings.llm
        asr = settings.asr
        return {
            "profile": settings.profile,
            "presets": presets,
            "asr_presets": asr_presets,
            "current_preset": current_preset,
            "current_asr_preset": current_asr_preset,
            "llm": {
                "base_url": llm.base_url,
                "model_name": llm.model_name,
                "has_key": llm.has_key,
                "api_key_masked": mask_api_key(llm.api_key),
                "is_local_empty": llm.api_key == "EMPTY",
            },
            "asr": {
                "base_url": asr.base_url,
                "model_name": asr.model_name,
                "has_key": asr.has_key,
                "api_key_masked": mask_api_key(asr.api_key),
                "is_local": _is_local_endpoint(asr, current_asr_preset),
                "is_local_empty": asr.api_key == "EMPTY",
            },
            "user_config_path": str(cfg_path) if cfg_path is not None else None,
        }

    def update_llm_settings(self, req: UpdateSettingsRequest) -> dict:
        new_llm, preset_id = self._resolve_llm_endpoint(req)
        new_asr, asr_preset_id, is_local_asr = self._resolve_asr_endpoint(req)
        with self._lock:
            prev_asr = self._settings.asr
            self._settings = Settings(profile=self._settings.profile, asr=new_asr, llm=new_llm)
            self._current_preset = preset_id
            self._current_asr_preset = asr_preset_id
            reconfig_llm = getattr(self._llm_client, "reconfigure", None)
            if callable(reconfig_llm):
                reconfig_llm(new_llm)
            reconfig_asr = getattr(self._asr_client, "reconfigure", None)
            if new_asr != prev_asr and callable(reconfig_asr):
                reconfig_asr(new_asr)
            cfg_path = self._user_config_path
        if cfg_path is not None:
            payload_data: dict[str, Any] = {
                "preset": preset_id,
                "llm": {
                    "base_url": new_llm.base_url,
                    "model_name": new_llm.model_name,
                    "api_key": new_llm.api_key,
                },
                "asr_preset": asr_preset_id,
            }
            if not is_local_asr and not _is_local_endpoint(new_asr, asr_preset_id):
                payload_data["asr"] = {
                    "base_url": new_asr.base_url,
                    "model_name": new_asr.model_name,
                    "api_key": new_asr.api_key,
                }
            save_user_overrides(cfg_path, payload_data)
        return {"ok": True, "settings": self.get_settings_view()}

    def test_llm_settings(self, req: TestSettingsRequest) -> dict:
        try:
            endpoint, preset_id = self._resolve_llm_endpoint(req)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        is_local = _is_local_endpoint(endpoint, preset_id)
        probe_timeout = 60.0 if is_local else 15.0
        probe_client = OpenAIClient(endpoint, timeout=probe_timeout)
        try:
            res = probe_client.probe_connection(timeout_sec=probe_timeout)
            return {
                "ok": True,
                "latency_ms": res["latency_ms"],
                "model": res["model"],
                "message": f"连接成功，模型 {res['model']} 响应耗时 {res['latency_ms']} ms",
            }
        except DegradedMode as exc:
            return {"ok": False, "message": exc.user_message}
        except ApiError as exc:
            if exc.status:
                detail = f"HTTP {exc.status}"
            else:
                msg_lower = str(exc).lower()
                if "timeout" in msg_lower or "timed out" in msg_lower:
                    detail = (
                        "本机模型冷加载超时（已等待 60s），请稍后重试或确认本机显存/内存充足"
                        if is_local
                        else "请求超时，请检查网络或接口地址"
                    )
                else:
                    detail = "网络连接失败或超时"
            return {"ok": False, "message": f"连接失败：{detail}"}

    def detect_local_llm(self, base_url: str | None = None) -> dict:
        presets = load_presets()
        local_preset = next((p for p in presets if p.get("local") is True), None)
        target_url = str(base_url or (local_preset.get("base_url") if local_preset else "") or "").strip().rstrip("/")
        if not target_url:
            return {"ok": False, "base_url": "", "models": [], "message": "未找到本机推理引擎预设地址"}
        if not (target_url.startswith("http://") or target_url.startswith("https://")):
            return {"ok": False, "base_url": target_url, "models": [], "message": "本机地址须以 http:// 或 https:// 开头"}
        probe = OpenAIClient(Endpoint(base_url=target_url, model_name="probe", api_key="EMPTY", api_key_env=None), timeout=3.0)
        try:
            models = probe.list_models(timeout_sec=3.0)
        except ApiError:
            return {
                "ok": False,
                "base_url": target_url,
                "models": [],
                "message": "未检测到正在运行的本机模型服务，请确认已启动本地推理引擎或改用云端 API Key",
            }
        return {
            "ok": True,
            "base_url": target_url,
            "models": models,
            "recommended": models[0] if models else "",
            "message": f"检测到 {len(models)} 个本机可用模型" if models else "本机服务在线，但尚未拉取可用模型",
        }

    def suggest_glossary(self, title: str) -> dict:
        clean_title = str(title or "").strip()
        if not clean_title:
            return {"ok": False, "terms": [], "glossary_text": "", "message": "请先输入课程名称"}
        system_prompt = (
            "你是课堂专业术语表生成助手。根据给定课程题目，列出老师课堂上最常口述且语音识别容易听错的 "
            "8~16 个专业术语、定理名或核心符号。必须只输出纯 JSON 对象："
            '{"terms": ["术语1", "术语2"]}，每条不超过 16 字，禁止输出解释。'
        )
        opts = ChatOptions(temperature=0.2, max_tokens=400, timeout_sec=15.0, max_retries=1, json_mode=True)
        try:
            raw = self._llm_client.chat_json(system_prompt, f"课程名称：{clean_title}", opts)
        except DegradedMode as exc:
            return {"ok": False, "terms": [], "glossary_text": "", "message": exc.user_message}
        except (ApiError, ValueError, TypeError):
            return {"ok": False, "terms": [], "glossary_text": "", "message": "自动生成术语失败，请稍后重试或手动填写"}
        raw_terms = raw.get("terms") if isinstance(raw, dict) else None
        if not isinstance(raw_terms, list):
            return {"ok": False, "terms": [], "glossary_text": "", "message": "模型返回格式异常，请稍后重试或手动填写"}
        terms = [t for t in parse_glossary("\n".join(str(x) for x in raw_terms)) if len(t) <= 24][:18]
        if not terms:
            return {"ok": False, "terms": [], "glossary_text": "", "message": "未生成有效术语，请换个更具体的课名或手动填写"}
        return {
            "ok": True,
            "terms": terms,
            "glossary_text": "|".join(terms),
            "message": f"已根据课名生成 {len(terms)} 个专业术语",
        }

    def healthz(self) -> dict:
        with self._lock:
            settings = self._settings
            lid = self._active_lesson_id
            svc = self._active_service
        reasons = [
            msg for msg in (
                _endpoint_key_hint("LLM", settings.llm),
                _endpoint_key_hint("ASR", settings.asr),
            ) if msg
        ]
        svc_health = svc.healthz() if svc is not None and hasattr(svc, "healthz") else None
        asr_stats = asdict(svc.asr_stats()) if svc is not None and hasattr(svc, "asr_stats") else None
        degraded = bool(reasons) or bool(svc_health and svc_health.get("degraded"))
        return {
            "status": "ok",
            "profile": settings.profile,
            "degraded": degraded,
            "reason": "; ".join(reasons) if reasons else (svc_health.get("reason") if svc_health else None),
            "active_lesson_id": lid,
            "llm_model": settings.llm.model_name,
            "llm_has_key": settings.llm.has_key,
            "asr_model": settings.asr.model_name,
            "service": svc_health,
            "asr_stats": asr_stats,
        }

    def export_metrics(self) -> str:
        with self._lock:
            svc = self._active_service
            recorder = svc.metrics if (svc is not None and hasattr(svc, "metrics")) else self._last_metrics
        return recorder.render()


def create_app(
    settings: Settings,
    *,
    store_path: str | Path | None = None,
    static_dir: str | Path | None = None,
    manager: LessonManager | None = None,
    user_config_path: str | Path | None = None,
    current_preset: str = "",
    default_asr: Endpoint | None = None,
    current_asr_preset: str = "",
) -> FastAPI:
    """构建带全部 REST + WebSocket + 静态页托管路由的 FastAPI 应用。"""
    if manager is None:
        db_file = Path(store_path) if store_path is not None else Path("data/echoclass.db")
        store = LessonStore(db_file)
        manager = LessonManager(
            settings,
            store,
            user_config_path=user_config_path,
            current_preset=current_preset,
            default_asr=default_asr,
            current_asr_preset=current_asr_preset,
        )

    api = FastAPI(title="EchoClass Live Server")
    api.state.manager = manager

    @api.get("/healthz")
    def healthz() -> dict:
        return manager.healthz()

    @api.get("/api/settings")
    def get_settings() -> dict:
        return manager.get_settings_view()

    @api.put("/api/settings")
    def put_settings(body: UpdateSettingsRequest) -> dict:
        try:
            return manager.update_llm_settings(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @api.post("/api/settings/test")
    def test_settings(body: TestSettingsRequest) -> dict:
        return manager.test_llm_settings(body)

    @api.post("/api/settings/detect-local")
    def detect_local(body: DetectLocalRequest | None = None) -> dict:
        return manager.detect_local_llm(body.base_url if body is not None else None)

    @api.post("/api/glossary/suggest")
    def suggest_glossary(body: SuggestGlossaryRequest) -> dict:
        return manager.suggest_glossary(body.title)

    @api.get("/metrics")
    def metrics() -> Response:
        return Response(content=manager.export_metrics(), media_type=CONTENT_TYPE_LATEST)

    @api.get("/api/lessons")
    def list_lessons() -> dict:
        return {
            "active_lesson_id": manager.active_lesson_id,
            "lessons": manager.store.list_lessons(),
        }

    @api.post("/api/lessons")
    def create_lesson(body: CreateLessonRequest) -> dict:
        lesson = manager.start_lesson(
            title=body.title,
            glossary=body.glossary,
            enable_correction=body.enable_correction,
        )
        return {"lesson": lesson}

    @api.get("/api/lessons/{lesson_id}")
    def get_lesson(lesson_id: str) -> dict:
        detail = manager.get_lesson_detail(lesson_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        return detail

    @api.post("/api/lessons/{lesson_id}/stop")
    def stop_lesson(lesson_id: str) -> dict:
        try:
            lesson = manager.stop_lesson(lesson_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None
        return {"lesson": lesson}

    @api.delete("/api/lessons/{lesson_id}")
    def delete_lesson(lesson_id: str) -> dict:
        try:
            deleted = manager.delete_lesson(lesson_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None
        return {"deleted": deleted, "lesson_id": lesson_id}

    @api.delete("/api/lessons/{lesson_id}/qa")
    def clear_qa(lesson_id: str) -> dict:
        try:
            removed = manager.clear_qa_history(lesson_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None
        return {"cleared": removed, "lesson_id": lesson_id}

    @api.post("/api/lessons/{lesson_id}/reconstruct")
    def reconstruct_lesson(lesson_id: str) -> dict:
        try:
            return manager.reconstruct_lesson(lesson_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None

    @api.post("/api/lessons/{lesson_id}/mindmap")
    def build_mindmap(lesson_id: str) -> dict:
        try:
            return manager.generate_mindmap(lesson_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None

    @api.post("/api/lessons/{lesson_id}/polish")
    def polish_lesson(lesson_id: str, after_seq: int = 0) -> dict:
        try:
            return manager.polish_lesson_segments(lesson_id, after_seq=after_seq)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None

    @api.post("/api/lessons/{lesson_id}/ask")
    def ask_question(lesson_id: str, body: AskQuestionRequest) -> dict:
        try:
            return manager.ask_question(lesson_id, body.question)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None

    @api.post("/api/lessons/{lesson_id}/cards")
    def start_cards(lesson_id: str) -> dict:
        try:
            return manager.start_cards_job(lesson_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None

    @api.get("/api/lessons/{lesson_id}/cards")
    def get_cards(lesson_id: str) -> dict:
        try:
            return manager.get_cards_state(lesson_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None

    @api.get("/api/lessons/{lesson_id}/anki")
    def download_anki(lesson_id: str) -> Response:
        try:
            filename, payload_bytes = manager.export_anki_bytes(lesson_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="课程不存在") from None
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})
        return Response(
            content=payload_bytes,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @api.websocket("/ws/lessons/{lesson_id}/audio")
    async def ws_audio(websocket: WebSocket, lesson_id: str) -> None:
        if manager.store.get_lesson(lesson_id) is None:
            await websocket.close(code=4404)
            return
        await websocket.accept()
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                pcm = msg.get("bytes")
                if pcm:
                    if not manager.feed_pcm(lesson_id, pcm):
                        await websocket.send_json({"type": "error", "message": "当前课程已结束或未处于录音状态"})
                    continue
                txt = msg.get("text")
                if txt:
                    try:
                        cmd = json.loads(txt)
                    except json.JSONDecodeError:
                        continue
                    if cmd.get("type") == "reconnect":
                        manager.reconnect_audio(lesson_id)
                        await websocket.send_json({"type": "reconnected"})
        except WebSocketDisconnect:
            pass

    @api.websocket("/ws/lessons/{lesson_id}/stream")
    async def ws_stream(websocket: WebSocket, lesson_id: str) -> None:
        detail = manager.get_lesson_detail(lesson_id)
        if detail is None:
            await websocket.close(code=4404)
            return
        await websocket.accept()
        loop = asyncio.get_running_loop()
        out_queue: asyncio.Queue[dict] = asyncio.Queue()
        unsubscribe = manager.subscribe(lesson_id, out_queue.put_nowait, loop=loop)
        try:
            await websocket.send_json({
                "type": "snapshot",
                "lesson": detail["lesson"],
                "window_views": detail["window_views"],
                "segments": detail["segments"],
            })
            while True:
                event = await out_queue.get()
                await websocket.send_json(event)
        except WebSocketDisconnect:
            pass
        finally:
            unsubscribe()

    if static_dir is not None:
        static_path = Path(static_dir)
        if static_path.exists():
            @api.get("/")
            def index_page() -> FileResponse:
                return FileResponse(
                    static_path / "index.html",
                    headers={"Cache-Control": "no-store"},
                )

            api.mount("/", StaticFiles(directory=str(static_path), html=True), name="web")

    return api
