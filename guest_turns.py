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

``on_event`` (stage 2) hears ``run.started`` (its ``run_id``), each tool
event (``tool_name``, and ``tool_call_id`` where Hermes sends one: v1.0.4
doesn't) before its item goes to ``on_item``, ``approval.request``, and
``assistant.completed`` and ``run.completed``. Every event carries the
``session_id`` it ran in, a compression's new one included. An
``on_event`` that raises GuestTurnError ends the stream with its code: the
turn loop does that when it can't record a tool. ``stop_run`` stops a run
(``POST /v1/runs/{run_id}/stop``), ``answer_approval`` answers one of its
approvals (``POST /v1/runs/{run_id}/approval``), and ``tool_calls_since`` and
``turn_tool_calls`` read which of a turn's tool calls have a result saved in
the transcript (the second also finds the turn's own user row by
``prompt_digest``, so only that turn's calls are counted by name).

An approval the turn asks for (``approval.request``) holds the run until
``answer_approval`` answers it. Only timings, sizes and codes are logged, never the key or a
message.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, urlencode, urlsplit

from . import guest_protocol, room_setup

logger = logging.getLogger(__name__)

SOURCE = "conduit_guest"
# Hermes' mark on a note put into a chat with no turn (cron_bot_chat.write_note).
NOTE_KIND = "internal_notification"
REMINDER_MARK = "conduit_guest_reminder"  # on a guest's reminder written into their chat
# The longest the stream may go without a line. The API server writes a
# keepalive comment after 10 s with nothing else to send.
FRAME_TIMEOUT_S = 30.0
REQUEST_TIMEOUT_S = 30.0
_TOOL_EVENTS = {"tool.started": "started", "tool.completed": "completed", "tool.failed": "failed"}
_FAILED_EVENTS = frozenset({"run.failed", "run.cancelled", "error"})
# What on_event hears. The two completions carry the session the turn ended in (a compression's new one).
_HEARD_EVENTS = frozenset({"run.started", "approval.request", "assistant.completed", "run.completed", *_TOOL_EVENTS})


class GuestTurnError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


# What a call to a profile's API server can raise past its own codes: ``api_endpoint`` (a profile home or
# Hermes that can't be read) and ``_check_target`` (an address or key that isn't one). Callers that go on
# past one failed call (stopping a revoked guest's runs, deleting their chats) catch these.
API_ERRORS = (GuestTurnError, ValueError, OSError)


@dataclass
class TurnResult:
    text: str
    usage: dict = field(default_factory=dict)
    failed: Optional[str] = None
    # The clock's reading when the first delta came, or None.
    first_delta_at: Optional[float] = None
    # run.completed's messages (the turn's rows as Hermes saved them: the reply's raw text, with its
    # MEDIA: tags, and conduit_show's answers), [] when none came.
    messages: list = field(default_factory=list)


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


def delete_chat(api_url: str, api_key: str, session_id: str) -> bool:
    """Deletes the guest's session. Best effort: what goes wrong is logged,
    and the answer is False (True when the API server answered 2xx)."""
    _check_target(api_url, api_key)
    try:
        status, _ = _request(api_url, api_key, "DELETE", _session_path(session_id), None)
    except (OSError, http.client.HTTPException) as exc:
        logger.info("Guest chat not deleted: the API server didn't answer (%s)", type(exc).__name__)
        return False
    if not 200 <= status < 300:
        logger.info("Guest chat not deleted: the API server answered %d", status)
        return False
    return True


def list_sessions(api_url: str, api_key: str, *, limit: int = 50, offset: int = 0) -> list[dict]:
    """One page of the bot's chat list (``GET /api/sessions``, no
    ``include_children``, so Hermes leaves out the child sessions and the hidden
    ones). Each row is ``{id, title, updated_at, source, pinned, archived}``. Hermes
    back-fills every pinned session onto every page (archived ones too), past
    ``limit``, so a page can hold more than ``limit`` rows and repeat rows of an
    earlier page. Raises
    GuestTurnError ``api_server_off`` / ``api_key_refused`` / ``list_failed``."""
    query = urlencode({"limit": int(limit), "offset": int(offset)})
    body = _get_json(api_url, api_key, f"/api/sessions?{query}")
    rows = body.get("data") if isinstance(body, dict) else None
    if body is None or not isinstance(rows, list):
        raise GuestTurnError("list_failed", "the API server's chat list wasn't readable")
    return [{**_session_summary(row), "pinned": row.get("pinned") is True, "archived": row.get("archived") is True}
            for row in rows if isinstance(row, dict) and _text(row.get("id"))]


def get_session(api_url: str, api_key: str, session_id: str) -> Optional[dict]:
    """One session's metadata (``GET /api/sessions/{id}``), or None when Hermes
    has no such session: the list's four fields plus the marks that say what
    kind of session it is (``parent_session_id``, ``hidden``, ``archived``,
    ``is_internal_child``). Never its prompt or model."""
    _check_target(api_url, api_key)
    status, raw = _get(api_url, api_key, _session_path(session_id))
    if status == 404:
        return None
    body = _json_of(status, raw, "get_failed")
    row = body.get("session") if isinstance(body, dict) else None
    if not isinstance(row, dict) or not _text(row.get("id")):
        raise GuestTurnError("get_failed", "the API server's session wasn't readable")
    return {**_session_summary(row), "parent_session_id": _text(row.get("parent_session_id")) or None,
            "hidden": bool(row.get("hidden")), "archived": bool(row.get("archived")),
            "is_internal_child": bool(row.get("is_internal_child"))}


# Rows asked for at a time while paging back to the ones before a message.
_PAGE_ROWS = 200
_MAX_PAGES = 25


def read_messages(api_url: str, api_key: str, session_id: str, *, before: Optional[int],
                  limit: int = 40, hidden: bool = False) -> dict:
    """Up to ``limit`` user and assistant messages older than message id
    ``before`` (the newest when None), oldest first, as
    ``{messages: [{id, role, text, at, tools?}], more}``. Only text goes out: a
    tool call is named by its tool (``tools``), never its arguments, and a tool's
    result, reasoning and system rows are left out. ``more`` says older ones
    exist. ``hidden`` adds the user rows a chat hides, marked so (a hidden row can hold a message that isn't:
    guest_joined), and ``session``, the one the chat goes on in. Raises GuestTurnError ``not_found`` for a
    session Hermes doesn't have."""
    _check_target(api_url, api_key)
    limit = max(1, int(limit))
    kept: dict[int, dict] = {}
    rows_by_id: dict[int, dict] = {}
    raw_rows, session = 0, None
    for _ in range(_MAX_PAGES):
        query = urlencode({"order": "latest", "limit": _PAGE_ROWS, "offset": raw_rows})
        status, raw = _get(api_url, api_key, f"{_session_path(session_id)}/messages?{query}")
        if status == 404:
            raise GuestTurnError("not_found", "the API server has no such chat")
        body = _json_of(status, raw, "read_failed")
        rows = body.get("data") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise GuestTurnError("read_failed", "the API server's messages weren't readable")
        raw_rows += len(rows)
        for row in rows:
            if isinstance(row, dict) and type(row.get("id")) is int:
                rows_by_id[row["id"]] = row
            message = _message(row)
            if message is None and hidden and isinstance(row, dict) and row.get("role") == "user" and row.get("display_kind") == "hidden":
                message = _message({**row, "display_kind": None})
                if message is not None:
                    message["hidden"] = True
            if message is not None and (before is None or message["id"] < before):
                kept[message["id"]] = message
        session = session or body.get("session_id")
        pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
        if len(kept) > limit or not rows or not pagination.get("has_more"):
            exhausted = False
            break
    else:
        exhausted = True  # paged as far as it goes: say there may be more
    _pair_shows(rows_by_id, kept)
    ordered = sorted(kept.values(), key=lambda m: m["id"])
    return {"messages": ordered[-limit:], "more": exhausted or len(ordered) > limit,
            **({"session": session if isinstance(session, str) else None} if hidden else {})}


SHOW_TOOL = "conduit_show"


def show_answers(rows: list[dict]) -> list[dict]:
    """conduit_show's answers among a turn's rows (its tool rows' JSON), oldest first. Only that
    tool's: no other tool's result, nor any call's arguments, is read."""
    answers: list[dict] = []
    show_calls: set[str] = set()
    for row in rows:
        if row.get("role") == "assistant":
            for call in row.get("tool_calls") or []:
                if isinstance(call, dict) and isinstance(call.get("id"), str) and SHOW_TOOL in _tool_names([call]):
                    show_calls.add(call["id"])
        elif row.get("role") == "tool" and (row.get("tool_call_id") in show_calls
                                            or row.get("tool_name") == SHOW_TOOL or row.get("name") == SHOW_TOOL):
            answer = _show_answer(row.get("content"))
            if answer is not None:
                answers.append(answer)
    return answers


def _show_answer(content: Any) -> Optional[dict]:
    text = _content_text(content)
    try:
        answer = json.loads(text) if text else None
    except ValueError:
        return None
    return answer if isinstance(answer, dict) and answer.get("ok") is True else None


def _pair_shows(rows_by_id: dict[int, dict], kept: dict[int, dict]) -> None:
    """Puts each turn's conduit_show answers (``show``) on the assistant message that follows them."""
    pending: list[dict] = []
    turn_rows: list[dict] = []
    for mid in sorted(rows_by_id):
        row = rows_by_id[mid]
        role = row.get("role")
        if role == "user":
            pending, turn_rows = [], []
            continue
        turn_rows.append(row)
        if role == "tool":
            pending = show_answers(turn_rows)
        elif role == "assistant" and pending and mid in kept and kept[mid].get("text"):
            kept[mid]["show"] = pending
            pending, turn_rows = [], []


def _message(row: Any) -> Optional[dict]:
    if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
        return None
    mid = row.get("id")
    if isinstance(mid, bool) or not isinstance(mid, int):
        return None
    if row.get("display_kind") == "hidden":
        return None
    text = _content_text(row.get("content"))
    tools = _tool_names(row.get("tool_calls")) if row["role"] == "assistant" else []
    pictures = _picture_digests(row.get("content")) if row["role"] == "user" else []
    if not text and not tools and not pictures:
        return None
    stamp = row.get("timestamp")
    message = {"id": mid, "role": row["role"], "text": text,
               "at": int(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else 0}
    marks = row.get("display_metadata")
    # A compaction folded into the note's row takes its kind away and leaves its marks.
    if row.get("display_kind") == NOTE_KIND or (isinstance(marks, dict) and marks.get(REMINDER_MARK) is True):
        message["note"] = True  # written into the chat between turns, by nobody in it (guest_chats._with_authors)
    if tools:
        message["tools"] = tools
    if pictures:
        message["pictures"] = pictures
    return message


def _picture_digests(content: Any) -> list[str]:
    """The sha-256 of each picture a user message sent as a data-URL image part (a guest's upload,
    found again by its digest); never the picture itself."""
    digests: list[str] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict) or part.get("type") not in ("image_url", "input_image"):
            continue
        url = part.get("image_url")
        url = url.get("url") if isinstance(url, dict) else url
        if not isinstance(url, str) or not url.startswith("data:") or ";base64," not in url:
            continue
        try:
            digests.append(hashlib.sha256(base64.b64decode(url.split(";base64,", 1)[1], validate=True)).hexdigest())
        except (ValueError, binascii.Error):
            continue
    return digests


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # multimodal parts: the text ones
        return "".join(part["text"] for part in content
                       if isinstance(part, dict) and part.get("type") in ("text", "input_text")
                       and isinstance(part.get("text"), str))
    return ""


def _tool_names(calls: Any) -> list[str]:
    names: list[str] = []
    for call in calls if isinstance(calls, list) else []:
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        name = function.get("name") if isinstance(function, dict) else call.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _session_summary(row: dict) -> dict:
    stamp = row.get("last_active")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        stamp = row.get("started_at")
    return {"id": _text(row.get("id")), "title": _text(row.get("title")),
            "updated_at": int(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else 0,
            "source": _text(row.get("source"))}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _get(api_url: str, api_key: str, path: str) -> tuple[int, bytes]:
    try:
        return _request(api_url, api_key, "GET", path, None)
    except (OSError, http.client.HTTPException) as exc:
        logger.info("Guest chat read failed: the API server didn't answer (%s)", type(exc).__name__)
        raise GuestTurnError("api_server_off", "the API server didn't answer") from None


def _get_json(api_url: str, api_key: str, path: str) -> Any:
    _check_target(api_url, api_key)
    status, raw = _get(api_url, api_key, path)
    return _json_of(status, raw, "list_failed")


def _json_of(status: int, raw: bytes, failed: str) -> Any:
    if status in (401, 403):
        raise GuestTurnError("api_key_refused", f"the API server refused the key ({status})")
    if not 200 <= status < 300:
        logger.info("Guest chat read: the API server answered %d (%d bytes)", status, len(raw))
        raise GuestTurnError(failed, f"the API server answered {status}")
    try:
        return json.loads(raw)
    except ValueError:
        raise GuestTurnError(failed, "the API server's answer wasn't JSON") from None


def stop_run(api_url: str, api_key: str, run_id: str) -> bool:
    """Asks the API server to stop a run (``POST /v1/runs/{run_id}/stop``).
    True when it answered 2xx (stopping, or already ended), 404 (no such
    run) or 409 ``run_not_active`` (not running in the gateway): nothing is
    left to stop;
    anything else is logged by code and is False."""
    _check_target(api_url, api_key)
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("run_id is required")
    try:
        status, raw = _request(api_url, api_key, "POST", f"/v1/runs/{quote(run_id, safe='')}/stop", {})
    except (OSError, http.client.HTTPException) as exc:
        logger.info("Guest run not stopped: the API server didn't answer (%s)", type(exc).__name__)
        return False
    if status == 404 or (status == 409 and _error_code(raw) == "run_not_active"):
        return True
    if not 200 <= status < 300:
        logger.info("Guest run not stopped: the API server answered %d", status)
        return False
    return True


def _error_code(raw: bytes) -> Optional[str]:
    """An OpenAI-style error answer's ``error.code``, None when it has none."""
    try:
        error = json.loads(raw).get("error")
    except (ValueError, AttributeError):
        return None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def answer_approval(api_url: str, api_key: str, run_id: str, choice: str, request_id: str,
                    generation: Optional[int] = None) -> None:
    """Answers one pending approval of a run (``POST /v1/runs/{run_id}/approval``
    with ``choice`` and ``request_id``, and the ``execution_generation`` the
    request came with when it had one: Hermes' session authority refuses an
    answer without it, 400). Raises GuestTurnError
    ``api_server_off`` / ``api_key_refused``, ``prompt_closed`` when Hermes has
    no such approval pending (answered, withdrawn or timed out: 404, 409) or
    refuses this answer to it outright (400: a request id, choice or scope it
    won't take, which asking again can't change), or ``approval_failed``."""
    _check_target(api_url, api_key)
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("run_id is required")
    if choice not in ("once", "deny"):
        raise ValueError("a guest's approval reaches Hermes as once or deny")
    body: dict[str, Any] = {"choice": choice, "request_id": request_id}
    if type(generation) is int:
        body["execution_generation"] = generation
    try:
        status, raw = _request(api_url, api_key, "POST", f"/v1/runs/{quote(run_id, safe='')}/approval", body)
    except (OSError, http.client.HTTPException) as exc:
        logger.info("Guest approval not answered: the API server didn't answer (%s)", type(exc).__name__)
        raise GuestTurnError("api_server_off", "the API server didn't answer") from None
    if status in (401, 403):
        raise GuestTurnError("api_key_refused", f"the API server refused the key ({status})")
    if status in (400, 404, 409):
        logger.info("Guest approval not answered: Hermes has none pending or refused it (%d)", status)
        raise GuestTurnError("prompt_closed", "no such approval is pending")
    if not 200 <= status < 300:
        logger.info("Guest approval not answered: the API server answered %d (%d bytes)", status, len(raw))
        raise GuestTurnError("approval_failed", f"the API server answered {status}")


def prompt_digest(message: Any) -> str:
    """The sha-256 of the message a turn sent (its text parts, for one with
    pictures), as the ledger keeps it: how a restart finds the turn's own user
    row without keeping its text."""
    return hashlib.sha256(_content_text(message).encode("utf-8")).hexdigest()


def tool_calls_since(api_url: str, api_key: str, session_id: str, *, since: float) -> list[tuple[str, str, bool]]:
    """The tool calls the transcript holds from ``since`` (a turn's start, epoch
    seconds) on, oldest first: ``(call_id, name, has_result)``, where
    ``has_result`` says a ``tool`` row with that call's id was saved. Raises
    GuestTurnError like ``read_messages``."""
    return _calls(_rows_since(api_url, api_key, session_id, since=since))


def turn_tool_calls(api_url: str, api_key: str, session_id: str, *, since: float,
                    prompt_sha: Optional[str]) -> tuple[list[tuple[str, str, bool]], list[tuple[str, str, bool]]]:
    """Two lists of ``(call_id, name, has_result)`` from one read of the
    transcript from ``since`` on: every call, and the turn's own, which are the
    calls after the last user row whose text has the digest ``prompt_sha`` and
    before the next user row. With no such row (or no digest) the second list
    is empty: nothing there is provably the turn's. A result row counts
    wherever it is. Raises GuestTurnError like ``read_messages``."""
    rows = _rows_since(api_url, api_key, session_id, since=since)
    every = _calls(rows)
    own_at = None
    if prompt_sha:
        for index, row in enumerate(rows):
            if row.get("role") == "user" and prompt_digest(_content_text(row.get("content"))) == prompt_sha:
                own_at = index
    if own_at is None:
        return every, []
    own_rows: list[dict] = []
    for row in rows[own_at + 1:]:
        if row.get("role") == "user":
            break
        own_rows.append(row)
    results = {row["tool_call_id"] for row in rows
               if row.get("role") == "tool" and isinstance(row.get("tool_call_id"), str)}
    own = [(call_id, name, call_id in results) for call_id, name, _ in _calls(own_rows)]
    return every, own


def own_rows(api_url: str, api_key: str, session_id: str, *, since: float, prompt_sha: str) -> list[dict]:
    """The transcript rows a turn made: those after the user row whose text has
    the digest ``prompt_sha`` and before the next one. [] when it isn't there."""
    rows = _rows_since(api_url, api_key, session_id, since=since)
    at = next((index for index in range(len(rows) - 1, -1, -1) if rows[index].get("role") == "user"
               and prompt_digest(_content_text(rows[index].get("content"))) == prompt_sha), None)
    own: list[dict] = []
    for row in rows[at + 1:] if at is not None else ():
        if row.get("role") == "user":
            break
        own.append(row)
    return own


def _rows_since(api_url: str, api_key: str, session_id: str, *, since: float) -> list[dict]:
    """The transcript's rows from ``since`` on, in id order."""
    _check_target(api_url, api_key)
    rows: dict[int, dict] = {}
    offset = 0
    for _ in range(_MAX_PAGES):
        query = urlencode({"order": "latest", "limit": _PAGE_ROWS, "offset": offset})
        status, raw = _get(api_url, api_key, f"{_session_path(session_id)}/messages?{query}")
        if status == 404:
            raise GuestTurnError("not_found", "the API server has no such chat")
        body = _json_of(status, raw, "read_failed")
        page = body.get("data") if isinstance(body, dict) else None
        if not isinstance(page, list):
            raise GuestTurnError("read_failed", "the API server's messages weren't readable")
        offset += len(page)
        older = False
        for row in page:
            if not isinstance(row, dict) or isinstance(row.get("id"), bool) or not isinstance(row.get("id"), int):
                continue
            stamp = row.get("timestamp")
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp < since:
                older = True
                continue
            rows[row["id"]] = row
        pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
        if older or not page or not pagination.get("has_more"):
            break
    return [row for _, row in sorted(rows.items())]


def _calls(rows: list[dict]) -> list[tuple[str, str, bool]]:
    calls: list[tuple[str, str]] = []
    results: set[str] = set()
    for row in rows:
        if row.get("role") == "tool" and isinstance(row.get("tool_call_id"), str):
            results.add(row["tool_call_id"])
        elif row.get("role") == "assistant" and isinstance(row.get("tool_calls"), list):
            for call in row["tool_calls"]:
                if not isinstance(call, dict) or not isinstance(call.get("id"), str):
                    continue
                function = call.get("function")
                name = function.get("name") if isinstance(function, dict) else call.get("name")
                if isinstance(name, str) and name:
                    calls.append((call["id"], name))
    return [(call_id, name, call_id in results) for call_id, name in calls]


def run_turn(api_url: str, api_key: str, session_id: str, text: Any, *, author: dict,
             on_item: Callable[[dict], None], on_event: Optional[Callable[[str, dict], None]] = None,
             timeout_s: float = 600, clock: Callable[[], float] = time.monotonic) -> TurnResult:
    """Sends ``text`` into the session as ``author`` and streams the reply's
    items to ``on_item``. The result's text is the completed reply, or what
    streamed before the turn went wrong."""
    _check_target(api_url, api_key)
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id is required")
    if not (isinstance(text, str) and text) and not (isinstance(text, list) and text):
        raise ValueError("text is required: a string, or a list of content parts")
    if not isinstance(author, dict):
        raise ValueError("author is an object")
    if not timeout_s or timeout_s <= 0:
        raise ValueError("timeout_s is positive")
    turn = _Turn(on_item, clock, on_event)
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

    def __init__(self, on_item: Callable[[dict], None], clock: Callable[[], float],
                 on_event: Optional[Callable[[str, dict], None]] = None) -> None:
        self.on_item = on_item
        self.on_event = on_event
        self.clock = clock
        self.deltas: list[str] = []
        self.completed: Optional[str] = None
        self.messages: list[dict] = []
        self.usage: dict = {}
        self.failed: Optional[str] = None
        self.first_delta_at: Optional[float] = None
        self.first_delta_wall: Optional[float] = None
        self.items = 0

    def event(self, name: str, data: dict) -> bool:
        """Takes one event in. True once the turn is over (``done``). Raises
        GuestTurnError when ``on_event`` refuses the event."""
        if self.on_event is not None and name in _HEARD_EVENTS:
            self.on_event(name, data)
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
            if isinstance(data.get("messages"), list):
                self.messages = [row for row in data["messages"] if isinstance(row, dict)]
        elif name in _FAILED_EVENTS:
            self.failed = "turn_failed"
        elif name == "approval.request":
            logger.info("Guest turn asked for an approval; the run waits for its answer")
        return False

    def _item(self, item: dict) -> None:
        self.items += 1
        self.on_item(item)

    def result(self) -> TurnResult:
        streamed = "".join(self.deltas)
        text = self.completed if self.completed is not None and self.failed is None else streamed
        return TurnResult(text=text, usage=self.usage if self.failed is None else {}, failed=self.failed,
                          first_delta_at=self.first_delta_at, messages=self.messages if self.failed is None else [])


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
                    if hasattr(turn, "keepalive"):
                        try:
                            turn.keepalive()
                        except GuestTurnError as exc:
                            return exc.code
                    continue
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
                try:
                    over = isinstance(payload, dict) and turn.event(name, payload)
                except GuestTurnError as exc:
                    return exc.code
                if over:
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

