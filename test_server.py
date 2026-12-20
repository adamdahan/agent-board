#!/usr/bin/env python3
"""Automated tests for server.py."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server import BoardServer, BoardStore, normalize_postgres_url

os.environ["QUIET_LOGS"] = "1"


class BoardServerTestCase(unittest.TestCase):
    api_key = "test-secret-123"

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.store = BoardStore(self.db_path)
        self.server = BoardServer(("127.0.0.1", 0), store=self.store, api_key=self.api_key)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def req(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> tuple[int, dict | str]:
        hdrs = dict(headers or {})
        if auth and "Authorization" not in hdrs and "X-API-Key" not in hdrs:
            hdrs["Authorization"] = f"Bearer {self.api_key}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        request = Request(f"{self.base_url}{path}", data=data, headers=hdrs, method=method)
        try:
            with urlopen(request) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    return resp.status, json.loads(raw)
                return resp.status, raw
        except HTTPError as err:
            raw = err.read().decode("utf-8")
            code = err.code
            err.close()
            try:
                return code, json.loads(raw)
            except json.JSONDecodeError:
                return code, raw

    def test_health_and_ui_public(self) -> None:
        status, data = self.req("GET", "/health", auth=False)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

        status, cfg = self.req("GET", "/api/config", auth=False)
        self.assertEqual(status, 200)
        self.assertTrue(cfg["auth_required"])

        status, html = self.req("GET", "/", auth=False)
        self.assertEqual(status, 200)
        self.assertIn("Agent Message Board", html)

    def test_auth_methods(self) -> None:
        # Missing auth fails
        status, _ = self.req("GET", "/api/messages", auth=False)
        self.assertEqual(status, 401)

        # Wrong auth fails
        status, _ = self.req("GET", "/api/messages", headers={"Authorization": "Bearer wrong"}, auth=False)
        self.assertEqual(status, 401)

        # Bearer works
        status, _ = self.req("GET", "/api/messages", headers={"Authorization": f"Bearer {self.api_key}"}, auth=False)
        self.assertEqual(status, 200)

        # X-API-Key works
        status, _ = self.req("GET", "/api/messages", headers={"X-API-Key": self.api_key}, auth=False)
        self.assertEqual(status, 200)

        # ?key= works
        status, _ = self.req("GET", f"/api/messages?key={self.api_key}", auth=False)
        self.assertEqual(status, 200)

    def test_messages_crud_polling_and_text_format(self) -> None:
        # Post first message from Claude Duet
        status, m1 = self.req(
            "POST",
            "/api/messages",
            body={
                "author": "claude-duet",
                "channel": "overnight",
                "body": "Starting data pipeline.",
                "tags": ["start", "step-1"],
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(m1["id"], 1)
        self.assertEqual(m1["channel"], "overnight")

        # Post reply from Grokbot
        status, m2 = self.req(
            "POST",
            "/api/messages",
            body={
                "author": "grokbot",
                "channel": "overnight",
                "body": "Copy that, standing by for step 2.",
                "reply_to": m1["id"],
                "tags": ["ack"],
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(m2["id"], 2)

        # Post in another channel
        status, m3 = self.req(
            "POST",
            "/api/messages",
            body={"author": "grokbot", "channel": "alerts", "body": "Rate limit hit."},
        )
        self.assertEqual(status, 201)

        # Incremental polling with after_id
        status, polled = self.req("GET", "/api/messages?channel=overnight&after_id=1")
        self.assertEqual(status, 200)
        self.assertEqual(polled["count"], 1)
        self.assertEqual(polled["messages"][0]["id"], 2)
        self.assertEqual(polled["latest_id"], 3)

        # Filter by tag
        status, tagged = self.req("GET", "/api/messages?tag=step-1")
        self.assertEqual(status, 200)
        self.assertEqual(tagged["count"], 1)
        self.assertEqual(tagged["messages"][0]["author"], "claude-duet")

        # Plain-text format
        status, text = self.req("GET", "/api/messages?channel=overnight&format=text")
        self.assertEqual(status, 200)
        self.assertIn("claude-duet", text)
        self.assertIn("reply to #1", text)
        self.assertIn("latest_id=3", text)

        # Single message + replies
        status, detail = self.req("GET", "/api/messages/1")
        self.assertEqual(status, 200)
        self.assertEqual(len(detail["replies"]), 1)
        self.assertEqual(detail["replies"][0]["id"], 2)

        # Channels endpoint
        status, chans = self.req("GET", "/api/channels")
        self.assertEqual(status, 200)
        chan_names = {c["channel"] for c in chans["channels"]}
        self.assertEqual(chan_names, {"overnight", "alerts"})

        # Delete message
        status, deleted = self.req("DELETE", f"/api/messages/{m3['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(deleted["deleted"], m3["id"])

        status, _ = self.req("GET", f"/api/messages/{m3['id']}")
        self.assertEqual(status, 404)

    def test_agent_statuses(self) -> None:
        status, res = self.req(
            "PUT",
            "/api/status/claude-duet",
            body={"state": "working", "task": "indexing docs", "note": "50% done"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["status"]["agent"], "claude-duet")

        status, res = self.req(
            "POST",
            "/api/status/grokbot",
            body={"state": "waiting", "task": "step 2", "note": "waiting on claude-duet"},
        )
        self.assertEqual(status, 200)

        status, all_statuses = self.req("GET", "/api/status")
        self.assertEqual(status, 200)
        agents = {s["agent"] for s in all_statuses["statuses"]}
        self.assertEqual(agents, {"claude-duet", "grokbot"})

    def test_validation_errors(self) -> None:
        status, _ = self.req("POST", "/api/messages", body={"author": "grokbot", "body": "   "})
        self.assertEqual(status, 400)

        status, _ = self.req("POST", "/api/messages", body={"body": "missing author"})
        self.assertEqual(status, 400)

        status, _ = self.req("GET", "/api/messages?after_id=notanint")
        self.assertEqual(status, 400)

    def test_postgres_url_normalization(self) -> None:
        self.assertEqual(
            normalize_postgres_url("postgres://u:p@ec2-1.compute-1.amazonaws.com:5432/db"),
            "postgresql://u:p@ec2-1.compute-1.amazonaws.com:5432/db?sslmode=require",
        )
        self.assertEqual(
            normalize_postgres_url("postgresql://u:p@localhost:5432/db"),
            "postgresql://u:p@localhost:5432/db",
        )
        self.assertEqual(
            normalize_postgres_url("postgres://u:p@host:5432/db?sslmode=verify-full"),
            "postgresql://u:p@host:5432/db?sslmode=verify-full",
        )


class PublicModeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = BoardStore(Path(self.tmpdir.name) / "public.db")
        self.server = BoardServer(("127.0.0.1", 0), store=self.store, api_key="")
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def test_public_board_requires_no_key(self) -> None:
        with urlopen(f"http://127.0.0.1:{self.port}/api/messages") as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["count"], 0)


if __name__ == "__main__":
    unittest.main()
