"""A guest's turn, run through the owner's API server (guest access, stage 1).

The guest lane runs each guest turn in the bot's profile through Hermes' API
server: ``create_chat`` makes the session (``POST /api/sessions``), and
``run_turn`` sends one message into it and reads the reply as it streams
(``POST /api/sessions/{id}/chat/stream``, server-sent events). Each text delta
and tool change becomes a stream item for ``on_item`` (the stream pump's
``feed``), in the order Hermes sent them; ``tool.progress`` and the rest are
left out. ``delete_chat`` takes the session away again.

``run_turn`` doesn't raise for a turn that goes wrong. Its result names why:

* ``api_server_off``: nothing answers at the API server's address.
* ``api_key_refused``: the API server refused the profile's key (401 or 403).
* ``turn_failed``: Hermes refused the turn or the run failed (``run.failed``,
  ``run.cancelled``, ``error``).
* ``stream_lost``: the stream ended before ``done``, or went quiet past
  FRAME_TIMEOUT_S (the API server sends a keepalive every 10 s).
* ``turn_timeout``: the turn ran past its ``timeout_s``.

An approval the turn asks for (``approval.request``) is logged and the turn
waits for it: stage 2 routes approvals. Only timings, sizes and codes are
logged, never the key or a message.
"""

from __future__ import annotations

import http.client
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

from . import guest_protocol, room_setup

logger = logging.getLogger(__name__)

SOURCE = "conduit_guest"
# The longest the stream may go without a line. The API server writes a
# keepalive comment after 10 s with nothing else to send.
FRAME_TIMEOUT_S = 30.0
REQUEST_TIMEOUT_S = 30.0
_TOOL_EVENTS = {"tool.started": "started", "tool.completed": "completed", "tool.failed": "failed"}
_FAILED_EVENTS = frozenset({"run.failed", "run.cancelled", "error"})


class GuestTurnError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass
class TurnResult:
    text: str
    usage: dict = field(default_factory=dict)
    failed: Optional[str] = None
    # The clock's reading when the first delta came, or None.
    first_delta_at: Optional[float] = None


def api_endpoint(home: Any, profile: str, *, hermes: Optional[room_setup.Hermes] = None) -> tuple[str, str]:
    """The API server's address for ``profile`` (``room_setup.local_api_url``)
    and the key that profile's home ``.env`` gives it. The API server serves a
    named profile only with a key of its own, so with none set this raises
    GuestTurnError ``api_server_off``."""
    home = Path(home)
    if hermes is None:
        try:
            hermes = room_setup.Hermes.load()
        except room_setup.SetupError as exc:
            raise GuestTurnError(exc.code, str(exc)) from None
    key = dict(hermes.read_env(home / ".env")).get(room_setup.KEY_ENV)
    if not isinstance(key, str) or not hermes.usable_key(key):
        raise GuestTurnError("api_server_off", f"profile {profile} has no API server key")
    return room_setup.local_api_url(hermes, home, profile), key.strip()


def create_chat(api_url: str, api_key: str, *, guest_id: str) -> str:
    """Makes an empty session for the guest's chat and returns its id, which
    is the chat id in the guest's envelopes."""
    _check_target(api_url, api_key)
    if not isinstance(guest_id, str) or not guest_id:
        raise ValueError("guest_id is required")
    started = time.monotonic()
    try:
        status, raw = _request(api_url, api_key, "POST", "/api/sessions", {"source": SOURCE})
    except (OSError, http.client.HTTPException) as exc:
        logger.info("Guest chat not made: the API server didn't answer (%s)", type(exc).__name__)
        raise GuestTurnError("api_server_off", "the API server didn't answer") from None
    if status in (401, 403):
        logger.info("Guest chat not made: the API server refused the key (%d)", status)
        raise GuestTurnError("api_key_refused", f"the API server refused the key ({status})")
    session_id = None
    if 200 <= status < 300:
        try:
            session = json.loads(raw).get("session")
            session_id = session.get("id") if isinstance(session, dict) else None
        except (ValueError, AttributeError):
            session_id = None
    if not isinstance(session_id, str) or not guest_protocol.CHAT_ID.match(session_id):
        logger.info("Guest chat not made: the API server answered %d (%d bytes)", status, len(raw))
        raise GuestTurnError("create_failed", f"the API server didn't make the chat ({status})")
    logger.info("Guest chat made for %s in %.2f s", guest_id, time.monotonic() - started)
    return session_id


def delete_chat(api_url: str, api_key: str, session_id: str) -> None:
    """Deletes the guest's session. Best effort: what goes wrong is logged."""
    _check_target(api_url, api_key)
    try:
        status, _ = _request(api_url, api_key, "DELETE", _session_path(session_id), None)
    except (OSError, http.client.HTTPException) as exc:
        logger.info("Guest chat not deleted: the API server didn't answer (%s)", type(exc).__name__)
        return
    if not 200 <= status < 300:
        logger.info("Guest chat not deleted: the API server answered %d", status)


def run_turn(api_url: str, api_key: str, session_id: str, text: str, *, author: dict,
             on_item: Callable[[dict], None], timeout_s: float = 600,
             clock: Callable[[], float] = time.monotonic) -> TurnResult:
    """Sends ``text`` into the session as ``author`` and streams the reply's
    items to ``on_item``. The result's text is the completed reply, or what
    streamed before the turn went wrong."""
    _check_target(api_url, api_key)
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id is required")
    if not isinstance(text, str) or not text:
        raise ValueError("text is required")
    if not isinstance(author, dict):
        raise ValueError("author is an object")
    if not timeout_s or timeout_s <= 0:
        raise ValueError("timeout_s is positive")
    turn = _Turn(on_item, clock)
    started = time.monotonic()
    turn.failed = _stream(turn, api_url, api_key, _session_path(session_id) + "/chat/stream",
                          {"message": text, "author": author}, clock() + timeout_s)
    result = turn.result()
    logger.info("Guest turn %s in %.2f s: first delta after %s, %d items, %d chars",
                result.failed or "done", time.monotonic() - started,
                "-" if turn.first_delta_wall is None else f"{turn.first_delta_wall - started:.2f} s",
                turn.items, len(result.text))
    return result


class _Turn:
    """What one turn's stream has said so far."""

    def __init__(self, on_item: Callable[[dict], None], clock: Callable[[], float]) -> None:
        self.on_item = on_item
        self.clock = clock
        self.deltas: list[str] = []
        self.completed: Optional[str] = None
        self.usage: dict = {}
        self.failed: Optional[str] = None
        self.first_delta_at: Optional[float] = None
        self.first_delta_wall: Optional[float] = None
        self.items = 0

    def event(self, name: str, data: dict) -> bool:
        """Takes one event in. True once the turn is over (``done``)."""
        if name == "done":
            return True
        if name == "assistant.delta":
            delta = data.get("delta")
            if isinstance(delta, str) and delta:
                if self.first_delta_at is None:
                    self.first_delta_at = self.clock()
                    self.first_delta_wall = time.monotonic()
                self.deltas.append(delta)
                self._item({"t": "delta", "text": delta})
        elif name in _TOOL_EVENTS:
            tool = data.get("tool_name")
            if isinstance(tool, str) and tool:
                self._item({"t": "tool", "name": tool, "state": _TOOL_EVENTS[name]})
        elif name == "assistant.completed":
            if isinstance(data.get("content"), str):
                self.completed = data["content"]
        elif name == "run.completed":
            if isinstance(data.get("usage"), dict):
                self.usage = dict(data["usage"])
        elif name in _FAILED_EVENTS:
            self.failed = "turn_failed"
        elif name == "approval.request":
            logger.info("Guest turn asked for an approval; stage 1 leaves it waiting")
        return False

    def _item(self, item: dict) -> None:
        self.items += 1
        self.on_item(item)

    def result(self) -> TurnResult:
        streamed = "".join(self.deltas)
        text = self.completed if self.completed is not None and self.failed is None else streamed
        return TurnResult(text=text, usage=self.usage if self.failed is None else {}, failed=self.failed,
                          first_delta_at=self.first_delta_at)


def _stream(turn: _Turn, api_url: str, api_key: str, path: str, body: dict, deadline: float) -> Optional[str]:
    """Runs the stream into ``turn``. Returns the failure code, or None."""
    conn = _connection(api_url, FRAME_TIMEOUT_S)
    try:
        try:
            conn.request("POST", _base_path(api_url) + path, body=json.dumps(body).encode(),
                         headers=_headers(api_key, accept="text/event-stream"))
            response = conn.getresponse()
        except (OSError, http.client.HTTPException):
            return "api_server_off"
        if response.status in (401, 403):
            return "api_key_refused"
        if response.status != 200:
            return "turn_failed"
        name: Optional[str] = None
        data: list[str] = []
        while True:
            try:
                raw = response.readline()
            except (OSError, http.client.HTTPException):  # socket.timeout included: FRAME_TIMEOUT_S of quiet
                return "turn_timeout" if turn.clock() >= deadline else (turn.failed or "stream_lost")
            if turn.clock() >= deadline:
                return "turn_timeout"
            if not raw:
                return turn.failed or "stream_lost"
            if not raw.endswith(b"\n"):
                return turn.failed or "stream_lost"  # the stream ended inside a line
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                if line.startswith(":"):
                    continue  # a keepalive
                key, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if key == "event":
                    name = value
                elif key == "data":
                    data.append(value)
                continue
            if name is not None and data:
                try:
                    payload = json.loads("\n".join(data))
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and turn.event(name, payload):
                    return turn.failed
            name, data = None, []
    finally:
        conn.close()


def _request(api_url: str, api_key: str, method: str, path: str, body: Optional[dict]) -> tuple[int, bytes]:
    conn = _connection(api_url, REQUEST_TIMEOUT_S)
    try:
        conn.request(method, _base_path(api_url) + path,
                     body=None if body is None else json.dumps(body).encode(),
                     headers=_headers(api_key, accept="application/json"))
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _connection(api_url: str, timeout: float) -> http.client.HTTPConnection:
    parts = urlsplit(api_url)
    kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    return kind(parts.hostname or "", parts.port, timeout=timeout)


def _base_path(api_url: str) -> str:
    return urlsplit(api_url).path.rstrip("/")


def _session_path(session_id: str) -> str:
    return f"/api/sessions/{quote(session_id, safe='')}"


def _headers(api_key: str, *, accept: str) -> dict:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "Accept": accept}


def _check_target(api_url: str, api_key: str) -> None:
    if not isinstance(api_url, str) or urlsplit(api_url).scheme not in ("http", "https") or not urlsplit(
            api_url).hostname:
        raise ValueError("api_url is an http(s) address")
    if not isinstance(api_key, str) or not api_key:
        raise ValueError("api_key is required")

