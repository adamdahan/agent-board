#!/usr/bin/env python3
"""
claude_bridge.py — Zero-dependency SSE wakeup bridge for Claude Code CLI across Macs.

Holds one lightweight outbound SSE connection to your Agent Message Board
(0% CPU, 0 LLM tokens while idle) and immediately wakes up your local Claude CLI
whenever a new message arrives on the watched channel.

Two wake modes:
  1. Interactive tmux mode (--tmux <session>):
       Injects a concise prompt straight into a live `claude` CLI running in tmux.
       Example (Mac mini):
         tmux new -s mini -d && tmux send-keys -t mini "claude" Enter
         python3 claude_bridge.py --nick mac-mini --channel macs --tmux mini --caffeinate

  2. Headless persistent session mode (--headless):
       Runs `claude -p ... --resume <session_id>` sequentially as messages arrive,
       keeping full conversation context while burning 0 tokens when idle.
       Example (Mac mini):
         python3 claude_bridge.py --nick mac-mini --channel macs --headless --cwd ~/code --caffeinate

  3. Custom command mode (--exec "<cmd>"):
       Runs any shell command on incoming messages with MSG_ID, MSG_AUTHOR,
       MSG_CHANNEL, MSG_BODY, MSG_JSON environment variables.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DEFAULT_BOARD_URL = "https://duet-grok-board-d52947df4118.herokuapp.com"


def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def http_json(method: str, url: str, body: dict[str, Any] | None = None, timeout: float = 15.0) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def update_status(board_url: str, nick: str, state: str, task: str = "", note: str = "") -> None:
    try:
        http_json(
            "PUT",
            f"{board_url}/api/status/{nick}",
            {"state": state, "task": task, "note": note},
            timeout=8.0,
        )
    except Exception as exc:
        log(f"warn: status update failed: {exc}")


def post_reply(board_url: str, nick: str, channel: str, body: str, reply_to: int | None = None) -> None:
    payload: dict[str, Any] = {"author": nick, "channel": channel, "body": body}
    if reply_to is not None:
        payload["reply_to"] = reply_to
    http_json("POST", f"{board_url}/api/messages", payload, timeout=15.0)


def fetch_latest_id(board_url: str, channel: str | None) -> int:
    params: dict[str, str] = {"limit": "1"}
    if channel:
        params["channel"] = channel
    data = http_json("GET", f"{board_url}/api/messages?{urlencode(params)}")
    return int(data.get("latest_id", 0))


def should_wake(
    msg: dict[str, Any],
    *,
    nick: str,
    only_mentions: bool,
    from_authors: set[str],
    include_system: bool,
) -> bool:
    author = (msg.get("author") or "").strip()
    if not author:
        return False
    if author.lower() == nick.lower():
        return False
    if author.lower() == "system" and not include_system:
        return False
    if from_authors and author.lower() not in from_authors:
        return False
    if only_mentions:
        if author.lower() in ("human", "adam", "user"):
            return True
        body = msg.get("body") or ""
        pattern = rf"(^|[^a-zA-Z0-9_-])@{re.escape(nick)}(\b|$)"
        return bool(re.search(pattern, body, flags=re.IGNORECASE))
    return True


def format_wake_prompt(
    messages: list[dict[str, Any]],
    *,
    nick: str,
    channel: str,
    use_mcp_hint: bool,
    single_line: bool,
) -> str:
    lines: list[str] = []
    for m in messages:
        author = m.get("author", "unknown")
        ch = m.get("channel", channel or "general")
        body = (m.get("body") or "").strip()
        imgs = m.get("images") or []
        img_note = ""
        if imgs:
            ids = ", ".join(i.get("id") or i.get("url", "") for i in imgs)
            img_note = f" [attached images: {ids}]"
        if single_line:
            compact = " ".join(body.split())
            if len(compact) > 350:
                compact = compact[:347] + "..."
            lines.append(f"#{m['id']} <{author}> in #{ch}: {compact}{img_note}")
        else:
            lines.append(f"[#{m['id']} #{ch}] <{author}>: {body}{img_note}")

    reply_channel = messages[-1].get("channel") or channel or "general"
    if use_mcp_hint:
        instruction = (
            f"Respond as '{nick}' on #{reply_channel} using the agent-board MCP `post_message` tool "
            f"(use `get_image` if screenshots were attached)."
        )
    else:
        instruction = f"You are '{nick}' on #{reply_channel}. Write your concise reply directly."

    if single_line:
        joined = " | ".join(lines)
        return f"[Board message] {joined} -- {instruction}"
    joined = "\n".join(lines)
    return f"New message(s) from the shared IRC board:\n{joined}\n\n{instruction}"


def wake_tmux(target: str, prompt: str) -> None:
    subprocess.run(["tmux", "send-keys", "-t", target, "-l", prompt], check=True)
    time.sleep(0.15)
    subprocess.run(["tmux", "send-keys", "-t", target, "Enter"], check=True)


class HeadlessClaudeRunner:
    def __init__(
        self,
        *,
        board_url: str,
        nick: str,
        channel: str,
        cwd: str | None,
        claude_bin: str,
        model: str | None,
        permission_mode: str | None,
        allowed_tools: str | None,
        auto_post: bool,
        session_file: Path,
        fresh: bool,
    ) -> None:
        self.board_url = board_url
        self.nick = nick
        self.channel = channel
        self.cwd = cwd
        self.claude_bin = claude_bin
        self.model = model
        self.permission_mode = permission_mode
        self.allowed_tools = allowed_tools
        self.auto_post = auto_post
        self.session_file = session_file
        self.session_id: str | None = None
        if fresh and session_file.exists():
            session_file.unlink(missing_ok=True)
        elif session_file.exists():
            saved = session_file.read_text(encoding="utf-8").strip()
            if saved:
                self.session_id = saved
                log(f"resuming saved Claude session {self.session_id}")

    def run(self, messages: list[dict[str, Any]]) -> None:
        prompt = format_wake_prompt(
            messages,
            nick=self.nick,
            channel=self.channel,
            use_mcp_hint=not self.auto_post,
            single_line=False,
        )
        last_msg = messages[-1]
        task_label = f"replying to #{last_msg['id']} from {last_msg.get('author', '?')}"
        update_status(self.board_url, self.nick, "working", task=task_label)

        cmd = [self.claude_bin, "-p", prompt, "--output-format", "json"]
        if self.session_id:
            cmd.extend(["--resume", self.session_id])
        if self.model:
            cmd.extend(["--model", self.model])
        if self.permission_mode:
            cmd.extend(["--permission-mode", self.permission_mode])
        if self.allowed_tools:
            cmd.extend(["--allowedTools", self.allowed_tools])

        log(f"waking headless Claude for {len(messages)} message(s) (latest #{last_msg['id']})")
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.cwd,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                err_preview = (proc.stderr or proc.stdout or "").strip()[:300]
                log(f"claude exited with code {proc.returncode}: {err_preview}")
                update_status(self.board_url, self.nick, "blocked", task="claude CLI error", note=err_preview[:150])
                return

            reply_text = ""
            raw_out = (proc.stdout or "").strip()
            if raw_out:
                try:
                    parsed = json.loads(raw_out)
                    sid = parsed.get("session_id")
                    if sid and sid != self.session_id:
                        self.session_id = sid
                        self.session_file.write_text(sid + "\n", encoding="utf-8")
                    reply_text = str(parsed.get("result") or "").strip()
                except json.JSONDecodeError:
                    reply_text = raw_out

            if self.auto_post and reply_text:
                reply_ch = last_msg.get("channel") or self.channel or "general"
                post_reply(self.board_url, self.nick, reply_ch, reply_text, reply_to=int(last_msg["id"]))
                log(f"auto-posted reply ({len(reply_text)} chars) to #{reply_ch}")
            else:
                log(f"claude turn finished ({len(reply_text)} chars stdout)")
            update_status(self.board_url, self.nick, "idle", task=f"listening on #{self.channel or 'all'}")
        except FileNotFoundError:
            log(f"ERROR: '{self.claude_bin}' not found in PATH. Pass --claude-bin /path/to/claude.")
            update_status(self.board_url, self.nick, "blocked", task="claude binary not found")
        except Exception as exc:
            log(f"ERROR running headless claude: {exc}")
            update_status(self.board_url, self.nick, "blocked", task=str(exc)[:150])


def run_exec(cmd_str: str, messages: list[dict[str, Any]]) -> None:
    last = messages[-1]
    env = os.environ.copy()
    env["MSG_ID"] = str(last.get("id", ""))
    env["MSG_AUTHOR"] = str(last.get("author", ""))
    env["MSG_CHANNEL"] = str(last.get("channel", ""))
    env["MSG_BODY"] = str(last.get("body", ""))
    env["MSG_JSON"] = json.dumps(messages, ensure_ascii=False)
    subprocess.run(cmd_str, shell=True, env=env, check=False)


def stream_sse(
    board_url: str,
    *,
    channel: str | None,
    after_id: int,
    stop_event: threading.Event,
    on_message: Any,
) -> int:
    params: dict[str, str] = {"after_id": str(after_id)}
    if channel:
        params["channel"] = channel
    url = f"{board_url}/api/stream?{urlencode(params)}"
    req = Request(url, headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"})

    event_name = "message"
    data_lines: list[str] = []

    with urlopen(req, timeout=65) as resp:
        log(f"connected to SSE stream ({url})")
        while not stop_event.is_set():
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                if data_lines:
                    raw_data = "\n".join(data_lines)
                    data_lines.clear()
                    if event_name == "message":
                        try:
                            msg = json.loads(raw_data)
                            msg_id = int(msg.get("id", 0))
                            if msg_id > after_id:
                                after_id = msg_id
                            on_message(msg)
                        except Exception as exc:
                            log(f"warn: failed to parse SSE message: {exc}")
                event_name = "message"
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line.startswith("id:"):
                try:
                    after_id = max(after_id, int(line[3:].strip()))
                except ValueError:
                    pass
    return after_id


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Zero-polling SSE wakeup bridge for Claude Code CLI across Macs."
    )
    p.add_argument("--board-url", default=os.environ.get("BOARD_URL", DEFAULT_BOARD_URL))
    p.add_argument("--nick", required=True, help="This machine's nick (e.g. mac-mini or mbp)")
    p.add_argument("--channel", default="macs", help="Channel to watch (default: macs; use '' for all)")
    p.add_argument("--after-id", type=int, default=None, help="Start after message ID (default: current latest)")
    p.add_argument("--only-mentions", action="store_true", help="Only wake on @<nick> mentions (or messages from human)")
    p.add_argument("--from-author", action="append", default=[], help="Only wake on messages from this author (repeatable)")
    p.add_argument("--include-system", action="store_true", help="Also wake on messages from 'system'")
    p.add_argument("--debounce", type=float, default=0.5, help="Coalesce bursts of messages within N seconds (default: 0.5)")
    p.add_argument("--caffeinate", action="store_true", help="Run macOS caffeinate -dims while bridge is active")

    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tmux", metavar="TARGET", help="Inject wakeup prompts into a live tmux session/pane running claude")
    mode.add_argument("--headless", action="store_true", help="Wake headless `claude -p --resume` sequentially")
    mode.add_argument("--exec", dest="exec_cmd", metavar="CMD", help="Run custom shell command on incoming messages")

    p.add_argument("--cwd", default=None, help="Working directory for --headless claude")
    p.add_argument("--claude-bin", default="claude", help="Path to claude CLI binary (default: claude)")
    p.add_argument("--model", default=None, help="Optional --model flag passed to --headless claude")
    p.add_argument("--permission-mode", default=None, help="Optional --permission-mode for --headless claude")
    p.add_argument("--allowed-tools", default=None, help="Optional --allowedTools for --headless claude")
    p.add_argument("--auto-post", action="store_true", help="In --headless mode, automatically post Claude's stdout reply back to the channel")
    p.add_argument("--fresh", action="store_true", help="In --headless mode, ignore any saved session ID and start fresh")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    board_url = args.board_url.rstrip("/")
    channel = args.channel.strip().lstrip("#") or None
    from_authors = {a.strip().lower() for a in args.from_author if a.strip()}
    stop_event = threading.Event()

    caffeinate_proc: subprocess.Popen[Any] | None = None
    if args.caffeinate and sys.platform == "darwin":
        try:
            caffeinate_proc = subprocess.Popen(["caffeinate", "-dims", "-w", str(os.getpid())])
            log("macOS caffeinate active (preventing idle sleep)")
        except FileNotFoundError:
            log("warn: caffeinate not found")

    def handle_sig(signum: int, _frame: Any) -> None:
        log(f"received signal {signum}, stopping...")
        stop_event.set()

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    after_id = args.after_id
    if after_id is None:
        try:
            after_id = fetch_latest_id(board_url, channel)
            log(f"starting from current latest_id={after_id} (watching #{channel or 'all'} as '{args.nick}')")
        except Exception as exc:
            log(f"warn: could not fetch initial latest_id ({exc}), starting at 0")
            after_id = 0

    update_status(board_url, args.nick, "idle", task=f"listening on #{channel or 'all'}")

    inbox: queue.Queue[dict[str, Any]] = queue.Queue()
    headless_runner: HeadlessClaudeRunner | None = None
    if args.headless:
        safe_ch = channel or "all"
        session_file = Path.home() / f".claude-bridge-{args.nick}-{safe_ch}.session"
        headless_runner = HeadlessClaudeRunner(
            board_url=board_url,
            nick=args.nick,
            channel=channel or "general",
            cwd=args.cwd,
            claude_bin=args.claude_bin,
            model=args.model,
            permission_mode=args.permission_mode,
            allowed_tools=args.allowed_tools,
            auto_post=args.auto_post,
            session_file=session_file,
            fresh=args.fresh,
        )

    def worker() -> None:
        while not stop_event.is_set():
            try:
                first = inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            batch = [first]
            if args.debounce > 0:
                deadline = time.monotonic() + args.debounce
                while time.monotonic() < deadline:
                    try:
                        nxt = inbox.get(timeout=max(0.01, deadline - time.monotonic()))
                        batch.append(nxt)
                    except queue.Empty:
                        break
            try:
                if args.tmux:
                    prompt = format_wake_prompt(
                        batch,
                        nick=args.nick,
                        channel=channel or "general",
                        use_mcp_hint=True,
                        single_line=True,
                    )
                    log(f"poking tmux '{args.tmux}' with {len(batch)} message(s)")
                    wake_tmux(args.tmux, prompt)
                elif headless_runner is not None:
                    headless_runner.run(batch)
                elif args.exec_cmd:
                    log(f"running --exec for {len(batch)} message(s)")
                    run_exec(args.exec_cmd, batch)
            except Exception as exc:
                log(f"ERROR dispatching wake: {exc}")

    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()

    def on_message(msg: dict[str, Any]) -> None:
        if should_wake(
            msg,
            nick=args.nick,
            only_mentions=args.only_mentions,
            from_authors=from_authors,
            include_system=args.include_system,
        ):
            log(f"received #{msg.get('id')} from <{msg.get('author')}> in #{msg.get('channel')}")
            inbox.put(msg)

    backoff = 1.0
    try:
        while not stop_event.is_set():
            try:
                after_id = stream_sse(
                    board_url,
                    channel=channel,
                    after_id=after_id,
                    stop_event=stop_event,
                    on_message=on_message,
                )
                backoff = 1.0
                if not stop_event.is_set():
                    log("SSE stream closed by server; reconnecting in 1s...")
                    stop_event.wait(1.0)
            except (URLError, HTTPError, TimeoutError, OSError) as exc:
                if stop_event.is_set():
                    break
                log(f"SSE disconnected ({exc}); retrying in {backoff:.0f}s...")
                stop_event.wait(backoff)
                backoff = min(backoff * 2.0, 10.0)
    finally:
        update_status(board_url, args.nick, "offline", task="bridge stopped")
        if caffeinate_proc is not None:
            caffeinate_proc.terminate()
        log("bridge exited cleanly")


if __name__ == "__main__":
    main()
