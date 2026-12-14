"""轻量 SQLite 课程会话持久化与整课笔记/切片聚合（标准库 sqlite3，无新增依赖）。"""
from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Iterable

from .asr import Segment

_CATEGORY_SPECS = (
    ("key_points", "kp_", "text"),
    ("definitions", "df_", "statement"),
    ("emphasis", "em_", "text"),
    ("todos", "td_", "text"),
    ("prequestion", "pq_", "text"),
)


def _dedup_key(item: dict, text_field: str) -> tuple[float, float, str]:
    start = round(float(item.get("start_ts", 0.0)), 1)
    end = round(float(item.get("end_ts", 0.0)), 1)
    body = str(item.get(text_field) or item.get("text") or "").strip()
    return (start, end, body)


def merge_lesson_notes(window_views: Iterable[dict]) -> dict:
    """将一节课内多窗口的成功结构化笔记合并重编号为单份整课 notes。

    - 只使用干净的 `view["data"]`（不含渲染层的 `〔建议：to〕` 标记）；
    - 按 `(round(start_ts, 1), round(end_ts, 1), body)` 去重并按时间升序排列；
    - 重新连续编号 `kp_01..`、`df_01..`、`em_01..`、`td_01..`、`pq_01..`（每类最多 99 条），
      满足 `contracts/cards.schema.json` 的 `^(kp|df|em|td)_[0-9]{2}$` 契约。
    """
    buckets: dict[str, list[dict]] = {name: [] for name, _, _ in _CATEGORY_SPECS}
    seen: dict[str, set[tuple[float, float, str]]] = {name: set() for name, _, _ in _CATEGORY_SPECS}
    win_starts: list[float] = []
    win_ends: list[float] = []
    coverages: list[str] = []

    for view in window_views:
        if not isinstance(view, dict):
            continue
        data = view.get("data")
        if not isinstance(data, dict):
            continue
        if "window_start_ts" in data and "window_end_ts" in data:
            win_starts.append(float(data["window_start_ts"]))
            win_ends.append(float(data["window_end_ts"]))
        cov = str(data.get("coverage") or "")
        if cov:
            coverages.append(cov)
        for cat, _prefix, text_field in _CATEGORY_SPECS:
            raw_items = data.get(cat)
            if not isinstance(raw_items, list):
                continue
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                key = _dedup_key(item, text_field)
                if key in seen[cat]:
                    continue
                seen[cat].add(key)
                buckets[cat].append(copy.deepcopy(item))

    merged: dict[str, Any] = {
        "schema_version": "1.0",
        "window_start_ts": min(win_starts) if win_starts else 0.0,
        "window_end_ts": max(win_ends) if win_ends else 0.0,
        "coverage": "empty",
    }
    non_empty_cats = 0
    for cat, prefix, _text_field in _CATEGORY_SPECS:
        items = sorted(
            buckets[cat],
            key=lambda x: (float(x.get("start_ts", 0.0)), float(x.get("end_ts", 0.0))),
        )[:99]
        for idx, item in enumerate(items, start=1):
            item["id"] = f"{prefix}{idx:02d}"
        merged[cat] = items
        if items:
            non_empty_cats += 1

    if non_empty_cats > 0:
        if any(c == "full" for c in coverages):
            merged["coverage"] = "full"
        elif any(c == "partial" for c in coverages):
            merged["coverage"] = "partial"
        else:
            merged["coverage"] = "sparse"
    return merged


def _normalize_seg_dict(seg: Segment | dict) -> dict:
    if isinstance(seg, Segment):
        return asdict(seg)
    if is_dataclass(seg):
        return asdict(seg)
    if isinstance(seg, dict):
        text = str(seg.get("text") or "")
        raw_text = str(seg.get("raw_text") or text)
        return {
            "seq": int(seg["seq"]),
            "chunk_id": str(seg.get("chunk_id") or ""),
            "start_ts": float(seg["start_ts"]),
            "end_ts": float(seg["end_ts"]),
            "speaker": str(seg.get("speaker") or ""),
            "text": text,
            "raw_text": raw_text,
            "fingerprint": str(seg.get("fingerprint") or ""),
        }
    raise TypeError(f"不支持的 segment 类型: {type(seg).__name__}")


def build_lesson_slices(
    segments: Iterable[Segment | dict],
    *,
    merge_short: bool = False,
    min_chars: int = 12,
    max_gap: float = 1.5,
) -> list[dict]:
    """将整课片段转换为供课后 RAG 使用的有序切片（只用有锚纠错后 text）。

    当 `merge_short=True` 时，将不足 `min_chars` 的短尾句碎片与邻近同说话人（间隔 ≤ max_gap）
    的切片就近合并，避免 `citations.quote.minLength=8` 与 `G1` 原文子串发生结构性冲突。
    """
    normalized = [
        _normalize_seg_dict(s)
        for s in segments
        if str(_normalize_seg_dict(s).get("text") or "").strip()
    ]
    normalized.sort(key=lambda s: s["seq"])

    if not merge_short or len(normalized) <= 1:
        return [
            {
                "id": f"S{seg['seq']}",
                "start_ts": seg["start_ts"],
                "end_ts": seg["end_ts"],
                "speaker": seg["speaker"],
                "text": seg["text"],
            }
            for seg in normalized
        ]

    merged: list[dict] = []
    pending_head: dict | None = None
    for seg in normalized:
        item = dict(seg)
        if pending_head is not None:
            can_prepend = (
                item["speaker"] == pending_head["speaker"]
                and (item["start_ts"] - pending_head["end_ts"]) <= max_gap
            )
            if can_prepend:
                item["start_ts"] = min(pending_head["start_ts"], item["start_ts"])
                item["text"] = f"{pending_head['text']}{item['text']}"
            else:
                merged.append(pending_head)
            pending_head = None

        text_len = len(str(item["text"]).strip())
        if text_len < min_chars:
            if merged:
                prev = merged[-1]
                if (
                    prev["speaker"] == item["speaker"]
                    and (item["start_ts"] - prev["end_ts"]) <= max_gap
                ):
                    prev["end_ts"] = max(prev["end_ts"], item["end_ts"])
                    prev["text"] = f"{prev['text']}{item['text']}"
                    continue
            pending_head = item
            continue
        merged.append(item)

    if pending_head is not None:
        merged.append(pending_head)

    return [
        {
            "id": f"S{idx}",
            "start_ts": seg["start_ts"],
            "end_ts": seg["end_ts"],
            "speaker": seg["speaker"],
            "text": seg["text"],
        }
        for idx, seg in enumerate(merged, start=1)
    ]


class LessonStore:
    """线程安全的单文件 SQLite 课程会话存储。"""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @property
    def db_path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lessons (
                    lesson_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    glossary_json TEXT NOT NULL,
                    enable_correction INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    ended_at REAL
                );
                CREATE TABLE IF NOT EXISTS window_views (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lesson_id TEXT NOT NULL,
                    seq_start INTEGER,
                    seq_end INTEGER,
                    window_start REAL,
                    window_end REAL,
                    view_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (lesson_id) REFERENCES lessons(lesson_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS segments (
                    lesson_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    chunk_id TEXT NOT NULL,
                    start_ts REAL NOT NULL,
                    end_ts REAL NOT NULL,
                    speaker TEXT NOT NULL,
                    text TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    PRIMARY KEY (lesson_id, seq),
                    FOREIGN KEY (lesson_id) REFERENCES lessons(lesson_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS qa_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lesson_id TEXT NOT NULL,
                    question TEXT NOT NULL,
                    result_json TEXT,
                    ok INTEGER NOT NULL,
                    message TEXT,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (lesson_id) REFERENCES lessons(lesson_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS cards_cache (
                    lesson_id TEXT PRIMARY KEY,
                    result_json TEXT,
                    ok INTEGER NOT NULL,
                    message TEXT,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (lesson_id) REFERENCES lessons(lesson_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS mindmap_cache (
                    lesson_id TEXT PRIMARY KEY,
                    mindmap_json TEXT NOT NULL,
                    segment_count INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (lesson_id) REFERENCES lessons(lesson_id) ON DELETE CASCADE
                );
                """
            )

    @staticmethod
    def _lesson_row_to_dict(row: sqlite3.Row) -> dict:
        return {
            "lesson_id": row["lesson_id"],
            "title": row["title"],
            "glossary": json.loads(row["glossary_json"]),
            "enable_correction": bool(row["enable_correction"]),
            "status": row["status"],
            "created_at": row["created_at"],
            "ended_at": row["ended_at"],
        }

    def create_lesson(
        self,
        title: str,
        glossary: Iterable[str] = (),
        enable_correction: bool = True,
        lesson_id: str | None = None,
    ) -> dict:
        lid = lesson_id or f"l_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        clean_title = (title or "").strip() or "未命名课堂"
        terms = [str(t).strip() for t in glossary if str(t).strip()]
        now = time.time()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO lessons(lesson_id, title, glossary_json, enable_correction, status, created_at, ended_at)
                VALUES (?, ?, ?, ?, 'live', ?, NULL)
                """,
                (lid, clean_title, json.dumps(terms, ensure_ascii=False), int(bool(enable_correction)), now),
            )
        lesson = self.get_lesson(lid)
        assert lesson is not None
        return lesson

    def update_lesson_status(self, lesson_id: str, status: str, ended_at: float | None = None) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE lessons SET status = ?, ended_at = COALESCE(?, ended_at) WHERE lesson_id = ?",
                (status, ended_at, lesson_id),
            )

    def get_lesson(self, lesson_id: str) -> dict | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM lessons WHERE lesson_id = ?", (lesson_id,)).fetchone()
        return self._lesson_row_to_dict(row) if row is not None else None

    def list_lessons(self) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT l.*,
                       (SELECT COUNT(*) FROM window_views w WHERE w.lesson_id = l.lesson_id) AS window_count,
                       (SELECT COUNT(*) FROM segments s WHERE s.lesson_id = l.lesson_id) AS segment_count
                FROM lessons l
                ORDER BY l.created_at DESC
                """
            ).fetchall()
        items: list[dict] = []
        for row in rows:
            item = self._lesson_row_to_dict(row)
            item["window_count"] = int(row["window_count"])
            item["segment_count"] = int(row["segment_count"])
            items.append(item)
        return items

    def append_window_view(self, lesson_id: str, view: dict) -> None:
        seq_range = view.get("seq_range") or (None, None)
        seq_start = int(seq_range[0]) if len(seq_range) >= 2 and seq_range[0] is not None else None
        seq_end = int(seq_range[1]) if len(seq_range) >= 2 and seq_range[1] is not None else None
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO window_views(lesson_id, seq_start, seq_end, window_start, window_end, view_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lesson_id,
                    seq_start,
                    seq_end,
                    view.get("window_start"),
                    view.get("window_end"),
                    json.dumps(view, ensure_ascii=False),
                    time.time(),
                ),
            )

    def replace_window_views(self, lesson_id: str, views: list[dict]) -> None:
        """原子替换单节课全部窗口视图，避免重复整理笔记产生冗余条或保留旧错误横幅。"""
        now = time.time()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM window_views WHERE lesson_id = ?", (lesson_id,))
            for view in views:
                seq_range = view.get("seq_range") or (None, None)
                seq_start = int(seq_range[0]) if len(seq_range) >= 2 and seq_range[0] is not None else None
                seq_end = int(seq_range[1]) if len(seq_range) >= 2 and seq_range[1] is not None else None
                conn.execute(
                    """
                    INSERT INTO window_views(lesson_id, seq_start, seq_end, window_start, window_end, view_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lesson_id,
                        seq_start,
                        seq_end,
                        view.get("window_start"),
                        view.get("window_end"),
                        json.dumps(view, ensure_ascii=False),
                        now,
                    ),
                )

    def get_window_views(self, lesson_id: str) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT view_json FROM window_views WHERE lesson_id = ? ORDER BY id ASC",
                (lesson_id,),
            ).fetchall()
        return [json.loads(row["view_json"]) for row in rows]

    def upsert_segments(self, lesson_id: str, segments: Iterable[Segment | dict]) -> None:
        normalized = [_normalize_seg_dict(seg) for seg in segments]
        if not normalized:
            return
        with self._lock, closing(self._connect()) as conn, conn:
            conn.executemany(
                """
                INSERT INTO segments(lesson_id, seq, chunk_id, start_ts, end_ts, speaker, text, raw_text, fingerprint)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(lesson_id, seq) DO UPDATE SET
                    text = CASE
                        WHEN excluded.text != excluded.raw_text OR segments.text = segments.raw_text THEN excluded.text
                        ELSE segments.text
                    END,
                    raw_text = excluded.raw_text,
                    fingerprint = excluded.fingerprint
                """,
                [
                    (
                        lesson_id,
                        item["seq"],
                        item["chunk_id"],
                        item["start_ts"],
                        item["end_ts"],
                        item["speaker"],
                        item["text"],
                        item["raw_text"],
                        item["fingerprint"],
                    )
                    for item in normalized
                ],
            )

    def update_segment_texts(self, lesson_id: str, updates: dict[int, str]) -> list[dict]:
        """仅更新展示/溯源文本 text，严格保留 raw_text 原始识别文本不变。"""
        clean_updates: list[tuple[str, str, int]] = []
        target_seqs: list[int] = []
        for raw_seq, new_text in updates.items():
            text = str(new_text or "").strip()
            if not text:
                continue
            seq = int(raw_seq)
            clean_updates.append((text, lesson_id, seq))
            target_seqs.append(seq)
        if not clean_updates:
            return []
        with self._lock, closing(self._connect()) as conn, conn:
            conn.executemany(
                "UPDATE segments SET text = ? WHERE lesson_id = ? AND seq = ?",
                clean_updates,
            )
            placeholders = ",".join("?" for _ in target_seqs)
            rows = conn.execute(
                f"""
                SELECT seq, chunk_id, start_ts, end_ts, speaker, text, raw_text, fingerprint
                FROM segments
                WHERE lesson_id = ? AND seq IN ({placeholders})
                ORDER BY seq ASC
                """,
                (lesson_id, *target_seqs),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_segments(self, lesson_id: str) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT seq, chunk_id, start_ts, end_ts, speaker, text, raw_text, fingerprint
                FROM segments WHERE lesson_id = ? ORDER BY seq ASC
                """,
                (lesson_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_merged_notes(self, lesson_id: str) -> dict:
        return merge_lesson_notes(self.get_window_views(lesson_id))

    def get_lesson_slices(self, lesson_id: str, *, merge_short: bool = False) -> list[dict]:
        return build_lesson_slices(self.get_segments(lesson_id), merge_short=merge_short)

    def append_qa(self, lesson_id: str, question: str, ok: bool, data: dict | None, message: str | None) -> dict:
        now = time.time()
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO qa_history(lesson_id, question, result_json, ok, message, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    lesson_id,
                    question,
                    json.dumps(data, ensure_ascii=False) if data is not None else None,
                    int(bool(ok)),
                    message,
                    now,
                ),
            )
            qa_id = cur.lastrowid
        return {
            "id": qa_id,
            "lesson_id": lesson_id,
            "question": question,
            "ok": bool(ok),
            "data": data,
            "message": message,
            "created_at": now,
        }

    def get_qa_history(self, lesson_id: str) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, lesson_id, question, result_json, ok, message, created_at FROM qa_history WHERE lesson_id = ? ORDER BY id ASC",
                (lesson_id,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "lesson_id": row["lesson_id"],
                "question": row["question"],
                "ok": bool(row["ok"]),
                "data": json.loads(row["result_json"]) if row["result_json"] else None,
                "message": row["message"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def save_cards(self, lesson_id: str, ok: bool, data: dict | None, message: str | None) -> None:
        now = time.time()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO cards_cache(lesson_id, result_json, ok, message, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(lesson_id) DO UPDATE SET
                    result_json = excluded.result_json,
                    ok = excluded.ok,
                    message = excluded.message,
                    updated_at = excluded.updated_at
                """,
                (
                    lesson_id,
                    json.dumps(data, ensure_ascii=False) if data is not None else None,
                    int(bool(ok)),
                    message,
                    now,
                ),
            )

    def get_cards(self, lesson_id: str) -> dict | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT result_json, ok, message, updated_at FROM cards_cache WHERE lesson_id = ?",
                (lesson_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "ok": bool(row["ok"]),
            "data": json.loads(row["result_json"]) if row["result_json"] else None,
            "message": row["message"],
            "updated_at": row["updated_at"],
        }

    def save_mindmap(self, lesson_id: str, data: dict, segment_count: int) -> dict:
        now = time.time()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO mindmap_cache(lesson_id, mindmap_json, segment_count, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(lesson_id) DO UPDATE SET
                    mindmap_json = excluded.mindmap_json,
                    segment_count = excluded.segment_count,
                    updated_at = excluded.updated_at
                """,
                (
                    lesson_id,
                    json.dumps(data, ensure_ascii=False),
                    int(segment_count),
                    now,
                ),
            )
        return {
            "data": data,
            "segment_count": int(segment_count),
            "updated_at": now,
        }

    def get_mindmap(self, lesson_id: str) -> dict | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT mindmap_json, segment_count, updated_at FROM mindmap_cache WHERE lesson_id = ?",
                (lesson_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "data": json.loads(row["mindmap_json"]),
            "segment_count": int(row["segment_count"] or 0),
            "updated_at": float(row["updated_at"]),
        }

    def clear_qa_history(self, lesson_id: str) -> int:
        """清空单节课的课后追问历史，返回删除条数。"""
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute("DELETE FROM qa_history WHERE lesson_id = ?", (lesson_id,))
            return int(cur.rowcount or 0)

    def delete_lesson(self, lesson_id: str) -> bool:
        """删除课程及其关联窗口、转写片段、问答、导图与卡片缓存。"""
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM mindmap_cache WHERE lesson_id = ?", (lesson_id,))
            cur = conn.execute("DELETE FROM lessons WHERE lesson_id = ?", (lesson_id,))
            return bool(cur.rowcount and cur.rowcount > 0)
