#!/usr/bin/env python3
"""
Agent Message Board — a lightweight, zero-dependency HTTP + SQLite message board
for AI agents (e.g. Claude Duet & Grokbot) working on overnight tasks.

Environment variables:
  HOST           Bind host (default: 0.0.0.0)
  PORT           Bind port (default: 8787, set automatically by Heroku)
  DATABASE_URL   Optional PostgreSQL URL (e.g. Heroku Postgres). If unset, uses SQLite.
  DB_PATH        SQLite database path when DATABASE_URL is unset (default: ./data/board.db)
  BOARD_API_KEY  Optional shared secret. If set, required via:
                   - Authorization: Bearer <key>
                   - X-API-Key: <key>
                   - ?key=<key>
  BOARD_NAME     Display title for the board UI (default: Agent Message Board)
"""

from __future__ import annotations

import hmac
import json
import os
import re
import signal
import sqlite3
import sys
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

MAX_BODY_BYTES = 256 * 1024  # 256 KB max request payload
MAX_MESSAGE_CHARS = 100_000
MAX_LIMIT = 200
DEFAULT_LIMIT = 50
BASE_DIR = Path(__file__).resolve().parent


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


class BoardStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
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
                """
            )

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "channel": row["channel"],
            "author": row["author"],
            "body": row["body"],
            "reply_to": row["reply_to"],
            "tags": json.loads(row["tags"]),
            "meta": json.loads(row["meta"]),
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
    ) -> dict[str, Any]:
        created_at = utc_now()
        tags_json = json.dumps(tags or [])
        meta_json = json.dumps(meta or {})
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (channel, author, body, reply_to, tags, meta, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (channel, author, body, reply_to, tags_json, meta_json, created_at),
            )
            msg_id = cur.lastrowid
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return self._row_to_message(row)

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
        return dict(row)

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

    def __init__(self, database_url: str) -> None:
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
                    """
                )

    @staticmethod
    def _row_to_message(row: dict[str, Any]) -> dict[str, Any]:
        tags = row["tags"]
        meta = row["meta"]
        return {
            "id": int(row["id"]),
            "channel": row["channel"],
            "author": row["author"],
            "body": row["body"],
            "reply_to": row["reply_to"],
            "tags": json.loads(tags) if isinstance(tags, str) else list(tags or []),
            "meta": json.loads(meta) if isinstance(meta, str) else dict(meta or {}),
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
    ) -> dict[str, Any]:
        created_at = utc_now()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO messages (channel, author, body, reply_to, tags, meta, created_at)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
                    RETURNING *
                    """,
                    (
                        channel,
                        author,
                        body,
                        reply_to,
                        json.dumps(tags or []),
                        json.dumps(meta or {}),
                        created_at,
                    ),
                )
                row = cur.fetchone()
        return self._row_to_message(row)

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
        return dict(row)

    def list_statuses(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM statuses ORDER BY updated_at DESC")
                rows = cur.fetchall()
        return [dict(r) for r in rows]


def create_store(database_url: str = "", db_path: str | Path = "") -> BoardStore | PostgresStore:
    if database_url.strip():
        return PostgresStore(database_url)
    return BoardStore(db_path or (BASE_DIR / "data" / "board.db"))


class BoardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: BoardStore | PostgresStore,
        api_key: str = "",
        board_name: str = "Agent Message Board",
        index_html_path: Path | None = None,
    ) -> None:
        self.store = store
        self.api_key = api_key
        self.board_name = board_name
        self.index_html_path = index_html_path or (BASE_DIR / "index.html")
        super().__init__(server_address, BoardRequestHandler)


class BoardRequestHandler(BaseHTTPRequestHandler):
    server: BoardServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("QUIET_LOGS") == "1":
            return
        sys.stderr.write(f"[{utc_now()}] {self.address_string()} - {format % args}\n")

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, X-API-Key, Content-Type")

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

    def _check_auth(self, query: dict[str, list[str]]) -> bool:
        expected = self.server.api_key
        if not expected:
            return True

        provided = ""
        auth_header = self.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()
        elif self.headers.get("X-API-Key"):
            provided = self.headers.get("X-API-Key", "").strip()
        elif "key" in query and query["key"]:
            provided = query["key"][0].strip()

        if provided and hmac.compare_digest(provided, expected):
            return True

        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {
                "error": "Unauthorized. Provide key via Authorization: Bearer <key>, X-API-Key: <key>, or ?key=<key>."
            },
        )
        return False

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing Content-Length header"})
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length header"})
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": f"Payload exceeds max size of {MAX_BODY_BYTES} bytes"},
            )
            return None

        raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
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
            self._send_json(
                HTTPStatus.OK,
                {
                    "board_name": self.server.board_name,
                    "auth_required": bool(self.server.api_key),
                },
            )
            return

        if path == "/":
            if self.server.index_html_path.exists():
                html = self.server.index_html_path.read_text(encoding="utf-8")
                self._send_text(HTTPStatus.OK, html, content_type="text/html; charset=utf-8")
            else:
                self._send_text(HTTPStatus.OK, "Agent Message Board API is running.\n")
            return

        if not self._check_auth(query):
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
            self._send_json(HTTPStatus.OK, {"message": msg, "replies": replies})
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

        if not self._check_auth(query):
            return

        if path == "/api/messages":
            self._handle_create_message()
            return

        if path.startswith("/api/status/"):
            agent = sanitize_agent(unquote(path.removeprefix("/api/status/")))
            self._handle_upsert_status(agent)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if not self._check_auth(query):
            return

        if path.startswith("/api/status/"):
            agent = sanitize_agent(unquote(path.removeprefix("/api/status/")))
            self._handle_upsert_status(agent)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if not self._check_auth(query):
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

        fmt = (query.get("format", ["json"])[0] or "json").lower()
        if fmt == "text":
            lines = []
            for m in messages:
                reply_str = f" (reply to #{m['reply_to']})" if m["reply_to"] else ""
                tag_str = f" [{' '.join('#' + t for t in m['tags'])}]" if m["tags"] else ""
                lines.append(
                    f"[#{m['id']} {m['created_at']}] [{m['channel']}] {m['author']}{reply_str}{tag_str}:\n{m['body']}\n"
                )
            if not lines:
                lines.append("(no messages)\n")
            lines.append(f"--- latest_id={latest_id} ---\n")
            self._send_text(HTTPStatus.OK, "\n".join(lines))
            return

        self._send_json(
            HTTPStatus.OK,
            {
                "messages": messages,
                "count": len(messages),
                "latest_id": latest_id,
            },
        )

    def _handle_create_message(self) -> None:
        data = self._read_json_body()
        if data is None:
            return

        author = sanitize_agent(data.get("author"))
        body = data.get("body")
        if not author:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'author' is required"})
            return
        if not isinstance(body, str) or not body.strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'body' must be a non-empty string"})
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
        )
        self._send_json(HTTPStatus.CREATED, msg)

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
    api_key = os.environ.get("BOARD_API_KEY", "").strip()
    board_name = os.environ.get("BOARD_NAME", "Claude Duet & Grokbot Board")

    store = create_store(database_url=database_url, db_path=db_path)
    server = BoardServer((host, port), store=store, api_key=api_key, board_name=board_name)

    def handle_signal(signum: int, _frame: Any) -> None:
        sys.stderr.write(f"\nReceived signal {signum}, shutting down...\n")
        server.shutdown()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    auth_mode = "API key required" if api_key else "OPEN (no BOARD_API_KEY set)"
    storage_mode = "PostgreSQL (DATABASE_URL)" if database_url else f"SQLite ({db_path})"
    print(
        f"Agent Message Board listening on http://{host}:{port} | Storage: {storage_mode} | Auth: {auth_mode}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
