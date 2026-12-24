"""Unread chats: when each chat last got a row the chat shows.

Conduit counts a chat unread when Hermes' listing reports more messages than
it had when the user last had the chat open. That count takes every stored
row, rows no chat draws included: a workstream's wake and the bare silence
marker answering it, a background turn's tool calls and tool results, a
compaction's summary. So any background turn in a Bot Chat lit the unread
dot with nothing new to read (hermes-conduit#3594). ``last_visible`` says
when each chat last got a row a person reads there: a user or assistant row
with words in it, not hidden (``display_kind`` "hidden"), not a compaction's
summary and not only a silence marker. A cron job's note counts. Conduit
then keeps the chat read when that time is no newer than when it was seen.

While a turn runs, what it has written on the way (its progress notes, and
the notice that started a background turn) doesn't count yet, so a chat
doesn't light up once per step. Once the turn ends the newest of them counts
like any row: some turns leave their answer beside a tool call.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from . import events
from . import pulse_hermes as hermes

# The most chats one read answers: a listing page.
MAX_IDS = 200
# A chat's newest rows looked at for one that isn't only a silence marker. A
# Bot Chat's background turns each end in one, so this goes far back; past it
# the chat is left out of the answer (not known), never answered None.
NEWEST_ROWS = 1000
# A turn's opening row can be stamped a moment before its lease is taken.
TURN_START_SLACK = 5.0
# User rows Hermes writes to start a turn on its own.
_MACHINE_KINDS = ("process_complete", "async_delegation_complete", "auto_continue")


def _visible_rows() -> str:
    """SQL: a user or assistant row the chat draws, by its stored fields."""
    return ("role IN ('user', 'assistant') AND active = 1 AND COALESCE(display_kind, '') != 'hidden' "
            "AND trim(COALESCE(content, ''), ' ' || char(9, 10, 13)) != '' AND " + hermes._not_summary())


def last_visible(home: Path, ids: Iterable[Any],
                 running: Optional[set[str]] = None) -> dict[str, Optional[float]]:
    """Per chat id, the time of its newest row the chat shows, or None when it
    has none. A chat this can't tell for is left out, and Conduit keeps its dot
    by count: ids past MAX_IDS, a chat whose newest NEWEST_ROWS shown rows are
    all silence markers, and one whose newest shown row's time isn't a number.
    Ids that aren't text are left out. Raises pulse_hermes.HermesUnreadable
    when state.db can't be read. A chat whose turn is running is added to
    ``running``: its answer leaves out what that turn has written so far."""
    found: dict[str, Optional[float]] = {}
    for chat_id, row in _newest_shown(home, ids, text_only=False, running=running).items():
        if row is None:
            found[chat_id] = None
        else:
            at = _seconds(row["timestamp"])
            if at is not None:
                found[chat_id] = at
    return found


# The most characters of a chat's newest message the chat list's preview line
# gets: more than a row shows on a wide window, so the client does the cut.
PREVIEW_CHARS = 300
# Hermes' footer under a prompt holding an @file:/@url: reference, for the
# model only (Conduit's bubble drops it, MessageNormalizer.removingContextFooter).
_CONTEXT_FOOTER = re.compile(r"(?:^|\n)--- (?:Context Warnings|Attached Context) ---[ \t]*(?:\r?\n|$)")
_PICTURE_ONLY = re.compile(r"(?:[ \t]*\[screenshot(?: detail=(?:low|high|auto))?\][ \t]*\n?)+")


def preview_text(role: str, content: Any) -> str:
    """A shown row as the chat list's preview line: a prompt as typed (no
    turn context, no reference footer, no picture markers), whitespace
    folded, cut at PREVIEW_CHARS. Empty when nothing a person typed or read
    is left."""
    text = content if isinstance(content, str) else ""
    if role == "note":
        # A picture or file the run delivered reads by its name, never its path on the host.
        text = _NOTE_REFERENCE.sub(lambda found: re.split(r"[/\\]", found.group(1).strip("`\"' ").rstrip("/\\"))[-1],
                                   text.strip())
        report = _CRON_NOTE.match(text)
        if report:
            rest = text[report.end():].strip()
            text = f"{report.group(1)}: {rest}" if rest else report.group(1)
    elif role == "user":
        text = hermes.typed(text)
        footer = _CONTEXT_FOOTER.search(text)
        if footer:
            text = text[:footer.start()]
        text = _PICTURE_ONLY.sub("\n", text)
    text = " ".join(text.split())
    return text[:PREVIEW_CHARS].rstrip()


def latest_preview(home: Path, ids: Iterable[Any]) -> dict[str, Optional[dict[str, Any]]]:
    """Per chat id, its newest message the chat shows, for the chat list's
    preview line (hermes-conduit#3717): ``{"role": "user"|"assistant"|"note",
    "text": ..., "at": seconds or None}``, or None when the chat has none.
    Rows ``last_visible`` passes over are passed over here too, and so is a
    prompt that was only pictures (its text is empty). A note Hermes wrote
    between turns (a cron report the plugin just shows) is stored as a user
    row, but nobody typed it: it reads as a "note", a cron report as its job's
    name and the report (issue 4809), never as "You: …". A chat this can't
    tell for is left out, as ``last_visible`` leaves it out. Raises
    pulse_hermes.HermesUnreadable when state.db can't be read."""
    found: dict[str, Optional[dict[str, Any]]] = {}
    for chat_id, row in _newest_shown(home, ids, text_only=True).items():
        if row is None:
            found[chat_id] = None
            continue
        role = "note" if _is_note(row) else row["role"]
        found[chat_id] = {"role": role, "text": preview_text(role, row["shown"]), "at": _seconds(row["timestamp"])}
    return found


# A cron report's first line as the plugin writes it (cron_bot_chat.HEADER).
_CRON_NOTE = re.compile(r'\A\[Cron job "(.+?)" report: shown in the chat, no reply asked for\][ \t]*(?:\r?\n|\Z)')
NOTE_KIND = "internal_notification"
# A report's line that is only a picture or file reference (cron_bot_chat.reference_tags).
_NOTE_REFERENCE = re.compile(r"(?m)^[ \t]*@(?:image|file):(.+?)[ \t]*$")


def _is_note(row: Any) -> bool:
    """A user row Hermes wrote as a note: typed so, or a cron report whose
    type a compaction's carry dropped (its first line still says what it is)."""
    if row["role"] != "user":
        return False
    kind = row["display_kind"] if "display_kind" in row.keys() else None
    # Its own words, without a summary a compaction folded in front of them.
    content = row["shown"] if isinstance(row["shown"], str) else ""
    return kind == NOTE_KIND or _CRON_NOTE.match(content.lstrip()) is not None


def _session(conn: sqlite3.Connection, session_id: str) -> Any:
    return conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()


def _is_own_chat(row: Any, parent_id: str) -> bool:
    """Whether a child of ``parent_id`` is a chat of its own, not the parent
    carried on: a branch, a reset, a subagent's run or a tool's session."""
    keys = row.keys()
    if "source" in keys and row["source"] == "tool":
        return True
    try:
        config = json.loads((row["model_config"] if "model_config" in keys else None) or "{}")
    except ValueError:
        config = {}
    return isinstance(config, dict) and any(
        config.get(marker) == parent_id for marker in ("_branched_from", "_delegate_from", "_reset_from"))


def _lease_ids(conn: sqlite3.Connection, chat_id: str) -> list[str]:
    """The chat's id and the ones it carries on after compactions: Hermes keys
    a turn's lease by the first of them."""
    ids = [chat_id]
    row = _session(conn, chat_id)
    while row is not None and row["parent_session_id"] and len(ids) < 100:
        parent_id = row["parent_session_id"]
        if parent_id in ids or _is_own_chat(row, parent_id):
            break
        row = _session(conn, parent_id)
        if row is None or row["end_reason"] != "compression":
            break
        ids.append(parent_id)
    return ids


def _turn_start(conn: sqlite3.Connection, chat_id: str) -> Optional[float]:
    """When the turn now running in the chat took its lease, or None."""
    try:
        ids = _lease_ids(conn, chat_id)
        row = conn.execute(
            f"SELECT MIN(acquired_at) AS at FROM session_turn_leases "
            f"WHERE expires_at > ? AND conversation_id IN ({', '.join('?' for _ in ids)})",
            (time.time(), *ids)).fetchone()
    except sqlite3.OperationalError as error:
        # A Hermes without turn leases: no chat reads as running.
        if "no such" not in str(error):
            raise
        return None
    return _seconds(row["at"])


def _written_on_the_way(row: Any, started: float) -> bool:
    """Whether the running turn wrote this row before its answer."""
    at = _seconds(row["timestamp"])
    if at is None:
        return False
    if row["role"] == "user":
        if at < started - TURN_START_SLACK:
            return False
        kind = row["display_kind"]
        # A watch, kanban or hook wake is typed as a note; a cron report, typed
        # the same, is something to read.
        if kind == NOTE_KIND:
            return not _CRON_NOTE.match((row["shown"] or "").lstrip())
        return kind in _MACHINE_KINDS
    return at >= started and row["tool_calls"] not in (None, "", "[]")


def _newest_shown(home: Path, ids: Iterable[Any], *, text_only: bool,
                  running: Optional[set[str]] = None) -> dict[str, Any]:
    """Per chat id (the first MAX_IDS text ids), its newest shown row that
    isn't only a silence marker (and, with ``text_only``, still has words
    once ``preview_text`` cleans it), or None when it has none in all its
    rows. A chat whose newest NEWEST_ROWS shown rows don't hold one is left
    out. With ``running``, a running turn's rows on the way are passed over
    and its chat added to it."""
    wanted = list(dict.fromkeys(i.strip() for i in ids if isinstance(i, str) and i.strip()))[:MAX_IDS]
    found: dict[str, Any] = {}
    if not wanted:
        return found
    conn = hermes._connect(home)
    try:
        # ``shown``: the row's own words, without a summary a compaction
        # folded into it (pulse_hermes._shown), which the preview reads.
        columns = f"role, content, {hermes._shown()} AS shown, display_kind, timestamp"
        if running is not None:
            stored = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
            columns += ", tool_calls" if "tool_calls" in stored else ", NULL AS tool_calls"
        query = f"SELECT {columns} FROM messages WHERE session_id = ? AND {_visible_rows()} ORDER BY id DESC LIMIT ?"
        for chat_id in wanted:
            started = None if running is None else _turn_start(conn, chat_id)
            if started is not None:
                running.add(chat_id)
            rows = 0
            for row in conn.execute(query, (chat_id, NEWEST_ROWS)):
                rows += 1
                if events.is_silent_response(row["content"]):
                    continue
                if started is not None and _written_on_the_way(row, started):
                    continue
                if text_only and not preview_text(row["role"], row["shown"]):
                    continue
                found[chat_id] = row
                break
            else:
                if rows < NEWEST_ROWS:
                    found[chat_id] = None
    except Exception as error:  # noqa: BLE001 - a store shaped differently reads as unreadable
        raise hermes.HermesUnreadable(str(error)) from error
    finally:
        conn.close()
    return found


def _seconds(value: Any) -> Optional[float]:
    """A stored row time as seconds, or None for one that isn't a number (an
    odd row shouldn't fail the whole answer)."""
    try:
        at = float(value)
    except (TypeError, ValueError):
        return None
    return at if at == at and at not in (float("inf"), float("-inf")) else None
