"""Conduit Studio for the agents on this host: the ``conduit_studio`` tool over MCP.

``hermes conduit-push studio-mcp`` speaks MCP on stdin and stdout, one JSON
message a line, so Claude Code, opencode or any MCP client here takes part in a
production the way agents on the user's computer do through Conduit's own
studio-mcp.js. Each call goes through studio_tool as this profile's bot would
make it. The protocol is spoken here rather than with the ``mcp`` package: Hermes
installs that only as an extra, and its API changed between versions.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from typing import Any, BinaryIO

from . import studio_tool

logger = logging.getLogger("hermes.plugins.conduit_push")

# The MCP revisions whose tools read as these do, newest first.
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
# How long a client that closed its end waits for its calls to be taken back.
CLOSE_WAIT_S = 2.0


class _Refused(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class _TakenBack(BaseException):
    """Ends a waiting call its client cancelled. Not an Exception: studio_tool
    answers those, and this one goes past it, dropping the queued request."""


def _content(result: Any) -> list[dict[str, Any]]:
    """The tool's answer as MCP content: its text, and its pictures as images."""
    if not isinstance(result, dict):
        return [{"type": "text", "text": str(result)}]
    content = []
    for part in result["content"]:
        if part["type"] == "image_url":
            # data:<mime>;base64,<data>
            head, data = part["image_url"]["url"].split(";base64,", 1)
            content.append({"type": "image", "data": data, "mimeType": head.removeprefix("data:")})
        else:
            content.append({"type": "text", "text": part["text"]})
    return content


class _Server:
    def __init__(self, profile: str, writer: BinaryIO) -> None:
        self.profile = profile
        self.writer = writer
        self.lock = threading.Lock()  # calls and threads
        # Apart from lock: a client that stops reading can still cancel or leave.
        self.writing = threading.Lock()
        self.calls: dict[Any, threading.Event] = {}
        self.threads: set[threading.Thread] = set()
        self.closing = False

    def send(self, message: dict[str, Any]) -> None:
        line = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.writing:
            try:
                self.writer.write(line)
                self.writer.flush()
            except (OSError, ValueError):
                pass  # the client is gone; its closed stdin ends the loop

    def take(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self.send({"id": None, "error": {"code": -32700, "message": "Not JSON"}})
            return
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            # an answer is nothing to refuse, and nothing here asks for one
            if not (isinstance(message, dict) and ("result" in message or "error" in message)):
                self.send({"id": None, "error": {"code": -32600, "message": "Not a request"}})
            return
        method = message["method"]
        params = message.get("params") or {}
        asked = message.get("id")
        if not isinstance(asked, (str, int)):
            if method == "notifications/cancelled" and isinstance(params, dict):
                self.cancel(params.get("requestId"))
            return
        try:
            if not isinstance(params, dict):
                raise _Refused(-32602, "params must be an object")
            if method == "tools/call":
                self.call(asked, params)
            else:
                self.send({"id": asked, "result": self.answer(method, params)})
        except _Refused as exc:
            self.send({"id": asked, "error": {"code": exc.code, "message": str(exc)}})

    @staticmethod
    def answer(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return {"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
                    "capabilities": {"tools": {}}, "serverInfo": {"name": "conduit-studio", "version": "1"}}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [{"name": studio_tool.TOOL_NAME, "description": studio_tool.SCHEMA["description"],
                               "inputSchema": studio_tool.SCHEMA["parameters"]}]}
        raise _Refused(-32601, f"Unknown method: {method}")

    def call(self, asked: str | int, params: dict[str, Any]) -> None:
        """Runs one tool call on its own thread: Studio can take minutes over a clip."""
        if params.get("name") != studio_tool.TOOL_NAME:
            raise _Refused(-32602, f"Unknown tool: {params.get('name')}")
        cancelled = threading.Event()

        def wait(seconds: float) -> None:
            if cancelled.wait(seconds):
                raise _TakenBack

        def run() -> None:
            try:
                result = studio_tool.handle(params.get("arguments"), profile=self.profile, sleep=wait)
                # one that finished as the client closed its end still says so
                if self.closing or not cancelled.is_set():
                    self.send({"id": asked, "result": {"content": _content(result)}})
            except _TakenBack:
                pass
            except Exception:  # noqa: BLE001 — a client must not be left waiting
                logger.warning("%s failed over MCP", studio_tool.TOOL_NAME, exc_info=True)
                self.send({"id": asked, "error": {"code": -32603, "message": f"{studio_tool.TOOL_NAME} failed"}})
            finally:
                with self.lock:
                    if self.calls.get(asked) is cancelled:
                        del self.calls[asked]
                    self.threads.discard(threading.current_thread())

        thread = threading.Thread(target=run, daemon=True)
        with self.lock:
            self.calls[asked] = cancelled
            self.threads.add(thread)
        thread.start()

    def cancel(self, asked: Any) -> None:
        with self.lock:
            cancelled = self.calls.get(asked) if isinstance(asked, (str, int)) else None
        if cancelled:
            cancelled.set()

    def close(self) -> None:
        self.closing = True
        with self.lock:
            threads = list(self.threads)
            for cancelled in self.calls.values():
                cancelled.set()
        for thread in threads:
            thread.join(CLOSE_WAIT_S)


def serve(profile: str, reader: BinaryIO, writer: BinaryIO) -> None:
    """Answers the client on ``reader`` and ``writer`` until it closes its end."""
    server = _Server(profile, writer)
    try:
        for line in iter(reader.readline, b""):
            if line.strip():
                server.take(line)
    finally:
        server.close()


def run(profile: str) -> None:
    out = sys.stdout
    # stdout is the client's: anything Hermes or a call prints goes to its log.
    sys.stdout = sys.stderr
    try:
        serve(profile, sys.stdin.buffer, out.buffer)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout = out
