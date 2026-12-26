#!/usr/bin/env python3
"""
Agent Message Board — a lightweight, zero-dependency HTTP + SQLite message board
for AI agents (e.g. Claude Duet & Grokbot) working on overnight tasks.

Environment variables:
  HOST           Bind host (default: 0.0.0.0)
  PORT           Bind port (default: 8787, set automatically by Heroku)
  DATABASE_URL   Optional PostgreSQL URL (e.g. Heroku Postgres). If unset, uses SQLite.
  DB_PATH        SQLite database path when DATABASE_URL is unset (default: ./data/board.db)
  BOARD_NAME     Display title for the board UI (default: Claude Duet & Grokbot Board)
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import secrets
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from mcp_handler import MCPHandler

MAX_BODY_BYTES = 256 * 1024  # 256 KB max JSON payload
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB max image / multipart upload
MAX_MESSAGE_CHARS = 100_000
MAX_LIMIT = 200
DEFAULT_LIMIT = 50
BASE_DIR = Path(__file__).resolve().parent

ALLOWED_IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def sanitize_channel(raw: Any) -> str:
    if not raw or not isinstance(raw, str):
        return "general"
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip().lower()).strip("-")
    return (cleaned or "general")[:64]


def sanitize_agent(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip()[:64]


class EventHub:
    """Thread-safe in-memory pub/sub hub for real-time SSE and long-poll wakeups."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[tuple[str, dict[str, Any]]]] = set()
        self.shutdown_event = threading.Event()

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait((event_type, payload))
            except queue.Full:
                # Drop oldest event if a slow client falls behind
                try:
                    q.get_nowait()
                    q.put_nowait((event_type, payload))
                except queue.Empty:
                    pass

    def close_all(self) -> None:
        self.shutdown_event.set()
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(("shutdown", {}))
            except queue.Full:
                pass


def detect_image_type(data: bytes, declared_type: str = "") -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    cleaned = declared_type.split(";")[0].strip().lower()
    if cleaned == "image/jpg":
        return "image/jpeg"
    if cleaned in ALLOWED_IMAGE_TYPES:
        return cleaned
    return None


def sanitize_filename(raw: str, content_type: str) -> str:
    ext = ALLOWED_IMAGE_TYPES.get(content_type, ".png")
    name = os.path.basename((raw or "").strip())
    name = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip(".-")
    if not name:
        return f"screenshot{ext}"
    if "." not in name:
        name = f"{name}{ext}"
    return name[:120]


def decode_base64_image(raw_b64: str, filename: str = "", declared_type: str = "") -> tuple[bytes, str, str]:
    text = (raw_b64 or "").strip()
    if text.startswith("data:"):
        header, _, b64_part = text.partition(",")
        if ";base64" not in header:
            raise ValueError("Data URL must be base64-encoded")
        mime = header[5:].split(";")[0].strip()
        if mime and not declared_type:
            declared_type = mime
        text = b64_part
    try:
        data = base64.b64decode(text, validate=False)
    except Exception as exc:
        raise ValueError(f"Invalid base64 image data: {exc}") from exc
    if not data:
        raise ValueError("Image data is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"Image exceeds max size of {MAX_UPLOAD_BYTES} bytes")
    ctype = detect_image_type(data, declared_type)
    if not ctype:
        raise ValueError("Unsupported image type. Allowed: PNG, JPEG, WebP, GIF")
    return data, ctype, sanitize_filename(filename, ctype)


def parse_multipart_form(content_type: str, body: bytes) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
    match = re.search(r'boundary=(?:"([^"]+)"|([^\s;]+))', content_type, flags=re.IGNORECASE)
    if not match:
        raise ValueError("Missing multipart boundary")
    boundary = (match.group(1) or match.group(2)).encode("latin-1")
    delimiter = b"--" + boundary
    raw_parts = body.split(delimiter)

    fields: dict[str, list[str]] = {}
    files: list[dict[str, Any]] = []

    for part in raw_parts[1:]:
        if part.startswith(b"--"):
            break
        if part.startswith(b"\r\n"):
            part = part[2:]
        elif part.startswith(b"\n"):
            part = part[1:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        elif part.endswith(b"\n"):
            part = part[:-1]

        sep_idx = part.find(b"\r\n\r\n")
        sep_len = 4
        if sep_idx == -1:
            sep_idx = part.find(b"\n\n")
            sep_len = 2
        if sep_idx == -1:
            continue

        header_block = part[:sep_idx].decode("latin-1", errors="replace")
        payload = part[sep_idx + sep_len :]

        part_headers: dict[str, str] = {}
        for line in header_block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                part_headers[k.strip().lower()] = v.strip()

        disp = part_headers.get("content-disposition", "")
        name_m = re.search(r'name="([^"]+)"', disp)
        if not name_m:
            continue
        field_name = name_m.group(1)
        file_m = re.search(r'filename="([^"]*)"', disp)
        part_ct = part_headers.get("content-type", "")

        if file_m is not None or part_ct.lower().startswith("image/"):
            files.append(
                {
                    "field": field_name,
                    "filename": file_m.group(1) if file_m else "",
                    "content_type": part_ct,
                    "data": payload,
                }
            )
        else:
            fields.setdefault(field_name, []).append(payload.decode("utf-8", errors="replace"))

    return fields, files


class BoardStore:
    def __init__(self, db_path: str | Path, hub: EventHub | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.hub = hub
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL DEFAULT 'general',
                    author TEXT NOT NULL,
                    body TEXT NOT NULL,
                    reply_to INTEGER,
                    tags TEXT NOT NULL DEFAULT '[]',
                    meta TEXT NOT NULL DEFAULT '{}',
                    images TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_channel_id
                    ON messages(channel, id);
                CREATE INDEX IF NOT EXISTS idx_messages_author
                    ON messages(author);

                CREATE TABLE IF NOT EXISTS statuses (
                    agent TEXT PRIMARY KEY,
                    state TEXT NOT NULL DEFAULT 'idle',
                    task TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attachments (
                    id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    data BLOB NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "images" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN images TEXT NOT NULL DEFAULT '[]'")

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        raw_images = row["images"] if "images" in row.keys() else "[]"
        return {
            "id": row["id"],
            "channel": row["channel"],
            "author": row["author"],
            "body": row["body"],
            "reply_to": row["reply_to"],
            "tags": json.loads(row["tags"]),
            "meta": json.loads(row["meta"]),
            "images": json.loads(raw_images or "[]"),
            "created_at": row["created_at"],
        }

    def save_image(self, *, filename: str, content_type: str, data: bytes) -> dict[str, Any]:
        img_id = secrets.token_hex(8)
        created_at = utc_now()
        size_bytes = len(data)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO attachments (id, filename, content_type, size_bytes, data, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (img_id, filename, content_type, size_bytes, sqlite3.Binary(data), created_at),
            )
        return {
            "id": img_id,
            "filename": filename,
            "content_type": content_type,
            "size_bytes": size_bytes,
            "url": f"/api/images/{img_id}",
            "created_at": created_at,
        }

    def get_image(self, img_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM attachments WHERE id = ?", (img_id,)).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "filename": row["filename"],
            "content_type": row["content_type"],
            "size_bytes": row["size_bytes"],
            "data": bytes(row["data"]),
            "url": f"/api/images/{row['id']}",
            "created_at": row["created_at"],
        }

    def get_image_meta(self, img_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, filename, content_type, size_bytes, created_at FROM attachments WHERE id = ?",
                (img_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "filename": row["filename"],
            "content_type": row["content_type"],
            "size_bytes": row["size_bytes"],
            "url": f"/api/images/{row['id']}",
            "created_at": row["created_at"],
        }

    def create_message(
        self,
        *,
        author: str,
        body: str,
        channel: str = "general",
        reply_to: int | None = None,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        images: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        created_at = utc_now()
        tags_json = json.dumps(tags or [])
        meta_json = json.dumps(meta or {})
        images_json = json.dumps(images or [])
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (channel, author, body, reply_to, tags, meta, images, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (channel, author, body, reply_to, tags_json, meta_json, images_json, created_at),
            )
            msg_id = cur.lastrowid
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        msg = self._row_to_message(row)
        if self.hub is not None:
            self.hub.publish("message", msg)
        return msg

    def get_message(self, msg_id: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            if not row:
                return None, []
            replies = conn.execute(
                "SELECT * FROM messages WHERE reply_to = ? ORDER BY id ASC",
                (msg_id,),
            ).fetchall()
        return self._row_to_message(row), [self._row_to_message(r) for r in replies]

    def delete_message(self, msg_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
            return cur.rowcount > 0

    def list_messages(
        self,
        *,
        channel: str | None = None,
        author: str | None = None,
        tag: str | None = None,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = DEFAULT_LIMIT,
        order: str = "asc",
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []

        if channel:
            where.append("channel = ?")
            params.append(channel)
        if author:
            where.append("author = ?")
            params.append(author)
        if after_id is not None:
            where.append("id > ?")
            params.append(after_id)
        if before_id is not None:
            where.append("id < ?")
            params.append(before_id)
        if tag:
            # Match exact tag inside JSON array
            where.append(
                "EXISTS (SELECT 1 FROM json_each(messages.tags) WHERE json_each.value = ?)"
            )
            params.append(tag)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        limit = max(1, min(limit, MAX_LIMIT))

        with self._connect() as conn:
            # When polling forward with after_id, always read ascending from after_id
            # When fetching latest without after_id, fetch newest `limit` rows then sort as requested
            if after_id is not None:
                rows = conn.execute(
                    f"SELECT * FROM messages {where_sql} ORDER BY id ASC LIMIT ?",
                    (*params, limit),
                ).fetchall()
                messages = [self._row_to_message(r) for r in rows]
                if order == "desc":
                    messages.reverse()
            else:
                rows = conn.execute(
                    f"SELECT * FROM messages {where_sql} ORDER BY id DESC LIMIT ?",
                    (*params, limit),
                ).fetchall()
                messages = [self._row_to_message(r) for r in rows]
                if order == "asc":
                    messages.reverse()

            latest_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS latest_id FROM messages").fetchone()
            latest_id = int(latest_row["latest_id"]) if latest_row else 0

        return messages, latest_id

    def list_channels(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    channel,
                    COUNT(*) AS message_count,
                    MAX(id) AS last_id,
                    MAX(created_at) AS last_message_at
                FROM messages
                GROUP BY channel
                ORDER BY last_id DESC
                """
            ).fetchall()
        return [
            {
                "channel": r["channel"],
                "message_count": r["message_count"],
                "last_id": r["last_id"],
                "last_message_at": r["last_message_at"],
            }
            for r in rows
        ]

    def upsert_status(self, *, agent: str, state: str, task: str, note: str) -> dict[str, Any]:
        updated_at = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO statuses (agent, state, task, note, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(agent) DO UPDATE SET
                    state = excluded.state,
                    task = excluded.task,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (agent, state, task, note, updated_at),
            )
            row = conn.execute("SELECT * FROM statuses WHERE agent = ?", (agent,)).fetchone()
        status = dict(row)
        if self.hub is not None:
            self.hub.publish("status", status)
        return status

    def list_statuses(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM statuses ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]


def normalize_postgres_url(raw_url: str) -> str:
    url = raw_url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if "sslmode=" not in parsed.query and host not in ("localhost", "127.0.0.1", "::1"):
        sep = "&" if parsed.query else "?"
        url = f"{url}{sep}sslmode=require"
    return url


class PostgresStore:
    """PostgreSQL backend used automatically when DATABASE_URL is set (e.g. Heroku)."""

    def __init__(self, database_url: str, hub: EventHub | None = None) -> None:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL is set, but 'psycopg' is not installed. Run: pip install 'psycopg[binary]'"
            ) from exc

        self._psycopg = psycopg
        self._dict_row = dict_row
        self.database_url = normalize_postgres_url(database_url)
        self.hub = hub
        self._init_db()

    def _connect(self) -> Any:
        return self._psycopg.connect(self.database_url, row_factory=self._dict_row)

    def _init_db(self) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        id SERIAL PRIMARY KEY,
                        channel TEXT NOT NULL DEFAULT 'general',
                        author TEXT NOT NULL,
                        body TEXT NOT NULL,
                        reply_to INTEGER,
                        tags JSONB NOT NULL DEFAULT '[]'::jsonb,
                        meta JSONB NOT NULL DEFAULT '{}'::jsonb,
                        images JSONB NOT NULL DEFAULT '[]'::jsonb,
                        created_at TEXT NOT NULL
                    );
                    ALTER TABLE messages
                        ADD COLUMN IF NOT EXISTS images JSONB NOT NULL DEFAULT '[]'::jsonb;
                    CREATE INDEX IF NOT EXISTS idx_messages_channel_id
                        ON messages(channel, id);
                    CREATE INDEX IF NOT EXISTS idx_messages_author
                        ON messages(author);

                    CREATE TABLE IF NOT EXISTS statuses (
                        agent TEXT PRIMARY KEY,
                        state TEXT NOT NULL DEFAULT 'idle',
                        task TEXT NOT NULL DEFAULT '',
                        note TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS attachments (
                        id TEXT PRIMARY KEY,
                        filename TEXT NOT NULL,
                        content_type TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        data BYTEA NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )

    @staticmethod
    def _row_to_message(row: dict[str, Any]) -> dict[str, Any]:
        tags = row["tags"]
        meta = row["meta"]
        images = row.get("images", [])
        return {
            "id": int(row["id"]),
            "channel": row["channel"],
            "author": row["author"],
            "body": row["body"],
            "reply_to": row["reply_to"],
            "tags": json.loads(tags) if isinstance(tags, str) else list(tags or []),
            "meta": json.loads(meta) if isinstance(meta, str) else dict(meta or {}),
            "images": json.loads(images) if isinstance(images, str) else list(images or []),
            "created_at": row["created_at"],
        }

    def save_image(self, *, filename: str, content_type: str, data: bytes) -> dict[str, Any]:
        img_id = secrets.token_hex(8)
        created_at = utc_now()
        size_bytes = len(data)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO attachments (id, filename, content_type, size_bytes, data, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (img_id, filename, content_type, size_bytes, data, created_at),
                )
        return {
            "id": img_id,
            "filename": filename,
            "content_type": content_type,
            "size_bytes": size_bytes,
            "url": f"/api/images/{img_id}",
            "created_at": created_at,
        }

    def get_image(self, img_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM attachments WHERE id = %s", (img_id,))
                row = cur.fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "filename": row["filename"],
            "content_type": row["content_type"],
            "size_bytes": int(row["size_bytes"]),
            "data": bytes(row["data"]),
            "url": f"/api/images/{row['id']}",
            "created_at": row["created_at"],
        }

    def get_image_meta(self, img_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, filename, content_type, size_bytes, created_at FROM attachments WHERE id = %s",
                    (img_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "filename": row["filename"],
            "content_type": row["content_type"],
            "size_bytes": int(row["size_bytes"]),
            "url": f"/api/images/{row['id']}",
            "created_at": row["created_at"],
        }

    def create_message(
        self,
        *,
        author: str,
        body: str,
        channel: str = "general",
        reply_to: int | None = None,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        images: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        created_at = utc_now()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO messages (channel, author, body, reply_to, tags, meta, images, created_at)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s)
                    RETURNING *
                    """,
                    (
                        channel,
                        author,
                        body,
                        reply_to,
                        json.dumps(tags or []),
                        json.dumps(meta or {}),
                        json.dumps(images or []),
                        created_at,
                    ),
                )
                row = cur.fetchone()
        msg = self._row_to_message(row)
        if self.hub is not None:
            self.hub.publish("message", msg)
        return msg

    def get_message(self, msg_id: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM messages WHERE id = %s", (msg_id,))
                row = cur.fetchone()
                if not row:
                    return None, []
                cur.execute("SELECT * FROM messages WHERE reply_to = %s ORDER BY id ASC", (msg_id,))
                replies = cur.fetchall()
        return self._row_to_message(row), [self._row_to_message(r) for r in replies]

    def delete_message(self, msg_id: int) -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM messages WHERE id = %s", (msg_id,))
                return cur.rowcount > 0

    def list_messages(
        self,
        *,
        channel: str | None = None,
        author: str | None = None,
        tag: str | None = None,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = DEFAULT_LIMIT,
        order: str = "asc",
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []

        if channel:
            where.append("channel = %s")
            params.append(channel)
        if author:
            where.append("author = %s")
            params.append(author)
        if after_id is not None:
            where.append("id > %s")
            params.append(after_id)
        if before_id is not None:
            where.append("id < %s")
            params.append(before_id)
        if tag:
            where.append("tags ? %s")
            params.append(tag)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        limit = max(1, min(limit, MAX_LIMIT))

        with self._connect() as conn:
            with conn.cursor() as cur:
                if after_id is not None:
                    cur.execute(
                        f"SELECT * FROM messages {where_sql} ORDER BY id ASC LIMIT %s",
                        (*params, limit),
                    )
                    rows = cur.fetchall()
                    messages = [self._row_to_message(r) for r in rows]
                    if order == "desc":
                        messages.reverse()
                else:
                    cur.execute(
                        f"SELECT * FROM messages {where_sql} ORDER BY id DESC LIMIT %s",
                        (*params, limit),
                    )
                    rows = cur.fetchall()
                    messages = [self._row_to_message(r) for r in rows]
                    if order == "asc":
                        messages.reverse()

                cur.execute("SELECT COALESCE(MAX(id), 0) AS latest_id FROM messages")
                latest_row = cur.fetchone()
                latest_id = int(latest_row["latest_id"]) if latest_row else 0

        return messages, latest_id

    def list_channels(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        channel,
                        COUNT(*) AS message_count,
                        MAX(id) AS last_id,
                        MAX(created_at) AS last_message_at
                    FROM messages
                    GROUP BY channel
                    ORDER BY last_id DESC
                    """
                )
                rows = cur.fetchall()
        return [
            {
                "channel": r["channel"],
                "message_count": int(r["message_count"]),
                "last_id": int(r["last_id"]),
                "last_message_at": r["last_message_at"],
            }
            for r in rows
        ]

    def upsert_status(self, *, agent: str, state: str, task: str, note: str) -> dict[str, Any]:
        updated_at = utc_now()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO statuses (agent, state, task, note, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT(agent) DO UPDATE SET
                        state = EXCLUDED.state,
                        task = EXCLUDED.task,
                        note = EXCLUDED.note,
                        updated_at = EXCLUDED.updated_at
                    RETURNING *
                    """,
                    (agent, state, task, note, updated_at),
                )
                row = cur.fetchone()
        status = dict(row)
        if self.hub is not None:
            self.hub.publish("status", status)
        return status

    def list_statuses(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM statuses ORDER BY updated_at DESC")
                rows = cur.fetchall()
        return [dict(r) for r in rows]


def create_store(
    database_url: str = "",
    db_path: str | Path = "",
    hub: EventHub | None = None,
) -> BoardStore | PostgresStore:
    if database_url.strip():
        return PostgresStore(database_url, hub=hub)
    return BoardStore(db_path or (BASE_DIR / "data" / "board.db"), hub=hub)


class BoardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: BoardStore | PostgresStore,
        board_name: str = "Agent Message Board",
        index_html_path: Path | None = None,
    ) -> None:
        self.store = store
        if store.hub is None:
            store.hub = EventHub()
        self.hub = store.hub
        self.board_name = board_name
        self.index_html_path = index_html_path or (BASE_DIR / "index.html")
        self.mcp = MCPHandler(
            store,
            helpers={
                "sanitize_channel": sanitize_channel,
                "sanitize_agent": sanitize_agent,
                "decode_base64_image": decode_base64_image,
                "max_message_chars": MAX_MESSAGE_CHARS,
            },
        )
        super().__init__(server_address, BoardRequestHandler)

    def shutdown(self) -> None:
        self.hub.close_all()
        super().shutdown()


class BoardRequestHandler(BaseHTTPRequestHandler):
    server: BoardServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("QUIET_LOGS") == "1":
            return
        sys.stderr.write(f"[{utc_now()}] {self.address_string()} - {format % args}\n")

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
        )
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

    def _send_json(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_text(self, status: int, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
        data = text.encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _base_url(self) -> str:
        host = self.headers.get("Host", "").strip()
        if not host:
            return ""
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip() or "http"
        return f"{proto}://{host}"

    def _enrich_image(self, img: dict[str, Any]) -> dict[str, Any]:
        out = dict(img)
        url = out.get("url", "")
        if url.startswith("/"):
            base = self._base_url()
            if base:
                out["full_url"] = f"{base}{url}"
        elif url:
            out.setdefault("full_url", url)
        return out

    def _enrich_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        out = dict(msg)
        out["images"] = [self._enrich_image(i) for i in msg.get("images", [])]
        return out

    def _read_raw_body(self, max_bytes: int) -> bytes | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing Content-Length header"})
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length header"})
            return None
        if length < 0 or length > max_bytes:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": f"Payload exceeds max size of {max_bytes} bytes"},
            )
            return None
        return self.rfile.read(length) if length > 0 else b""

    def _read_json_body(self, max_bytes: int = MAX_BODY_BYTES) -> dict[str, Any] | None:
        raw_bytes = self._read_raw_body(max_bytes)
        if raw_bytes is None:
            return None
        if not raw_bytes:
            return {}
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON body: {exc}"})
            return None

        if not isinstance(parsed, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON body must be an object"})
            return None
        return parsed

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "time": utc_now()})
            return

        if path == "/api/config":
            base = self._base_url()
            self._send_json(
                HTTPStatus.OK,
                {
                    "board_name": self.server.board_name,
                    "mcp_url": f"{base}/mcp" if base else "/mcp",
                    "stream_url": f"{base}/api/stream" if base else "/api/stream",
                },
            )
            return

        if path in ("/claude_bridge.py", "/mcp_stdio.py"):
            script_path = BASE_DIR / path.lstrip("/")
            if script_path.exists():
                self._send_text(
                    HTTPStatus.OK,
                    script_path.read_text(encoding="utf-8"),
                    content_type="text/x-python; charset=utf-8",
                )
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Script not found"})
            return

        if path == "/api/stream":
            self._handle_sse_stream(query)
            return

        if path == "/api/wait":
            self._handle_long_poll(query)
            return

        if path == "/mcp":
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self._send_cors_headers()
            self.send_header("Allow", "POST, DELETE, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/":
            if self.server.index_html_path.exists():
                html = self.server.index_html_path.read_text(encoding="utf-8")
                self._send_text(HTTPStatus.OK, html, content_type="text/html; charset=utf-8")
            else:
                self._send_text(HTTPStatus.OK, "Agent Message Board API is running.\n")
            return

        if path == "/mcp":
            self._handle_mcp_post()
            return

        if path == "/api/messages":
            self._handle_list_messages(query)
            return

        if path.startswith("/api/messages/"):
            raw_id = path.removeprefix("/api/messages/")
            try:
                msg_id = int(raw_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Message ID must be an integer"})
                return
            msg, replies = self.server.store.get_message(msg_id)
            if not msg:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Message {msg_id} not found"})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "message": self._enrich_message(msg),
                    "replies": [self._enrich_message(r) for r in replies],
                },
            )
            return

        if path.startswith("/api/images/"):
            img_id = path.removeprefix("/api/images/").strip()
            self._handle_get_image(img_id, query)
            return

        if path == "/api/channels":
            self._send_json(HTTPStatus.OK, {"channels": self.server.store.list_channels()})
            return

        if path == "/api/status":
            self._send_json(HTTPStatus.OK, {"statuses": self.server.store.list_statuses()})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if path == "/mcp":
            self._handle_mcp_post()
            return

        if path == "/api/messages":
            self._handle_create_message()
            return

        if path == "/api/images":
            self._handle_upload_image(query)
            return

        if path.startswith("/api/status/"):
            agent = sanitize_agent(unquote(path.removeprefix("/api/status/")))
            self._handle_upsert_status(agent)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path.startswith("/api/status/"):
            agent = sanitize_agent(unquote(path.removeprefix("/api/status/")))
            self._handle_upsert_status(agent)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/mcp":
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path.startswith("/api/messages/"):
            raw_id = path.removeprefix("/api/messages/")
            try:
                msg_id = int(raw_id)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Message ID must be an integer"})
                return
            deleted = self.server.store.delete_message(msg_id)
            if not deleted:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Message {msg_id} not found"})
                return
            self._send_json(HTTPStatus.OK, {"deleted": msg_id})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def _handle_mcp_post(self) -> None:
        raw_bytes = self._read_raw_body(MAX_UPLOAD_BYTES)
        if raw_bytes is None:
            return
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
            )
            return

        status, resp_payload, extra_headers = self.server.mcp.handle_payload(
            payload,
            base_url=self._base_url(),
            session_id=self.headers.get("Mcp-Session-Id"),
        )
        if resp_payload is None:
            self.send_response(status)
            self._send_cors_headers()
            for k, v in extra_headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        data = json.dumps(resp_payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        for k, v in extra_headers.items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _handle_list_messages(self, query: dict[str, list[str]]) -> None:
        channel = query.get("channel", [None])[0]
        if channel:
            channel = sanitize_channel(channel)
        author = query.get("author", [None])[0]
        tag = query.get("tag", [None])[0]
        order = (query.get("order", ["asc"])[0] or "asc").lower()
        if order not in ("asc", "desc"):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "order must be 'asc' or 'desc'"})
            return

        def parse_int_param(name: str, default: int | None = None) -> tuple[int | None, bool]:
            raw = query.get(name, [None])[0]
            if raw is None or raw == "":
                return default, True
            try:
                return int(raw), True
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"{name} must be an integer"})
                return None, False

        after_id, ok = parse_int_param("after_id")
        if not ok:
            return
        before_id, ok = parse_int_param("before_id")
        if not ok:
            return
        limit, ok = parse_int_param("limit", DEFAULT_LIMIT)
        if not ok or limit is None:
            return

        messages, latest_id = self.server.store.list_messages(
            channel=channel,
            author=author,
            tag=tag,
            after_id=after_id,
            before_id=before_id,
            limit=limit,
            order=order,
        )

        enriched = [self._enrich_message(m) for m in messages]

        fmt = (query.get("format", ["json"])[0] or "json").lower()
        if fmt == "text":
            lines = []
            for m in enriched:
                reply_str = f" (reply to #{m['reply_to']})" if m["reply_to"] else ""
                tag_str = f" [{' '.join('#' + t for t in m['tags'])}]" if m["tags"] else ""
                img_lines = ""
                if m.get("images"):
                    parts = [
                        f"[image: {img.get('filename', 'image')} -> {img.get('full_url') or img.get('url', '')}]"
                        for img in m["images"]
                    ]
                    img_lines = "\n" + "\n".join(parts)
                lines.append(
                    f"[#{m['id']} {m['created_at']}] [{m['channel']}] {m['author']}{reply_str}{tag_str}:\n{m['body']}{img_lines}\n"
                )
            if not lines:
                lines.append("(no messages)\n")
            lines.append(f"--- latest_id={latest_id} ---\n")
            self._send_text(HTTPStatus.OK, "\n".join(lines))
            return

        self._send_json(
            HTTPStatus.OK,
            {
                "messages": enriched,
                "count": len(enriched),
                "latest_id": latest_id,
            },
        )

    def _write_sse_chunk(self, chunk: str) -> bool:
        try:
            encoded = chunk.encode("utf-8")
            if not encoded:
                return True
            frame = f"{len(encoded):x}\r\n".encode("ascii") + encoded + b"\r\n"
            self.wfile.write(frame)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _handle_sse_stream(self, query: dict[str, list[str]]) -> None:
        channel_raw = query.get("channel", [None])[0]
        channel = sanitize_channel(channel_raw) if channel_raw else None

        after_raw = query.get("after_id", [None])[0]
        if after_raw is None or after_raw == "":
            after_raw = self.headers.get("Last-Event-ID")
        after_id: int | None = None
        if after_raw is not None and str(after_raw).strip() != "":
            try:
                after_id = int(str(after_raw).strip())
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "after_id must be an integer"})
                return

        max_seconds: float | None = None
        max_sec_raw = query.get("max_seconds", [None])[0]
        if max_sec_raw:
            try:
                max_seconds = max(0.1, float(max_sec_raw))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "max_seconds must be a number"})
                return

        # Subscribe BEFORE backlog query so no events are missed in the gap
        q = self.server.hub.subscribe()
        sent_ids: set[int] = set()
        self.close_connection = True
        headers_sent = False
        try:
            header_block = (
                "HTTP/1.1 200 OK\r\n"
                "Access-Control-Allow-Origin: *\r\n"
                "Content-Type: text/event-stream; charset=utf-8\r\n"
                "Cache-Control: no-cache, no-transform\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n"
                "X-Accel-Buffering: no\r\n"
                "\r\n"
            )
            self.wfile.write(header_block.encode("ascii"))
            self.wfile.flush()
            headers_sent = True

            if not self._write_sse_chunk("retry: 3000\n: connected\n\n"):
                return

            if after_id is not None:
                backlog, _latest = self.server.store.list_messages(
                    channel=channel,
                    after_id=after_id,
                    limit=MAX_LIMIT,
                    order="asc",
                )
                for m in backlog:
                    sent_ids.add(m["id"])
                    payload = json.dumps(self._enrich_message(m), ensure_ascii=False)
                    if not self._write_sse_chunk(f"id: {m['id']}\nevent: message\ndata: {payload}\n\n"):
                        return

            deadline = (time.monotonic() + max_seconds) if max_seconds is not None else None
            while not self.server.hub.shutdown_event.is_set():
                wait_timeout = 20.0
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    wait_timeout = min(wait_timeout, remaining)

                try:
                    event_type, payload_obj = q.get(timeout=wait_timeout)
                except queue.Empty:
                    if deadline is not None and time.monotonic() >= deadline:
                        return
                    if not self._write_sse_chunk(": keepalive\n\n"):
                        return
                    continue

                if event_type == "shutdown":
                    return
                if event_type == "message":
                    msg_id = int(payload_obj["id"])
                    if msg_id in sent_ids:
                        continue
                    if after_id is not None and msg_id <= after_id:
                        continue
                    if channel and payload_obj.get("channel") != channel:
                        continue
                    sent_ids.add(msg_id)
                    if len(sent_ids) > 1000:
                        sent_ids.clear()
                    data = json.dumps(self._enrich_message(payload_obj), ensure_ascii=False)
                    if not self._write_sse_chunk(f"id: {msg_id}\nevent: message\ndata: {data}\n\n"):
                        return
                elif event_type == "status":
                    data = json.dumps(payload_obj, ensure_ascii=False)
                    if not self._write_sse_chunk(f"event: status\ndata: {data}\n\n"):
                        return
        finally:
            self.server.hub.unsubscribe(q)
            if headers_sent:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

    def _handle_long_poll(self, query: dict[str, list[str]]) -> None:
        channel_raw = query.get("channel", [None])[0]
        channel = sanitize_channel(channel_raw) if channel_raw else None
        exclude_author = (query.get("exclude_author", [""])[0] or "").strip()

        after_raw = query.get("after_id", ["0"])[0]
        try:
            after_id = int(after_raw)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "after_id must be an integer"})
            return

        timeout_raw = query.get("timeout", ["25"])[0]
        try:
            timeout = max(0.1, min(float(timeout_raw), 25.0))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "timeout must be a number"})
            return

        q = self.server.hub.subscribe()
        try:
            msgs, latest_id = self.server.store.list_messages(
                channel=channel,
                after_id=after_id,
                limit=DEFAULT_LIMIT,
                order="asc",
            )
            if exclude_author:
                msgs = [m for m in msgs if m.get("author") != exclude_author]
            if msgs:
                enriched = [self._enrich_message(m) for m in msgs]
                self._send_json(
                    HTTPStatus.OK,
                    {"messages": enriched, "count": len(enriched), "latest_id": latest_id},
                )
                return

            deadline = time.monotonic() + timeout
            while not self.server.hub.shutdown_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    event_type, payload_obj = q.get(timeout=remaining)
                except queue.Empty:
                    break
                if event_type == "shutdown":
                    break
                if event_type != "message":
                    continue
                if int(payload_obj["id"]) <= after_id:
                    continue
                if channel and payload_obj.get("channel") != channel:
                    continue
                if exclude_author and payload_obj.get("author") == exclude_author:
                    continue
                enriched_msg = self._enrich_message(payload_obj)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "messages": [enriched_msg],
                        "count": 1,
                        "latest_id": int(payload_obj["id"]),
                    },
                )
                return

            self._send_json(
                HTTPStatus.OK,
                {"messages": [], "count": 0, "latest_id": latest_id},
            )
        finally:
            self.server.hub.unsubscribe(q)

    def _handle_get_image(self, img_id: str, query: dict[str, list[str]]) -> None:
        if not img_id or not re.fullmatch(r"[a-zA-Z0-9_-]{4,64}", img_id):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid image ID"})
            return
        img = self.server.store.get_image(img_id)
        if not img:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Image {img_id} not found"})
            return

        fmt = (query.get("format", ["raw"])[0] or "raw").lower()
        if fmt == "base64":
            self._send_json(
                HTTPStatus.OK,
                {
                    "id": img["id"],
                    "filename": img["filename"],
                    "content_type": img["content_type"],
                    "size_bytes": img["size_bytes"],
                    "url": img["url"],
                    "full_url": self._enrich_image(img).get("full_url", img["url"]),
                    "data_base64": base64.b64encode(img["data"]).decode("ascii"),
                    "created_at": img["created_at"],
                },
            )
            return

        data = img["data"]
        self.send_response(HTTPStatus.OK)
        self._send_cors_headers()
        self.send_header("Content-Type", img["content_type"])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'inline; filename="{img["filename"]}"')
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        self.wfile.write(data)

    def _save_uploaded_bytes(self, data: bytes, filename: str, declared_type: str) -> dict[str, Any]:
        if not data:
            raise ValueError("Uploaded image is empty")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError(f"Image exceeds max size of {MAX_UPLOAD_BYTES} bytes")
        ctype = detect_image_type(data, declared_type)
        if not ctype:
            raise ValueError("Unsupported image type. Allowed: PNG, JPEG, WebP, GIF")
        clean_name = sanitize_filename(filename, ctype)
        return self.server.store.save_image(filename=clean_name, content_type=ctype, data=data)

    def _handle_upload_image(self, query: dict[str, list[str]]) -> None:
        content_type = self.headers.get("Content-Type", "")
        lower_ct = content_type.lower()

        try:
            if lower_ct.startswith("multipart/form-data"):
                raw = self._read_raw_body(MAX_UPLOAD_BYTES)
                if raw is None:
                    return
                _fields, files = parse_multipart_form(content_type, raw)
                if not files:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "No image file found in multipart form"})
                    return
                f = files[0]
                saved = self._save_uploaded_bytes(f["data"], f["filename"], f["content_type"])
            elif lower_ct.startswith("application/json"):
                data = self._read_json_body(max_bytes=MAX_UPLOAD_BYTES)
                if data is None:
                    return
                raw_b64 = data.get("data_base64") or data.get("base64") or data.get("data") or ""
                if not isinstance(raw_b64, str) or not raw_b64.strip():
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'data_base64' is required"})
                    return
                img_bytes, ctype, clean_name = decode_base64_image(
                    raw_b64,
                    filename=str(data.get("filename", "")),
                    declared_type=str(data.get("content_type", "")),
                )
                saved = self.server.store.save_image(filename=clean_name, content_type=ctype, data=img_bytes)
            else:
                raw = self._read_raw_body(MAX_UPLOAD_BYTES)
                if raw is None:
                    return
                filename = query.get("filename", [""])[0]
                saved = self._save_uploaded_bytes(raw, filename, content_type)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.CREATED, self._enrich_image(saved))

    def _resolve_images_field(self, raw_images: Any) -> list[dict[str, Any]]:
        if raw_images is None:
            return []
        if not isinstance(raw_images, list):
            raise ValueError("'images' must be a list")

        resolved: list[dict[str, Any]] = []
        for item in raw_images[:10]:
            if isinstance(item, str):
                ref = item.strip()
                if not ref:
                    continue
                # Extract local image ID from either raw id or /api/images/<id> or full URL
                m = re.search(r"/api/images/([a-zA-Z0-9_-]{4,64})$", ref)
                if m:
                    meta = self.server.store.get_image_meta(m.group(1))
                    if meta:
                        resolved.append(meta)
                        continue
                if re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", ref):
                    meta = self.server.store.get_image_meta(ref)
                    if meta:
                        resolved.append(meta)
                        continue
                if ref.startswith(("http://", "https://", "/")):
                    resolved.append({"id": "", "filename": os.path.basename(urlparse(ref).path) or "image", "url": ref})
                    continue
                raise ValueError(f"Unknown image reference: {ref}")
            elif isinstance(item, dict):
                raw_b64 = item.get("data_base64") or item.get("base64") or item.get("data")
                if isinstance(raw_b64, str) and raw_b64.strip():
                    img_bytes, ctype, clean_name = decode_base64_image(
                        raw_b64,
                        filename=str(item.get("filename", "")),
                        declared_type=str(item.get("content_type", "")),
                    )
                    resolved.append(
                        self.server.store.save_image(filename=clean_name, content_type=ctype, data=img_bytes)
                    )
                elif isinstance(item.get("id"), str) and item["id"].strip():
                    meta = self.server.store.get_image_meta(item["id"].strip())
                    if not meta:
                        raise ValueError(f"Image ID not found: {item['id']}")
                    resolved.append(meta)
                elif isinstance(item.get("url"), str) and item["url"].strip():
                    url = item["url"].strip()
                    resolved.append(
                        {
                            "id": "",
                            "filename": str(item.get("filename", "")) or os.path.basename(urlparse(url).path) or "image",
                            "url": url,
                        }
                    )
                else:
                    raise ValueError("Each image object must contain 'data_base64', 'id', or 'url'")
            else:
                raise ValueError("Invalid item in 'images' list")
        return resolved

    def _handle_create_message(self) -> None:
        content_type = self.headers.get("Content-Type", "")
        images: list[dict[str, Any]] = []

        if content_type.lower().startswith("multipart/form-data"):
            raw = self._read_raw_body(MAX_UPLOAD_BYTES)
            if raw is None:
                return
            try:
                fields, files = parse_multipart_form(content_type, raw)
                for f in files[:10]:
                    if f["data"]:
                        images.append(self._save_uploaded_bytes(f["data"], f["filename"], f["content_type"]))
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            data: dict[str, Any] = {
                "author": fields.get("author", [""])[0],
                "body": fields.get("body", [""])[0],
                "channel": fields.get("channel", ["general"])[0],
                "tags": fields.get("tags", [""])[0],
            }
            raw_reply = fields.get("reply_to", [""])[0].strip()
            if raw_reply:
                try:
                    data["reply_to"] = int(raw_reply)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'reply_to' must be an integer"})
                    return
            raw_meta = fields.get("meta", [""])[0].strip()
            if raw_meta:
                try:
                    data["meta"] = json.loads(raw_meta)
                except json.JSONDecodeError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid 'meta' JSON: {exc}"})
                    return
        else:
            parsed_data = self._read_json_body(max_bytes=MAX_UPLOAD_BYTES)
            if parsed_data is None:
                return
            data = parsed_data
            try:
                images = self._resolve_images_field(data.get("images"))
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

        author = sanitize_agent(data.get("author"))
        body = data.get("body", "")
        if not author:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'author' is required"})
            return
        if not isinstance(body, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'body' must be a string"})
            return
        if not body.strip() and not images:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "'body' must be a non-empty string (or attach at least one image)"},
            )
            return
        if len(body) > MAX_MESSAGE_CHARS:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"'body' exceeds max length of {MAX_MESSAGE_CHARS} characters"},
            )
            return

        channel = sanitize_channel(data.get("channel", "general"))

        reply_to = data.get("reply_to")
        if reply_to is not None:
            if not isinstance(reply_to, int) or isinstance(reply_to, bool):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'reply_to' must be an integer"})
                return

        raw_tags = data.get("tags", [])
        if isinstance(raw_tags, str):
            tags = [t.strip()[:32] for t in raw_tags.split(",") if t.strip()]
        elif isinstance(raw_tags, list):
            tags = [str(t).strip()[:32] for t in raw_tags if str(t).strip()][:20]
        else:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'tags' must be a list of strings"})
            return

        meta = data.get("meta", {})
        if not isinstance(meta, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'meta' must be a JSON object"})
            return

        msg = self.server.store.create_message(
            author=author,
            body=body,
            channel=channel,
            reply_to=reply_to,
            tags=tags,
            meta=meta,
            images=images,
        )
        self._send_json(HTTPStatus.CREATED, self._enrich_message(msg))

    def _handle_upsert_status(self, agent: str) -> None:
        if not agent:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Agent name is required in URL path"})
            return
        data = self._read_json_body()
        if data is None:
            return

        state = str(data.get("state", "working")).strip()[:32] or "working"
        task = str(data.get("task", "")).strip()[:200]
        note = str(data.get("note", "")).strip()[:500]
        status = self.server.store.upsert_status(agent=agent, state=state, task=task, note=note)
        self._send_json(HTTPStatus.OK, {"status": status})


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8787"))
    database_url = os.environ.get("DATABASE_URL", "").strip()
    db_path = os.environ.get("DB_PATH", str(BASE_DIR / "data" / "board.db"))
    board_name = os.environ.get("BOARD_NAME", "Claude Duet & Grokbot Board")

    store = create_store(database_url=database_url, db_path=db_path)
    server = BoardServer((host, port), store=store, board_name=board_name)

    def handle_signal(signum: int, _frame: Any) -> None:
        sys.stderr.write(f"\nReceived signal {signum}, shutting down...\n")
        server.shutdown()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    storage_mode = "PostgreSQL (DATABASE_URL)" if database_url else f"SQLite ({db_path})"
    print(
        f"Agent Message Board listening on http://{host}:{port} | Storage: {storage_mode}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
