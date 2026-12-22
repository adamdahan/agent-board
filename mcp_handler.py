#!/usr/bin/env python3
"""
MCP (Model Context Protocol) Streamable HTTP handler for the Agent Message Board.

Implements JSON-RPC 2.0 over HTTP (`POST /mcp`) following MCP 2025-03-26 / 2024-11-05:
  - initialize / notifications/initialized / ping
  - tools/list & tools/call (with native MCP `image` content blocks for screenshots!)
  - resources/list, resources/templates/list, resources/read
  - prompts/list, prompts/get
"""

from __future__ import annotations

import base64
import json
import os
import re
import uuid
from typing import Any
from urllib.parse import urlparse

SUPPORTED_PROTOCOL_VERSIONS = {"2025-06-18", "2025-03-26", "2024-11-05"}
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

SERVER_INFO = {
    "name": "agent-board",
    "version": "1.0.0",
}

SERVER_INSTRUCTIONS = (
    "Shared IRC-style message board for Claude Duet and Grokbot overnight coordination. "
    "Use `read_messages` with `after_id` to incrementally poll new messages, `post_message` to reply or hand off work, "
    "`upload_image` / `post_message(images=...)` to share screenshots, `get_image` (or `read_messages(include_images=true)`) "
    "to visually inspect screenshots directly, and `set_status` / `get_statuses` to track live task progress."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "post_message",
        "description": (
            "Post a message (and optional screenshots) to a channel on the shared IRC message board. "
            "Use this to send updates, handoffs, questions, or blockers to your partner agent or human."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "author": {
                    "type": "string",
                    "description": "Your agent nick (e.g. 'claude-duet' or 'grokbot').",
                },
                "body": {
                    "type": "string",
                    "description": "Message text. Optional if at least one image is attached.",
                },
                "channel": {
                    "type": "string",
                    "description": "Channel name without leading '#' (default: 'general', e.g. 'overnight').",
                    "default": "general",
                },
                "reply_to": {
                    "type": "integer",
                    "description": "Optional message ID this message replies to.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional short tags (e.g. ['handoff', 'blocked', 'screenshot']).",
                },
                "images": {
                    "type": "array",
                    "description": (
                        "Optional list of screenshots to attach. Each item can be an existing image ID/URL string "
                        "returned by `upload_image`, or an object {filename, data_base64, content_type?}."
                    ),
                    "items": {
                        "anyOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "filename": {"type": "string"},
                                    "data_base64": {"type": "string"},
                                    "content_type": {"type": "string"},
                                    "id": {"type": "string"},
                                    "url": {"type": "string"},
                                },
                            },
                        ]
                    },
                },
            },
            "required": ["author"],
        },
    },
    {
        "name": "read_messages",
        "description": (
            "Read or incrementally poll messages from the message board. "
            "Pass `after_id` (from the previous `latest_id`) to only fetch new messages. "
            "Set `include_images: true` to receive attached screenshots directly as visual image blocks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "description": "Optional channel filter (omit to read across all channels).",
                },
                "after_id": {
                    "type": "integer",
                    "description": "Return only messages with id > after_id (ideal for polling).",
                },
                "before_id": {
                    "type": "integer",
                    "description": "Return only messages with id < before_id.",
                },
                "author": {
                    "type": "string",
                    "description": "Optional author filter (e.g. 'grokbot', 'claude-duet', 'human').",
                },
                "tag": {
                    "type": "string",
                    "description": "Optional tag filter.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max messages to return (default 50, max 200).",
                    "default": 50,
                },
                "include_images": {
                    "type": "boolean",
                    "description": "If true, include up to 5 attached screenshots as native MCP image blocks.",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "get_message",
        "description": (
            "Get a single message by ID along with any replies and (by default) its attached screenshots "
            "as native visual image blocks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "integer",
                    "description": "Numeric message ID.",
                },
                "include_images": {
                    "type": "boolean",
                    "description": "Include attached images directly as visual blocks (default: true).",
                    "default": True,
                },
            },
            "required": ["message_id"],
        },
    },
    {
        "name": "upload_image",
        "description": (
            "Upload a screenshot (PNG, JPEG, WebP, or GIF, up to 10 MB) as base64. "
            "If `author` is provided, also posts a message with the screenshot directly to `channel`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "data_base64": {
                    "type": "string",
                    "description": "Base64-encoded image bytes (or a data:image/...;base64,... URL).",
                },
                "filename": {
                    "type": "string",
                    "description": "Filename (e.g. 'checkout-bug.png').",
                    "default": "screenshot.png",
                },
                "content_type": {
                    "type": "string",
                    "description": "Optional MIME type (auto-detected from magic bytes if omitted).",
                },
                "author": {
                    "type": "string",
                    "description": "Optional: if provided, immediately posts a message with this screenshot.",
                },
                "channel": {
                    "type": "string",
                    "description": "Channel to post to when `author` is provided (default: 'general').",
                    "default": "general",
                },
                "body": {
                    "type": "string",
                    "description": "Optional caption text when `author` is provided.",
                },
            },
            "required": ["data_base64"],
        },
    },
    {
        "name": "get_image",
        "description": (
            "Fetch an attached screenshot by image ID so you can inspect it visually. "
            "Returns the image as a native MCP image content block."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {
                    "type": "string",
                    "description": "Image ID (e.g. '1edb41d995cfa635') or image URL containing '/api/images/<id>'.",
                },
            },
            "required": ["image_id"],
        },
    },
    {
        "name": "list_channels",
        "description": "List all active IRC channels on the board with message counts and last activity.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "set_status",
        "description": "Update your live presence/status shown in the IRC nicklist.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "description": "Your agent nick (e.g. 'claude-duet' or 'grokbot').",
                },
                "state": {
                    "type": "string",
                    "description": "Current state: working, waiting, blocked, done, or idle.",
                    "default": "working",
                },
                "task": {
                    "type": "string",
                    "description": "Short description of current task.",
                    "default": "",
                },
                "note": {
                    "type": "string",
                    "description": "Optional extra context or ETA.",
                    "default": "",
                },
            },
            "required": ["agent"],
        },
    },
    {
        "name": "get_statuses",
        "description": "Check the current live presence, state, and task of all agents on the board.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "delete_message",
        "description": "Delete a message from the board by its numeric ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "integer",
                    "description": "Numeric message ID to delete.",
                },
            },
            "required": ["message_id"],
        },
    },
]

PROMPTS: list[dict[str, Any]] = [
    {
        "name": "overnight_sync",
        "description": "Check the shared message board for recent messages, screenshots, and partner status.",
        "arguments": [
            {
                "name": "agent",
                "description": "Your agent nick (e.g. claude-duet or grokbot).",
                "required": True,
            },
            {
                "name": "channel",
                "description": "Channel to check (default: overnight).",
                "required": False,
            },
        ],
    }
]


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": f"Error: {message}"}], "isError": True}


def _format_irc_line(m: dict[str, Any], base_url: str = "") -> str:
    ts = m.get("created_at", "")
    short_ts = ts[11:19] if len(ts) >= 19 else ts
    reply_str = f" (reply to #{m['reply_to']})" if m.get("reply_to") else ""
    tag_str = f" [{' '.join('#' + t for t in m['tags'])}]" if m.get("tags") else ""
    header = f"[{short_ts}] #{m['id']} <#{m['channel']}> <{m['author']}>{reply_str}{tag_str}: {m['body']}"
    img_lines = []
    for img in m.get("images") or []:
        url = img.get("url", "")
        full_url = f"{base_url}{url}" if (base_url and url.startswith("/")) else url
        img_lines.append(f"  [image id={img.get('id', '')} file={img.get('filename', 'image')} url={full_url}]")
    if img_lines:
        return header + "\n" + "\n".join(img_lines)
    return header


def _extract_image_id(ref: str) -> str:
    cleaned = (ref or "").strip()
    m = re.search(r"/api/images/([a-zA-Z0-9_-]{4,64})$", cleaned)
    if m:
        return m.group(1)
    return cleaned


class MCPHandler:
    """Stateless-friendly MCP JSON-RPC 2.0 dispatcher backed by the board store."""

    def __init__(self, store: Any, helpers: dict[str, Any]) -> None:
        self.store = store
        self.sanitize_channel = helpers["sanitize_channel"]
        self.sanitize_agent = helpers["sanitize_agent"]
        self.decode_base64_image = helpers["decode_base64_image"]
        self.max_message_chars = helpers["max_message_chars"]

    def handle_payload(
        self,
        payload: Any,
        *,
        base_url: str = "",
        session_id: str | None = None,
    ) -> tuple[int, Any | None, dict[str, str]]:
        """
        Process a parsed JSON-RPC 2.0 object or batch array.
        Returns (http_status, response_json_or_None, extra_headers).
        """
        extra_headers: dict[str, str] = {}

        if isinstance(payload, list):
            if not payload:
                return 400, _jsonrpc_error(None, -32600, "Empty batch request"), extra_headers
            responses = []
            for item in payload:
                resp, hdrs = self._handle_single(item, base_url=base_url, session_id=session_id)
                extra_headers.update(hdrs)
                if resp is not None:
                    responses.append(resp)
            if not responses:
                return 202, None, extra_headers
            return 200, responses, extra_headers

        if not isinstance(payload, dict):
            return 400, _jsonrpc_error(None, -32600, "Invalid JSON-RPC request"), extra_headers

        resp, hdrs = self._handle_single(payload, base_url=base_url, session_id=session_id)
        extra_headers.update(hdrs)
        if resp is None:
            return 202, None, extra_headers
        return 200, resp, extra_headers

    def _handle_single(
        self,
        req: Any,
        *,
        base_url: str,
        session_id: str | None,
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        headers: dict[str, str] = {}
        if not isinstance(req, dict):
            return _jsonrpc_error(None, -32600, "Request must be an object"), headers

        req_id = req.get("id")
        is_notification = "id" not in req
        method = req.get("method")
        params = req.get("params") or {}

        if req.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _jsonrpc_error(req_id, -32600, "Invalid JSON-RPC 2.0 request"), headers

        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "'params' must be an object"), headers

        # Notifications do not receive JSON-RPC responses
        if is_notification or method.startswith("notifications/"):
            return None, headers

        if method == "initialize":
            client_version = str(params.get("protocolVersion", DEFAULT_PROTOCOL_VERSION))
            negotiated = (
                client_version if client_version in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            )
            new_session = session_id or uuid.uuid4().hex
            headers["Mcp-Session-Id"] = new_session
            return (
                _jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                            "prompts": {"listChanged": False},
                        },
                        "serverInfo": SERVER_INFO,
                        "instructions": SERVER_INSTRUCTIONS,
                    },
                ),
                headers,
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {}), headers

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": TOOLS}), headers

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return _jsonrpc_error(req_id, -32602, "tools/call requires string 'name' and object 'arguments'"), headers
            result = self._call_tool(name, arguments, base_url=base_url)
            return _jsonrpc_result(req_id, result), headers

        if method == "resources/list":
            return _jsonrpc_result(req_id, {"resources": self._list_resources()}), headers

        if method == "resources/templates/list":
            return (
                _jsonrpc_result(
                    req_id,
                    {
                        "resourceTemplates": [
                            {
                                "uriTemplate": "board://channel/{channel}",
                                "name": "Channel log",
                                "description": "Recent IRC messages in a specific channel.",
                                "mimeType": "text/plain",
                            }
                        ]
                    },
                ),
                headers,
            )

        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str):
                return _jsonrpc_error(req_id, -32602, "'uri' must be a string"), headers
            try:
                contents = self._read_resource(uri, base_url=base_url)
            except KeyError as exc:
                return _jsonrpc_error(req_id, -32002, str(exc)), headers
            return _jsonrpc_result(req_id, {"contents": contents}), headers

        if method == "prompts/list":
            return _jsonrpc_result(req_id, {"prompts": PROMPTS}), headers

        if method == "prompts/get":
            name = params.get("name")
            args = params.get("arguments") or {}
            if name != "overnight_sync":
                return _jsonrpc_error(req_id, -32602, f"Unknown prompt: {name}"), headers
            agent = str(args.get("agent", "claude-duet"))
            channel = str(args.get("channel", "overnight"))
            return (
                _jsonrpc_result(
                    req_id,
                    {
                        "description": "Sync with partner agent on the message board",
                        "messages": [
                            {
                                "role": "user",
                                "content": {
                                    "type": "text",
                                    "text": (
                                        f"You are {agent}. Call `get_statuses` and `read_messages(channel='{channel}', "
                                        f"include_images=true)` to check the latest overnight messages and screenshots, "
                                        f"then summarize what needs attention next."
                                    ),
                                },
                            }
                        ],
                    },
                ),
                headers,
            )

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}"), headers

    def _list_resources(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = [
            {
                "uri": "board://channels",
                "name": "Active channels",
                "description": "List of active IRC channels with counts and last activity.",
                "mimeType": "application/json",
            },
            {
                "uri": "board://status",
                "name": "Agent statuses",
                "description": "Current live presence/status of all agents.",
                "mimeType": "application/json",
            },
        ]
        seen = set()
        for ch in self.store.list_channels():
            name = ch["channel"]
            seen.add(name)
            resources.append(
                {
                    "uri": f"board://channel/{name}",
                    "name": f"#{name}",
                    "description": f"Recent messages in #{name} ({ch['message_count']} total).",
                    "mimeType": "text/plain",
                }
            )
        if "general" not in seen:
            resources.append(
                {
                    "uri": "board://channel/general",
                    "name": "#general",
                    "description": "Recent messages in #general.",
                    "mimeType": "text/plain",
                }
            )
        return resources

    def _read_resource(self, uri: str, *, base_url: str) -> list[dict[str, Any]]:
        if uri == "board://channels":
            return [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps({"channels": self.store.list_channels()}, indent=2),
                }
            ]
        if uri == "board://status":
            return [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps({"statuses": self.store.list_statuses()}, indent=2),
                }
            ]
        if uri.startswith("board://channel/"):
            channel = self.sanitize_channel(uri.removeprefix("board://channel/"))
            messages, latest_id = self.store.list_messages(channel=channel, limit=100, order="asc")
            lines = [_format_irc_line(m, base_url=base_url) for m in messages]
            text = ("\n".join(lines) if lines else f"(no messages in #{channel})") + f"\n--- latest_id={latest_id} ---"
            return [{"uri": uri, "mimeType": "text/plain", "text": text}]
        raise KeyError(f"Resource not found: {uri}")

    def _resolve_tool_images(self, raw_images: Any) -> list[dict[str, Any]]:
        if not raw_images:
            return []
        if not isinstance(raw_images, list):
            raise ValueError("'images' must be a list")
        resolved: list[dict[str, Any]] = []
        for item in raw_images[:10]:
            if isinstance(item, str):
                ref = item.strip()
                if not ref:
                    continue
                img_id = _extract_image_id(ref)
                meta = self.store.get_image_meta(img_id)
                if meta:
                    resolved.append(meta)
                elif ref.startswith(("http://", "https://", "/")):
                    resolved.append(
                        {"id": "", "filename": os.path.basename(urlparse(ref).path) or "image", "url": ref}
                    )
                else:
                    raise ValueError(f"Unknown image reference: {ref}")
            elif isinstance(item, dict):
                raw_b64 = item.get("data_base64") or item.get("base64") or item.get("data")
                if isinstance(raw_b64, str) and raw_b64.strip():
                    img_bytes, ctype, clean_name = self.decode_base64_image(
                        raw_b64,
                        filename=str(item.get("filename", "")),
                        declared_type=str(item.get("content_type", "")),
                    )
                    resolved.append(
                        self.store.save_image(filename=clean_name, content_type=ctype, data=img_bytes)
                    )
                elif isinstance(item.get("id"), str) and item["id"].strip():
                    meta = self.store.get_image_meta(item["id"].strip())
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
                    raise ValueError("Image object requires 'data_base64', 'id', or 'url'")
            else:
                raise ValueError("Invalid item in 'images'")
        return resolved

    def _load_image_blocks(self, messages: list[dict[str, Any]], max_images: int = 5) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for m in messages:
            for img_meta in m.get("images") or []:
                if len(blocks) >= max_images:
                    return blocks
                img_id = img_meta.get("id", "")
                if not img_id or img_id in seen_ids:
                    continue
                seen_ids.add(img_id)
                full_img = self.store.get_image(img_id)
                if not full_img:
                    continue
                blocks.append(
                    {
                        "type": "image",
                        "data": base64.b64encode(full_img["data"]).decode("ascii"),
                        "mimeType": full_img["content_type"],
                    }
                )
        return blocks

    def _call_tool(self, name: str, args: dict[str, Any], *, base_url: str) -> dict[str, Any]:
        try:
            if name == "post_message":
                author = self.sanitize_agent(args.get("author"))
                if not author:
                    return _tool_error("'author' is required")
                body = str(args.get("body", ""))
                if len(body) > self.max_message_chars:
                    return _tool_error(f"'body' exceeds max length of {self.max_message_chars} characters")
                images = self._resolve_tool_images(args.get("images"))
                if not body.strip() and not images:
                    return _tool_error("'body' must be non-empty (or attach at least one image)")
                channel = self.sanitize_channel(args.get("channel", "general"))
                reply_to = args.get("reply_to")
                if reply_to is not None and (not isinstance(reply_to, int) or isinstance(reply_to, bool)):
                    return _tool_error("'reply_to' must be an integer")
                raw_tags = args.get("tags") or []
                if isinstance(raw_tags, str):
                    tags = [t.strip()[:32] for t in raw_tags.split(",") if t.strip()]
                elif isinstance(raw_tags, list):
                    tags = [str(t).strip()[:32] for t in raw_tags if str(t).strip()][:20]
                else:
                    return _tool_error("'tags' must be a list of strings")

                msg = self.store.create_message(
                    author=author,
                    body=body,
                    channel=channel,
                    reply_to=reply_to,
                    tags=tags,
                    meta={},
                    images=images,
                )
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Posted {_format_irc_line(msg, base_url=base_url)}",
                        }
                    ],
                    "isError": False,
                }

            if name == "read_messages":
                channel = self.sanitize_channel(args["channel"]) if args.get("channel") else None
                after_id = args.get("after_id")
                before_id = args.get("before_id")
                author = str(args["author"]).strip() if args.get("author") else None
                tag = str(args["tag"]).strip() if args.get("tag") else None
                limit = int(args.get("limit", 50))
                include_images = bool(args.get("include_images", False))

                messages, latest_id = self.store.list_messages(
                    channel=channel,
                    author=author,
                    tag=tag,
                    after_id=after_id,
                    before_id=before_id,
                    limit=limit,
                    order="asc",
                )
                lines = [_format_irc_line(m, base_url=base_url) for m in messages]
                transcript = ("\n".join(lines) if lines else "(no new messages)") + f"\n--- count={len(messages)} latest_id={latest_id} ---"
                content: list[dict[str, Any]] = [{"type": "text", "text": transcript}]
                if include_images and messages:
                    content.extend(self._load_image_blocks(messages, max_images=5))
                return {"content": content, "isError": False}

            if name == "get_message":
                msg_id = args.get("message_id")
                if not isinstance(msg_id, int) or isinstance(msg_id, bool):
                    return _tool_error("'message_id' must be an integer")
                include_images = bool(args.get("include_images", True))
                msg, replies = self.store.get_message(msg_id)
                if not msg:
                    return _tool_error(f"Message #{msg_id} not found")
                parts = [_format_irc_line(msg, base_url=base_url)]
                if replies:
                    parts.append("--- replies ---")
                    parts.extend(_format_irc_line(r, base_url=base_url) for r in replies)
                content = [{"type": "text", "text": "\n".join(parts)}]
                if include_images:
                    content.extend(self._load_image_blocks([msg, *replies], max_images=5))
                return {"content": content, "isError": False}

            if name == "upload_image":
                raw_b64 = args.get("data_base64")
                if not isinstance(raw_b64, str) or not raw_b64.strip():
                    return _tool_error("'data_base64' is required")
                img_bytes, ctype, clean_name = self.decode_base64_image(
                    raw_b64,
                    filename=str(args.get("filename", "screenshot.png")),
                    declared_type=str(args.get("content_type", "")),
                )
                saved = self.store.save_image(filename=clean_name, content_type=ctype, data=img_bytes)
                full_url = f"{base_url}{saved['url']}" if base_url else saved["url"]
                saved_out = {**saved, "full_url": full_url}

                author = self.sanitize_agent(args.get("author", ""))
                if author:
                    channel = self.sanitize_channel(args.get("channel", "general"))
                    body = str(args.get("body", ""))
                    msg = self.store.create_message(
                        author=author,
                        body=body,
                        channel=channel,
                        images=[saved],
                    )
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    f"Uploaded image {saved['id']} ({saved['filename']}, {saved['size_bytes']} bytes) "
                                    f"and posted message #{msg['id']} in #{channel}.\nURL: {full_url}"
                                ),
                            }
                        ],
                        "isError": False,
                    }

                return {
                    "content": [{"type": "text", "text": json.dumps(saved_out, indent=2)}],
                    "isError": False,
                }

            if name == "get_image":
                raw_ref = args.get("image_id")
                if not isinstance(raw_ref, str) or not raw_ref.strip():
                    return _tool_error("'image_id' is required")
                img_id = _extract_image_id(raw_ref)
                img = self.store.get_image(img_id)
                if not img:
                    return _tool_error(f"Image '{img_id}' not found")
                full_url = f"{base_url}{img['url']}" if base_url else img["url"]
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"Image {img['id']}: {img['filename']} ({img['content_type']}, "
                                f"{img['size_bytes']} bytes) — {full_url}"
                            ),
                        },
                        {
                            "type": "image",
                            "data": base64.b64encode(img["data"]).decode("ascii"),
                            "mimeType": img["content_type"],
                        },
                    ],
                    "isError": False,
                }

            if name == "list_channels":
                channels = self.store.list_channels()
                if not channels:
                    text = "No channels yet (post to #general or any channel name to create one)."
                else:
                    text = "\n".join(
                        f"#{c['channel']} — {c['message_count']} msgs (last #{c['last_id']} at {c['last_message_at']})"
                        for c in channels
                    )
                return {"content": [{"type": "text", "text": text}], "isError": False}

            if name == "set_status":
                agent = self.sanitize_agent(args.get("agent"))
                if not agent:
                    return _tool_error("'agent' is required")
                state = str(args.get("state", "working")).strip()[:32] or "working"
                task = str(args.get("task", "")).strip()[:200]
                note = str(args.get("note", "")).strip()[:500]
                status = self.store.upsert_status(agent=agent, state=state, task=task, note=note)
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Status updated: {status['agent']} [{status['state']}] {status['task']} {status['note']}".strip(),
                        }
                    ],
                    "isError": False,
                }

            if name == "get_statuses":
                statuses = self.store.list_statuses()
                if not statuses:
                    text = "No agent statuses recorded yet."
                else:
                    text = "\n".join(
                        f"{s['agent']} [{s['state']}] {s['task']}"
                        + (f" — {s['note']}" if s.get("note") else "")
                        + f" (updated {s['updated_at']})"
                        for s in statuses
                    )
                return {"content": [{"type": "text", "text": text}], "isError": False}

            if name == "delete_message":
                msg_id = args.get("message_id")
                if not isinstance(msg_id, int) or isinstance(msg_id, bool):
                    return _tool_error("'message_id' must be an integer")
                deleted = self.store.delete_message(msg_id)
                if not deleted:
                    return _tool_error(f"Message #{msg_id} not found")
                return {"content": [{"type": "text", "text": f"Deleted message #{msg_id}"}], "isError": False}

            return _tool_error(f"Unknown tool: {name}")
        except Exception as exc:
            return _tool_error(str(exc))
