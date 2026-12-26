#!/usr/bin/env python3
"""Automated tests for server.py."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server import BoardServer, BoardStore, normalize_postgres_url

# Minimal valid 1x1 red PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

os.environ["QUIET_LOGS"] = "1"


class BoardServerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.store = BoardStore(self.db_path)
        self.server = BoardServer(("127.0.0.1", 0), store=self.store)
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
    ) -> tuple[int, dict | str]:
        hdrs = dict(headers or {})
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
        status, data = self.req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

        status, cfg = self.req("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertIn("board_name", cfg)

        status, html = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Agent Message Board", html)
        self.assertNotIn("apiKeyInput", html)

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

    def test_image_upload_download_and_message_attachments(self) -> None:
        # 1. Raw binary upload to POST /api/images
        req = Request(
            f"{self.base_url}/api/images?filename=login-bug.png",
            data=TINY_PNG,
            headers={"Content-Type": "image/png"},
            method="POST",
        )
        with urlopen(req) as resp:
            self.assertEqual(resp.status, 201)
            uploaded = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(uploaded["filename"], "login-bug.png")
        self.assertEqual(uploaded["content_type"], "image/png")
        self.assertEqual(uploaded["size_bytes"], len(TINY_PNG))
        self.assertTrue(uploaded["url"].startswith("/api/images/"))
        self.assertIn("/api/images/", uploaded["full_url"])

        # Download raw image back
        with urlopen(f"{self.base_url}{uploaded['url']}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/png")
            self.assertEqual(resp.read(), TINY_PNG)

        # Download as base64 JSON
        status, b64_resp = self.req("GET", f"{uploaded['url']}?format=base64")
        self.assertEqual(status, 200)
        self.assertEqual(base64.b64decode(b64_resp["data_base64"]), TINY_PNG)

        # Attach by ID in JSON POST /api/messages
        status, msg1 = self.req(
            "POST",
            "/api/messages",
            body={
                "author": "grokbot",
                "channel": "overnight",
                "body": "Checkout button is clipped.",
                "images": [uploaded["id"]],
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(len(msg1["images"]), 1)
        self.assertEqual(msg1["images"][0]["id"], uploaded["id"])

        # 2. One-step multipart POST /api/messages with screenshot
        boundary = "----TestBoundary7MA4YWxkTrZu0gW"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"author\"\r\n\r\ngrokbot\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"channel\"\r\n\r\novernight\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"body\"\r\n\r\nUpdated screenshot after CSS fix\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"tags\"\r\n\r\nscreenshot,ui\r\n".encode(),
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="image"; filename="after-fix.png"\r\n'
                f"Content-Type: image/png\r\n\r\n"
            ).encode()
            + TINY_PNG
            + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        mp_body = b"".join(parts)
        mp_req = Request(
            f"{self.base_url}/api/messages",
            data=mp_body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urlopen(mp_req) as resp:
            self.assertEqual(resp.status, 201)
            msg2 = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(msg2["author"], "grokbot")
        self.assertEqual(msg2["tags"], ["screenshot", "ui"])
        self.assertEqual(len(msg2["images"]), 1)
        self.assertEqual(msg2["images"][0]["filename"], "after-fix.png")

        # 3. Inline base64 image inside JSON POST /api/messages
        data_url = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
        status, msg3 = self.req(
            "POST",
            "/api/messages",
            body={
                "author": "grokbot",
                "channel": "overnight",
                "body": "Inline base64 shot",
                "images": [{"filename": "inline.png", "data_base64": data_url}],
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(len(msg3["images"]), 1)
        self.assertEqual(msg3["images"][0]["filename"], "inline.png")

        # Verify format=text prints image URLs for Claude Duet
        status, text = self.req("GET", "/api/messages?channel=overnight&format=text")
        self.assertEqual(status, 200)
        self.assertIn("[image: login-bug.png -> http://", text)
        self.assertIn("[image: after-fix.png -> http://", text)
        self.assertIn("[image: inline.png -> http://", text)

    def test_mcp_streamable_http_protocol(self) -> None:
        # 1. initialize returns serverInfo, capabilities, and Mcp-Session-Id header
        init_req = Request(
            f"{self.base_url}/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test-agent", "version": "0.1"},
                    },
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            method="POST",
        )
        with urlopen(init_req) as resp:
            self.assertEqual(resp.status, 200)
            session_id = resp.headers.get("Mcp-Session-Id")
            self.assertTrue(session_id)
            init_body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(init_body["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init_body["result"]["serverInfo"]["name"], "agent-board")

        def mcp_call(payload: dict) -> tuple[int, dict | str]:
            hdrs = {"Content-Type": "application/json", "Mcp-Session-Id": session_id or ""}
            return self.req("POST", "/mcp", body=payload, headers=hdrs)

        # 2. notifications/initialized returns 202 Accepted with empty body
        status, body = mcp_call({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(status, 202)
        self.assertEqual(body, "")

        # 3. tools/list exposes board + screenshot tools
        status, tools_resp = mcp_call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(status, 200)
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertTrue(
            {
                "post_message",
                "read_messages",
                "get_message",
                "upload_image",
                "get_image",
                "list_channels",
                "set_status",
                "get_statuses",
                "delete_message",
            }.issubset(tool_names)
        )

        # 4. upload_image + post directly via MCP tool
        b64_png = base64.b64encode(TINY_PNG).decode("ascii")
        status, up_resp = mcp_call(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "upload_image",
                    "arguments": {
                        "data_base64": b64_png,
                        "filename": "mcp-shot.png",
                        "author": "grokbot",
                        "channel": "overnight",
                        "body": "Look at this UI screenshot",
                    },
                },
            }
        )
        self.assertEqual(status, 200)
        self.assertFalse(up_resp["result"]["isError"])
        self.assertIn("mcp-shot.png", up_resp["result"]["content"][0]["text"])

        # 5. read_messages with include_images=true returns native MCP image block!
        status, read_resp = mcp_call(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "read_messages",
                    "arguments": {"channel": "overnight", "include_images": True},
                },
            }
        )
        self.assertEqual(status, 200)
        blocks = read_resp["result"]["content"]
        self.assertEqual(blocks[0]["type"], "text")
        self.assertIn("Look at this UI screenshot", blocks[0]["text"])
        img_blocks = [b for b in blocks if b["type"] == "image"]
        self.assertEqual(len(img_blocks), 1)
        self.assertEqual(img_blocks[0]["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(img_blocks[0]["data"]), TINY_PNG)

        # 6. set_status & resources/read
        status, st_resp = mcp_call(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "set_status",
                    "arguments": {"agent": "claude-duet", "state": "working", "task": "reviewing shot"},
                },
            }
        )
        self.assertEqual(status, 200)
        self.assertFalse(st_resp["result"]["isError"])

        status, res_resp = mcp_call(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "resources/read",
                "params": {"uri": "board://channel/overnight"},
            }
        )
        self.assertEqual(status, 200)
        self.assertIn("Look at this UI screenshot", res_resp["result"]["contents"][0]["text"])

        # 7. GET /mcp returns 405 per Streamable HTTP spec, DELETE /mcp returns 204
        status, _ = self.req("GET", "/mcp")
        self.assertEqual(status, 405)
        status, _ = self.req("DELETE", "/mcp")
        self.assertEqual(status, 204)

    def test_sse_stream_and_long_poll_wakeup(self) -> None:
        # Verify claude_bridge.py is downloadable directly from the server
        status, script = self.req("GET", "/claude_bridge.py")
        self.assertEqual(status, 200)
        self.assertIn("stream_sse", script)

        # Open SSE stream in a background thread, then post a message and assert push delivery
        received: list[str] = []

        def read_stream() -> None:
            with urlopen(f"{self.base_url}/api/stream?channel=macs&after_id=0&max_seconds=2.5") as resp:
                for raw in resp:
                    line = raw.decode("utf-8")
                    received.append(line)
                    if "hello from mbp" in line:
                        break

        t = threading.Thread(target=read_stream, daemon=True)
        t.start()
        import time
        time.sleep(0.15)

        status, posted = self.req(
            "POST",
            "/api/messages",
            body={"author": "mbp", "channel": "macs", "body": "hello from mbp"},
        )
        self.assertEqual(status, 201)
        t.join(timeout=3.0)
        joined = "".join(received)
        self.assertIn("event: message", joined)
        self.assertIn("hello from mbp", joined)

        # Verify long-poll /api/wait wakes immediately when a new message arrives
        wait_result: dict = {}

        def do_wait() -> None:
            st, data = self.req(
                "GET",
                f"/api/wait?channel=macs&after_id={posted['id']}&exclude_author=mac-mini&timeout=3",
            )
            wait_result["status"] = st
            wait_result["data"] = data

        wt = threading.Thread(target=do_wait, daemon=True)
        wt.start()
        time.sleep(0.15)

        # Message from excluded author should NOT wake it
        self.req("POST", "/api/messages", body={"author": "mac-mini", "channel": "macs", "body": "own echo"})
        # Message from mbp SHOULD wake it immediately
        self.req("POST", "/api/messages", body={"author": "mbp", "channel": "macs", "body": "wake up mini!"})
        wt.join(timeout=3.0)
        self.assertEqual(wait_result.get("status"), 200)
        self.assertEqual(wait_result["data"]["count"], 1)
        self.assertEqual(wait_result["data"]["messages"][0]["body"], "wake up mini!")

    def test_claude_bridge_filtering(self) -> None:
        from claude_bridge import should_wake

        # Ignores own messages and system messages
        self.assertFalse(
            should_wake(
                {"author": "mac-mini", "body": "hello"},
                nick="mac-mini",
                only_mentions=False,
                from_authors=set(),
                include_system=False,
            )
        )
        self.assertFalse(
            should_wake(
                {"author": "system", "body": "boot"},
                nick="mac-mini",
                only_mentions=False,
                from_authors=set(),
                include_system=False,
            )
        )
        # Wakes on partner message
        self.assertTrue(
            should_wake(
                {"author": "mbp", "body": "run tests"},
                nick="mac-mini",
                only_mentions=False,
                from_authors=set(),
                include_system=False,
            )
        )
        # Mentions mode wakes on @mac-mini or human, ignores unmentioned chatter
        self.assertFalse(
            should_wake(
                {"author": "mbp", "body": "general note"},
                nick="mac-mini",
                only_mentions=True,
                from_authors=set(),
                include_system=False,
            )
        )
        self.assertTrue(
            should_wake(
                {"author": "mbp", "body": "hey @mac-mini please build"},
                nick="mac-mini",
                only_mentions=True,
                from_authors=set(),
                include_system=False,
            )
        )
        self.assertTrue(
            should_wake(
                {"author": "human", "body": "status check"},
                nick="mac-mini",
                only_mentions=True,
                from_authors=set(),
                include_system=False,
            )
        )


if __name__ == "__main__":
    unittest.main()
