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


def _chain(connection: sqlite3.Connection, session_id: str) -> list[str]:
    """The chat's sessions back through compaction: its messages queue on the first of them."""
    found = [session_id]
    while len(found) < _HOPS:
        row = connection.execute(
            "SELECT p.id FROM sessions c JOIN sessions p ON p.id=c.parent_session_id "
            "WHERE c.id=? AND p.end_reason='compression'", (found[-1],)).fetchone()
        if row is None or row[0] in found:
            break
        found.append(row[0])
    return found


def _rows(connection: sqlite3.Connection, ids: Iterable[str], states: tuple[str, ...]) -> list[sqlite3.Row]:
    ids = list(ids)
    return connection.execute(
        f"SELECT admission_id, principal_id, request_id, payload_json, status, generation FROM session_admissions "
        f"WHERE target_session_id IN ({','.join('?' * len(ids))}) AND status IN ({','.join('?' * len(states))})",
        (*ids, *states)).fetchall()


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


def lost_runs(home: Any, session_id: str, guest_ids: Iterable[str]) -> dict[str, int]:
    """The guests' own messages in the chat a gateway restart cut off:
    ``{admission id: generation}``. Never the owner's. {} when there are none
    or they can't be read."""
    guests = frozenset(guest_ids)
    try:
        connection = _open(home)
        if connection is None:
            return {}
        try:
            found: dict[str, int] = {}
            for row in _rows(connection, _chain(connection, session_id), ("unknown",)):
                turn = json.loads(row["payload_json"]).get("api_turn_v1") if row["principal_id"] == "api" else None
                author = turn.get("turn_author") if isinstance(turn, dict) else None
                if isinstance(author, dict) and author.get("id") in guests and type(row["generation"]) is int:
                    found[str(row["admission_id"])] = row["generation"]
            return found
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
        return {}
