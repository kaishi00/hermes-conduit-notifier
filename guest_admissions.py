"""What Hermes' own message queue says about a chat (its session authority, v1.0 and later).

Every message sent into a chat is a row of ``session_admissions`` in the
profile's ``state.db``, with who sent it (``principal_id``): this machine's
owner, from any app they're signed in to, or ``api`` for the API server, the
only door the guest lane uses. One turn of a chat runs at a time, and its row
is ``started`` until it ends. The guest lane reads two things from it:

* whether the turn starting now is the owner's (``owner_turn``), so a guest's
  message waiting behind it doesn't put a guest's rules on the owner's tools
  (notifier#1769);
* what a message to the chat would wait behind (``waiting``), so a guest's
  message is given to Hermes only once it can be answered: the API server
  reads the chat's history as the request arrives, and one sent during the
  owner's turn would show the model that request unanswered;
* a guest's own runs a gateway restart cut off (``lost_runs``), which hold the
  chat until they're settled.

Read-only. A Hermes without the table has no answer (None), and everything
stays as it was there.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Optional

_TIMEOUT_S = 1.0
_HOPS = 32
# This machine's owner (gateway/owner_identity.py): native Desktop, the TUI, the Webapp and a phone
# signed in all act as the owner's OS user. The API server ("api"), an automation, a schedule and a
# messaging account are never taken for them.
_OWNER_PREFIXES = ("uid:", "sid:")
# The plugin's own sends (work updates, Pulse, Watch jobs): nobody typed them.
_PLUGIN_REQUEST = "conduit-plugin-"


def _open(home: Any) -> Optional[sqlite3.Connection]:
    path = Path(home) / "state.db"
    if not path.exists():
        return None
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_TIMEOUT_S)
    connection.row_factory = sqlite3.Row
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_admissions'"
                          ).fetchone() is None:
        connection.close()
        return None
    return connection


def continues_compaction(child: Any, parent: Any) -> bool:
    """Whether ``child`` is ``parent``'s compression continuation: the parent
    ended in compression, and the child is no branch, reset, subagent's run or
    tool's session (whose model_config markers name their own parent;
    continuations inherit model_config, so only the parent's id counts)."""
    if parent["end_reason"] != "compression" or (child["source"] or "") == "tool":
        return False
    try:
        config = json.loads(child["model_config"] or "{}")
    except (TypeError, ValueError):
        config = {}
    config = config if isinstance(config, dict) else {}
    if parent["id"] in (config.get("_branched_from"), config.get("_reset_from"), config.get("_delegate_from")):
        return False
    return (child["started_at"] or 0) >= (parent["ended_at"] or 0)


def _chain(connection: sqlite3.Connection, session_id: str) -> list[str]:
    """The chat's sessions back through compaction: its messages queue on the
    first of them. A branch or a subagent's run is a chat of its own."""
    def row_of(value: Any) -> Optional[sqlite3.Row]:
        return connection.execute("SELECT id, source, parent_session_id, started_at, ended_at, end_reason, model_config "
                                  "FROM sessions WHERE id=?", (value,)).fetchone()

    found, child = [session_id], row_of(session_id)
    while child is not None and child["parent_session_id"] and len(found) < _HOPS:
        parent = row_of(child["parent_session_id"])
        if parent is None or parent["id"] in found or not continues_compaction(child, parent):
            break
        found.append(parent["id"])
        child = parent
    return found


def _rows(connection: sqlite3.Connection, ids: Optional[Iterable[str]], states: tuple[str, ...]) -> list[sqlite3.Row]:
    """The queue's rows in these states: of these sessions, or of every one (None)."""
    ids = None if ids is None else list(ids)
    where = "" if ids is None else f" AND target_session_id IN ({','.join('?' * len(ids))})"
    return connection.execute(
        f"SELECT admission_id, principal_id, request_id, payload_json, status, generation, target_session_id "
        f"FROM session_admissions WHERE status IN ({','.join('?' * len(states))}){where}",
        (*states, *(ids or ()))).fetchall()


def _typed_by_owner(row: sqlite3.Row) -> bool:
    if not str(row["principal_id"] or "").startswith(_OWNER_PREFIXES) \
            or str(row["request_id"] or "").startswith(_PLUGIN_REQUEST):
        return False
    payload = json.loads(row["payload_json"])
    native = payload.get("native_text_v1")
    return "api_turn_v1" not in payload and not payload.get("local_automation_v1") \
        and not (isinstance(native, dict) and native.get("automation"))


def owner_turn(home: Any, session_id: str) -> bool:
    """Whether the turn running in the chat now is one its owner sent. False
    whenever that isn't certain: no such table, nothing running, a read that
    fails, or any other sender."""
    try:
        connection = _open(home)
        if connection is None:
            return False
        try:
            running = _rows(connection, _chain(connection, session_id), ("started",))
            return bool(running) and all(_typed_by_owner(row) for row in running)
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
        return False


def waiting(home: Any, session_id: str) -> Optional[str]:
    """What a message to the chat would wait behind: "" for nothing,
    ``running`` for a turn running or queued, ``lost`` for one a restart cut
    off, which holds everything after it until it's settled. None when Hermes
    keeps no such queue. Raises sqlite3.Error or OSError when it can't be read."""
    connection = _open(home)
    if connection is None:
        return None
    try:
        states = {row["status"] for row in _rows(connection, _chain(connection, session_id),
                                                 ("started", "queued", "unknown"))}
    finally:
        connection.close()
    return "lost" if "unknown" in states else "running" if states else ""


def lost_runs(home: Any, guest_ids: Iterable[str], session_id: Optional[str] = None) -> dict[str, dict[str, int]]:
    """The guests' own messages a gateway restart cut off, in one chat or in
    all of the bot's: ``{session id: {admission id: generation}}``. Never the
    owner's, nor another use of the API server. Raises sqlite3.Error or OSError
    when it can't be read: unknown isn't "none"."""
    guests = frozenset(guest_ids)
    connection = _open(home)
    if connection is None:
        return {}
    found: dict[str, dict[str, int]] = {}
    try:
        for row in _rows(connection, None if session_id is None else _chain(connection, session_id), ("unknown",)):
            if row["principal_id"] != "api" or type(row["generation"]) is not int:
                continue
            try:
                author = json.loads(row["payload_json"])["api_turn_v1"]["turn_author"]
                mine = author["id"] in guests
            except (ValueError, TypeError, KeyError):
                continue
            if mine:
                found.setdefault(row["target_session_id"], {})[row["admission_id"]] = row["generation"]
        return found
    finally:
        connection.close()
