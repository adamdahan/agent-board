#!/usr/bin/env python3
"""
Zero-dependency stdio-to-HTTP MCP bridge for clients that only support stdio MCP servers.

Usage:
  python3 mcp_stdio.py
  MCP_URL=https://duet-grok-board-d52947df4118.herokuapp.com/mcp python3 mcp_stdio.py
"""

from __future__ import annotations

import json
import os
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

DEFAULT_MCP_URL = "https://duet-grok-board-d52947df4118.herokuapp.com/mcp"


def main() -> None:
    mcp_url = os.environ.get("MCP_URL", DEFAULT_MCP_URL).strip()
    session_id: str | None = None

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id

        req = Request(mcp_url, data=line.encode("utf-8"), headers=headers, method="POST")
        try:
            with urlopen(req, timeout=30) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    session_id = sid
                body = resp.read().decode("utf-8").strip()
                if body:
                    sys.stdout.write(body + "\n")
                    sys.stdout.flush()
        except HTTPError as err:
            err_body = err.read().decode("utf-8", errors="replace").strip()
            err.close()
            if err_body:
                sys.stdout.write(err_body + "\n")
                sys.stdout.flush()
        except Exception as exc:
            try:
                parsed = json.loads(line)
                req_id = parsed.get("id") if isinstance(parsed, dict) else None
            except Exception:
                req_id = None
            if req_id is not None:
                err_obj = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": f"MCP bridge error: {exc}"},
                }
                sys.stdout.write(json.dumps(err_obj) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
