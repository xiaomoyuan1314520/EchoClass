"""EchoClass FastAPI + WebSocket 实时课堂与课后服务网关。

严格保持业务边界：只组装 Settings / Service / LessonStore / pipeline / anki，
不包含模型地址、凭据字面量或 HTTP 客户端实现。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Iterable

from fastapi import FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST
from pydantic import BaseModel, Field

from . import anki, pipeline
from .audio_source import AudioSource, VadConfig
from .client import OpenAIClient, build_clients
from .metrics import MetricsRecorder
from .settings import Endpoint, Settings
from .store import LessonStore


class CreateLessonRequest(BaseModel):
    title: str = Field(default="实时课堂", max_length=80)
    glossary: list[str] | str = Field(default_factory=list)
    enable_correction: bool = True


class AskQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)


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
    return VadConfig(min_chunk=2.5, max_chunk=8.0, silence_run=0.65, adaptive=True)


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
    ) -> None:
        self._settings = settings
        self._store = store
        default_llm, default_asr = build_clients(settings.llm, settings.asr)
        self._llm_client = llm_client or default_llm
        self._asr_client = asr_client or default_asr
        self._service_factory = service_factory
        self._lock = threading.RLock()
        self._active_lesson_id: str | None = None
        self._active_service: Any | None = None
        self._last_metrics = MetricsRecorder()
        self._subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop | None, Callable[[dict], None]]]] = {}
        self._card_jobs: dict[str, dict[str, Any]] = {}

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

        source = AudioSource(speaker="", vad=_default_vad_config())
        if self._service_factory is not None:
            return self._service_factory(
                self._settings,
                llm_client=self._llm_client,
                asr_client=self._asr_client,
                source=source,
                push_callback=on_view,
                enable_correction=enable_correction,
                glossary=glossary,
            )
        return build_service(
            self._settings,
            llm_client=self._llm_client,
            asr_client=self._asr_client,
            source=source,
            push_callback=on_view,
            enable_correction=enable_correction,
            glossary=glossary,
        )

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

    def _run_cards_job(self, lesson_id: str, notes: dict) -> None:
        try:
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
                return dict(existing)
        notes = self._store.get_merged_notes(lesson_id)
        has_notes = any(
            bool(notes.get(cat))
            for cat in ("key_points", "definitions", "emphasis", "todos")
        )
        if not has_notes:
            msg = "本课尚无足够笔记条目，无法生成复习卡片。"
            self._store.save_cards(lesson_id, False, None, msg)
            job = {"status": "error", "ok": False, "reason": "invalid", "message": msg, "updated_at": time.time()}
            with self._lock:
                self._card_jobs[lesson_id] = job
            return dict(job)

        with self._lock:
            self._card_jobs[lesson_id] = {"status": "running", "ok": None, "message": "正在生成复习卡片…", "updated_at": time.time()}
        if blocking:
            self._run_cards_job(lesson_id, notes)
            return self.get_cards_state(lesson_id)
        thread = threading.Thread(
            target=self._run_cards_job,
            args=(lesson_id, notes),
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

    def healthz(self) -> dict:
        reasons = [
            msg for msg in (
                _endpoint_key_hint("LLM", self._settings.llm),
                _endpoint_key_hint("ASR", self._settings.asr),
            ) if msg
        ]
        with self._lock:
            lid = self._active_lesson_id
            svc = self._active_service
        svc_health = svc.healthz() if svc is not None and hasattr(svc, "healthz") else None
        asr_stats = asdict(svc.asr_stats()) if svc is not None and hasattr(svc, "asr_stats") else None
        degraded = bool(reasons) or bool(svc_health and svc_health.get("degraded"))
        return {
            "status": "ok",
            "profile": self._settings.profile,
            "degraded": degraded,
            "reason": "; ".join(reasons) if reasons else (svc_health.get("reason") if svc_health else None),
            "active_lesson_id": lid,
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
) -> FastAPI:
    """构建带全部 REST + WebSocket + 静态页托管路由的 FastAPI 应用。"""
    if manager is None:
        db_file = Path(store_path) if store_path is not None else Path("data/echoclass.db")
        store = LessonStore(db_file)
        manager = LessonManager(settings, store)

    api = FastAPI(title="EchoClass Live Server")
    api.state.manager = manager

    @api.get("/healthz")
    def healthz() -> dict:
        return manager.healthz()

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
                return FileResponse(static_path / "index.html")

            api.mount("/", StaticFiles(directory=str(static_path), html=True), name="web")

    return api
