"""The guest turn ledger: every guest turn, written to disk before it starts.

``conduit-guests/turns.db`` (SQLite, owner only) holds the turns, the chats
guests started, the batches a running turn keeps for Reconnect (its
``guest.prompt`` ones included), the tool calls of each turn, the request
replies, every Hermes session a turn ran under (a compression can move a turn
to a new session mid-turn), each turn's approval prompts, and each guest's
Always allow per bot. Always allow lives only here, never in Hermes'
allowlist, so it never widens the owner's turns or another guest's. Recover, Reconnect, Retry, duplicate
protection and the hooks' "is this a guest turn" check all read it.

The dashboard process writes. The gateway's tool hooks only read, through
``guest_turn_for_session``: a read-only connection that never creates the file,
read fresh every call.

The journal mode goes through ``sqlite_journal`` like Conduit's other stores
(WAL crashes the gateway with SIGBUS across VM file systems). ``user_version``
is the schema version; later tasks add tables in ``_migrate``.

Only ids, states, sizes and codes are logged, never message text.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import guest_lane, sqlite_journal

logger = logging.getLogger(__name__)


class LedgerReadError(Exception):
    """The ledger exists but can't be read (corrupt, locked, unreadable). It is
    not "no turns": a caller that guards on it treats it as unknown."""

class AlreadyRetried(Exception):
    """``begin`` of a retry whose earlier turn already has a retry (another
    turn id): nothing is written, and the guest is refused ``already_retried``."""


STATES = ("running", "waiting", "done", "failed", "lost")
TOOL_STATES = ("started", "done", "failed")
KEEP_DAYS = 30
REPLY_KEEP_DAYS = 7
HOOK_BUSY_MS = 1000
FILE_NAME = "turns.db"
SCHEMA_VERSION = 8
_DAY = 86400


@dataclass(frozen=True)
class Turn:
    id: str
    guest_id: str
    chat_id: str
    profile: str
    run_id: Optional[str]
    state: str
    last_n: int
    text: Optional[str]
    failure: Optional[str]
    tools: tuple[tuple[str, str, str], ...]
    retry_of: Optional[str]
    started_at: int
    ended_at: Optional[int]
    usage: dict
    # sha-256 of the message the turn sent (its framing line and text), so a
    # restart can find the turn's own user row in the transcript. Never the text.
    prompt_sha: Optional[str] = None
    # A done turn's close extras: ``{files?, cards?}`` (stage 3), {} without any.
    extras: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Chat:
    id: str
    profile: str
    started_by: str  # a guest id, or "owner"
    mode: str  # "shared" / "private", fixed at start
    created_at: int
    profile_identity: Optional[str] = None  # the bot that created it, not a later namesake


def _chat_columns(connection: sqlite3.Connection) -> str:
    base = "id, profile, started_by, mode, created_at"
    return base + ", profile_identity" if getattr(connection, "schema_version", 0) >= 7 else base


_SCHEMA_V1 = """
CREATE TABLE turns (
    id TEXT PRIMARY KEY, guest_id TEXT NOT NULL, chat_id TEXT NOT NULL, profile TEXT NOT NULL,
    run_id TEXT, state TEXT NOT NULL, last_n INTEGER NOT NULL DEFAULT 0, text TEXT, failure TEXT,
    retry_of TEXT, started_at INTEGER NOT NULL, ended_at INTEGER, usage TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX turns_chat ON turns (chat_id, state);
CREATE INDEX turns_guest ON turns (guest_id, started_at);
CREATE TABLE tools (
    turn_id TEXT NOT NULL, seq INTEGER NOT NULL, call_id TEXT NOT NULL, name TEXT NOT NULL,
    state TEXT NOT NULL, PRIMARY KEY (turn_id, seq)
);
CREATE TABLE batches (
    turn_id TEXT NOT NULL, n INTEGER NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (turn_id, n)
);
CREATE TABLE chats (
    id TEXT PRIMARY KEY, profile TEXT NOT NULL, started_by TEXT NOT NULL, mode TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX chats_by ON chats (started_by);
CREATE TABLE replies (
    guest_id TEXT NOT NULL, req TEXT NOT NULL, body TEXT NOT NULL, at INTEGER NOT NULL,
    PRIMARY KEY (guest_id, req)
);
"""

# v3: the sessions a turn ran under, its approval prompts, and each guest's Always allow per bot.
_SCHEMA_V3 = """
CREATE TABLE turn_sessions (
    turn_id TEXT NOT NULL, session_id TEXT NOT NULL, PRIMARY KEY (turn_id, session_id)
);
CREATE INDEX turn_sessions_by ON turn_sessions (session_id);
CREATE TABLE prompts (
    turn_id TEXT NOT NULL, prompt TEXT NOT NULL, kind TEXT NOT NULL, patterns TEXT NOT NULL,
    choices TEXT NOT NULL, open INTEGER NOT NULL, PRIMARY KEY (turn_id, prompt)
);
CREATE TABLE allows (
    guest_id TEXT NOT NULL, profile TEXT NOT NULL, pattern TEXT NOT NULL, at INTEGER NOT NULL,
    PRIMARY KEY (guest_id, profile, pattern)
);
"""

# v5: the files guests uploaded (guest_files), each by its folder under guest-files; ``chat`` is the chat
# a send first named it in.
_SCHEMA_V5 = """
CREATE TABLE IF NOT EXISTS uploads (
    folder TEXT PRIMARY KEY, guest TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL,
    sha256 TEXT NOT NULL, at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS uploads_by ON uploads (guest, at);
CREATE TABLE IF NOT EXISTS upload_chats (
    folder TEXT NOT NULL, chat TEXT NOT NULL, PRIMARY KEY (folder, chat)
);
CREATE INDEX IF NOT EXISTS upload_chats_chat ON upload_chats (chat);
CREATE TABLE IF NOT EXISTS offers (
    id TEXT PRIMARY KEY, guest TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL, at INTEGER NOT NULL, sha256 TEXT,
    bot TEXT, chat TEXT
);
CREATE INDEX IF NOT EXISTS offers_path ON offers (guest, path, size, mtime_ns);
"""

# v8: guests' Live calls (guest_live): when, how long OpenAI counted, and how each ended. Nothing said.
_SCHEMA_V8 = """
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY, guest_id TEXT NOT NULL, device_id TEXT NOT NULL, profile TEXT NOT NULL,
    session TEXT, started_at INTEGER NOT NULL, ended_at INTEGER, seconds INTEGER NOT NULL DEFAULT 0, reason TEXT
);
CREATE INDEX IF NOT EXISTS calls_guest ON calls (guest_id, started_at);
"""
# OpenAI's price for a GPT-Live audio minute, in dollars (2026-12-25). Time on standby costs less, so what this makes
# is the most a call's voice cost; the bot's own model is counted with its turns.
CALL_MINUTE_USD = 0.05

_TURN_COLUMNS_BASE = ("id, guest_id, chat_id, profile, run_id, state, last_n, text, failure, "
                      "retry_of, started_at, ended_at, usage, prompt_sha")
_TURN_COLUMNS = _TURN_COLUMNS_BASE + ", extras"


class _LedgerConnection(sqlite3.Connection):
    """A connection that remembers the schema version this module opened it at
    (``_open_readonly`` reads it, ``_write`` migrates to ``SCHEMA_VERSION``)."""

    __slots__ = ("schema_version",)


def _turn_columns(connection: sqlite3.Connection) -> str:
    """The turns columns to select: a v4 ledger has no ``extras`` column yet,
    and the gateway's read-only hooks still read it (as no extras). Connections
    made here carry their schema version, so steady-state v5/v6 reads skip the
    schema pragma; a raw connection falls back to ``PRAGMA table_info``."""
    version = getattr(connection, "schema_version", None)
    if isinstance(version, int):
        return _TURN_COLUMNS if version >= 5 else _TURN_COLUMNS_BASE
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(turns)")}
    except sqlite3.Error:
        return _TURN_COLUMNS
    return _TURN_COLUMNS if "extras" in columns else _TURN_COLUMNS_BASE


# The rows that belong to one turn, dropped with it.
_TURN_TABLES = ("tools", "batches", "turn_sessions", "prompts")


def _has_calls(connection: sqlite3.Connection) -> bool:
    return getattr(connection, "schema_version", 0) >= 8


def _migrate(connection: sqlite3.Connection) -> None:
    """Brings the schema to SCHEMA_VERSION. A later version adds its tables
    here under ``if version < N``, then raises ``user_version``."""
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version < 1:
        for statement in _SCHEMA_V1.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("PRAGMA user_version=1")
    if version < 2:
        connection.execute("ALTER TABLE turns ADD COLUMN prompt_sha TEXT")
        connection.execute("PRAGMA user_version=2")
    if version < 3:
        for statement in _SCHEMA_V3.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("PRAGMA user_version=3")
    if version < 4:
        # v4: a Retry's "already retried" check finds the earlier turn's retry by index.
        connection.execute("CREATE INDEX IF NOT EXISTS turns_retry ON turns (retry_of)")
        connection.execute("PRAGMA user_version=4")
    if version < 5:
        for statement in _SCHEMA_V5.split(";"):
            if statement.strip():
                connection.execute(statement)
        # A done turn's files and cards, for its close sent again (Recover, a repeated send).
        if "extras" not in {row[1] for row in connection.execute("PRAGMA table_info(turns)")}:
            connection.execute("ALTER TABLE turns ADD COLUMN extras TEXT")
        connection.execute("PRAGMA user_version=5")
    if version < 6:
        # v6: an offer names the file's inode and device, so a swap with the same size and mtime is
        # caught; a refused upload (a digest mismatch) is remembered for guest.attach.
        columns = {row[1] for row in connection.execute("PRAGMA table_info(offers)")}
        if "ino" not in columns:
            connection.execute("ALTER TABLE offers ADD COLUMN ino INTEGER")
        if "dev" not in columns:
            connection.execute("ALTER TABLE offers ADD COLUMN dev INTEGER")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS upload_failures ("
            "folder TEXT PRIMARY KEY, guest TEXT NOT NULL, code TEXT NOT NULL, at INTEGER NOT NULL)")
        connection.execute("CREATE INDEX IF NOT EXISTS upload_failures_guest ON upload_failures (guest, at)")
        connection.execute("PRAGMA user_version=6")
    if version < 7:
        if "profile_identity" not in {row[1] for row in connection.execute("PRAGMA table_info(chats)")}:
            connection.execute("ALTER TABLE chats ADD COLUMN profile_identity TEXT")
        connection.execute("PRAGMA user_version=7")
    if version < 8:
        for statement in _SCHEMA_V8.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("PRAGMA user_version=8")


def _turn(connection: sqlite3.Connection, row: tuple) -> Turn:
    tools = connection.execute(
        "SELECT call_id, name, state FROM tools WHERE turn_id=? ORDER BY seq", (row[0],)
    ).fetchall()
    try:
        usage = json.loads(row[12] or "{}")
    except ValueError:
        usage = {}
    return Turn(
        id=row[0], guest_id=row[1], chat_id=row[2], profile=row[3], run_id=row[4], state=row[5],
        last_n=row[6], text=row[7], failure=row[8], tools=tuple((t[0], t[1], t[2]) for t in tools),
        retry_of=row[9], started_at=row[10], ended_at=row[11],
        usage=usage if isinstance(usage, dict) else {}, prompt_sha=row[13],
        extras=_extras(row[14] if len(row) > 14 else None),
    )


def _extras(raw: Any) -> dict:
    try:
        extras = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return extras if isinstance(extras, dict) else {}


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _tokens(usage: dict, *keys: str) -> int:
    for key in keys:
        if key in usage:
            return _int(usage[key])
    return 0


class Ledger:
    def __init__(self, root: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.clock = clock
        self.path = self.root / guest_lane.DIRECTORY / FILE_NAME
        self._lock = threading.RLock()
        self._prune()

    def _now(self) -> int:
        return int(self.clock())

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self.path.exists():
                os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None,
                                         factory=_LedgerConnection)
            try:
                connection.execute("PRAGMA busy_timeout=5000")
                sqlite_journal.apply(connection, self.path)
                connection.execute("BEGIN IMMEDIATE")
                try:
                    _migrate(connection)
                    connection.schema_version = SCHEMA_VERSION
                    yield connection
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
            finally:
                connection.close()

    @contextlib.contextmanager
    def _read(self) -> Iterator[Optional[sqlite3.Connection]]:
        if not self.path.exists():
            yield None
            return
        connection = _open_readonly(self.path)
        try:
            yield connection
        except sqlite3.Error as exc:
            raise LedgerReadError(type(exc).__name__) from exc
        finally:
            if connection is not None:
                connection.close()

    def _prune(self) -> None:
        if not self.path.exists():
            return  # no guest has had a turn: nothing to prune, and nothing to create
        now = self._now()
        try:
            with self._write() as connection:
                old = [r[0] for r in connection.execute(
                    "SELECT id FROM turns WHERE ended_at IS NOT NULL AND ended_at<?",
                    (now - KEEP_DAYS * _DAY,))]
                for turn_id in old:
                    for table in _TURN_TABLES:
                        connection.execute(f"DELETE FROM {table} WHERE turn_id=?", (turn_id,))
                    connection.execute("DELETE FROM turns WHERE id=?", (turn_id,))
                connection.execute("DELETE FROM calls WHERE started_at<?", (now - KEEP_DAYS * _DAY,))
                connection.execute("DELETE FROM replies WHERE at<?", (now - REPLY_KEEP_DAYS * _DAY,))
                connection.execute("DELETE FROM offers WHERE at<?", (now - KEEP_DAYS * _DAY,))
                connection.execute("DELETE FROM upload_failures WHERE at<?", (now - KEEP_DAYS * _DAY,))
        except sqlite3.Error as exc:
            logger.warning("conduit_push: guest ledger prune failed (%s)", type(exc).__name__)

    # Turns ------------------------------------------------------------------------

    def begin(self, turn_id: str, guest_id: str, chat_id: str, profile: str, *,
              retry_of: Optional[str] = None, prompt_sha: Optional[str] = None) -> tuple[Turn, bool]:
        with self._write() as connection:
            row = connection.execute(f"SELECT {_turn_columns(connection)} FROM turns WHERE id=?", (turn_id,)).fetchone()
            if row is not None:
                return _turn(connection, row), False
            # One retry per turn, checked in the same write as the insert, so two retries of one attempt
            # can't both start. A retry's own redelivery found its row above and is the same turn.
            if retry_of is not None and connection.execute(
                    "SELECT 1 FROM turns WHERE retry_of=? LIMIT 1", (retry_of,)).fetchone() is not None:
                raise AlreadyRetried()
            connection.execute(
                "INSERT INTO turns (id, guest_id, chat_id, profile, state, retry_of, started_at, prompt_sha) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (turn_id, guest_id, chat_id, profile, "running", retry_of, self._now(), prompt_sha))
            row = connection.execute(f"SELECT {_turn_columns(connection)} FROM turns WHERE id=?", (turn_id,)).fetchone()
            return _turn(connection, row), True

    def get(self, turn_id: str) -> Optional[Turn]:
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute(f"SELECT {_turn_columns(connection)} FROM turns WHERE id=?", (turn_id,)).fetchone()
            return _turn(connection, row) if row else None

    def set_run(self, turn_id: str, run_id: str) -> None:
        with self._write() as connection:
            connection.execute("UPDATE turns SET run_id=? WHERE id=?", (run_id, turn_id))

    def waiting(self, turn_id: str) -> None:
        with self._write() as connection:
            connection.execute("UPDATE turns SET state='waiting' WHERE id=? AND state='running'", (turn_id,))

    def resumed(self, turn_id: str) -> None:
        with self._write() as connection:
            connection.execute("UPDATE turns SET state='running' WHERE id=? AND state='waiting'", (turn_id,))

    def set_prompt_sha(self, turn_id: str, prompt_sha: str) -> None:
        """The digest of a turn's message once it's known (a voice message transcribed after the begin)."""
        with self._write() as connection:
            connection.execute("UPDATE turns SET prompt_sha=? WHERE id=? AND prompt_sha IS NULL", (prompt_sha, turn_id))

    def end(self, turn_id: str, state: str, *, text: Optional[str] = None, failure: Optional[str] = None,
            usage: Optional[dict] = None, last_n: int, extras: Optional[dict] = None) -> bool:
        """Ends a running or waiting turn. False when the turn had already
        ended (another lease holder ended it lost, say) or isn't here: then
        nothing changes, and its first end stands."""
        if state not in ("done", "failed", "lost"):
            raise ValueError("an ended turn is done, failed or lost")
        with self._write() as connection:
            changed = connection.execute(
                "UPDATE turns SET state=?, text=?, failure=?, usage=?, last_n=?, ended_at=?, extras=? "
                "WHERE id=? AND state IN ('running','waiting')",
                (state, text, failure, json.dumps(usage or {}), int(last_n), self._now(),
                 json.dumps(extras) if extras else None, turn_id)).rowcount
            connection.execute("DELETE FROM batches WHERE turn_id=?", (turn_id,))
            connection.execute("UPDATE prompts SET open=0 WHERE turn_id=?", (turn_id,))
            return changed > 0

    def end_lost(self, turn_id: str) -> bool:
        """Ends a running or waiting turn ``lost``. Its ``last_n``, the n its
        ``guest.failed`` takes, is read in the same write as the end: one
        after the last batch kept, or the turn's own when none was. So a batch
        is either kept before the end (and the close comes after it) or refused.
        False when the turn had already ended or isn't here."""
        with self._write() as connection:
            row = connection.execute("SELECT last_n FROM turns WHERE id=? AND state IN ('running','waiting')",
                                     (turn_id,)).fetchone()
            if row is None:
                return False
            top = connection.execute("SELECT MAX(n) FROM batches WHERE turn_id=?", (turn_id,)).fetchone()[0]
            connection.execute(
                "UPDATE turns SET state='lost', text=NULL, failure=NULL, usage='{}', last_n=?, ended_at=? WHERE id=?",
                (top + 1 if top is not None else row[0], self._now(), turn_id))
            connection.execute("DELETE FROM batches WHERE turn_id=?", (turn_id,))
            connection.execute("UPDATE prompts SET open=0 WHERE turn_id=?", (turn_id,))
            return True

    def tool(self, turn_id: str, call_id: Optional[str], name: str, state: str) -> None:
        """One record per call. A call with no id is keyed by its index in the
        turn, and its ended event matches the oldest started call of that name.
        Nothing changes once the turn has ended (a stopped run's late events)."""
        if state not in TOOL_STATES:
            raise ValueError("a tool is started, done or failed")
        with self._write() as connection:
            if connection.execute("SELECT 1 FROM turns WHERE id=? AND state IN ('running','waiting')",
                                  (turn_id,)).fetchone() is None:
                return  # ended: its tools are what its close named, and Recover names the same
            if call_id is not None:
                row = connection.execute(
                    "SELECT seq FROM tools WHERE turn_id=? AND call_id=?", (turn_id, call_id)).fetchone()
                if row is not None:
                    connection.execute("UPDATE tools SET state=? WHERE turn_id=? AND seq=?",
                                       (state, turn_id, row[0]))
                    return
            if state != "started":
                row = connection.execute(
                    "SELECT seq FROM tools WHERE turn_id=? AND name=? AND state='started' "
                    "ORDER BY seq LIMIT 1", (turn_id, name)).fetchone()
                if row is not None:
                    connection.execute("UPDATE tools SET state=? WHERE turn_id=? AND seq=?",
                                       (state, turn_id, row[0]))
                    return
            seq = connection.execute(
                "SELECT COALESCE(MAX(seq)+1, 0) FROM tools WHERE turn_id=?", (turn_id,)).fetchone()[0]
            connection.execute("INSERT INTO tools (turn_id, seq, call_id, name, state) VALUES (?,?,?,?,?)",
                               (turn_id, seq, call_id if call_id is not None else str(seq), name, state))

    def add_session(self, turn_id: str, session_id: str) -> None:
        """Notes a Hermes session the turn runs under besides its chat (a
        compression's new session, which the stream reports), so the hooks
        find the turn by it too."""
        with self._write() as connection:
            connection.execute("INSERT OR IGNORE INTO turn_sessions (turn_id, session_id) VALUES (?,?)",
                               (turn_id, session_id))

    def active_guest_turn(self, session_id: str) -> Optional[Turn]:
        """The running or waiting turn in a Hermes session: its chat, any
        session it was noted under (``add_session``), or its run id (which
        Hermes passes the approval hooks as their session key)."""
        with self._read() as connection:
            return _active(connection, session_id)

    def retry_prompts(self, chat_id: str) -> set[str]:
        """Digests of complete prompts sent as retries, not ordinary guest turns."""
        with self._read() as connection:
            if connection is None:
                return set()
            return {row[0] for row in connection.execute(
                "SELECT prompt_sha FROM turns WHERE chat_id=? AND retry_of IS NOT NULL AND prompt_sha IS NOT NULL",
                (chat_id,))}

    def sent_prompts(self, chat_id: str) -> set[str]:
        """Digests of the complete prompts guests' turns sent in the chat."""
        with self._read() as connection:
            return set() if connection is None else {row[0] for row in connection.execute(
                "SELECT prompt_sha FROM turns WHERE chat_id=? AND prompt_sha IS NOT NULL", (chat_id,))}

    def live_turns_of(self, guest_id: str) -> list[Turn]:
        """The guest's running or waiting turns, oldest first."""
        with self._read() as connection:
            if connection is None:
                return []
            rows = connection.execute(
                f"SELECT {_turn_columns(connection)} FROM turns WHERE guest_id=? AND state IN ('running','waiting') "
                "ORDER BY started_at, id", (guest_id,)).fetchall()
            return [_turn(connection, r) for r in rows]

    def orphaned(self, alive: set[str]) -> list[Turn]:
        with self._read() as connection:
            if connection is None:
                return []
            rows = connection.execute(
                f"SELECT {_turn_columns(connection)} FROM turns WHERE state IN ('running','waiting') "
                "ORDER BY started_at, id").fetchall()
            return [t for t in (_turn(connection, r) for r in rows) if t.id not in alive]

    def has_live_turns(self) -> bool:
        """Whether any turn is running or waiting (the loop's work check, so an
        orphaned turn is recovered even after its guest and invite are gone)."""
        with self._read() as connection:
            if connection is None:
                return False
            return connection.execute(
                "SELECT EXISTS (SELECT 1 FROM turns WHERE state IN ('running','waiting'))").fetchone()[0] != 0

    # Batches ----------------------------------------------------------------------

    def batch(self, turn_id: str, n: int, kind: str, body: dict) -> bool:
        """Keeps a batch of a running or waiting turn, for Reconnect. False,
        keeping nothing, once the turn has ended (or isn't here): a worker that
        hears False must not send it, since a lost turn's close may take its n."""
        with self._write() as connection:
            if connection.execute("SELECT 1 FROM turns WHERE id=? AND state IN ('running','waiting')",
                                  (turn_id,)).fetchone() is None:
                return False
            connection.execute("INSERT OR REPLACE INTO batches (turn_id, n, kind, body) VALUES (?,?,?,?)",
                               (turn_id, int(n), kind, json.dumps(body)))
            return True

    def batches_after(self, turn_id: str, n: int) -> list[tuple[int, str, dict]]:
        with self._read() as connection:
            if connection is None:
                return []
            rows = connection.execute(
                "SELECT n, kind, body FROM batches WHERE turn_id=? AND n>? ORDER BY n", (turn_id, int(n))
            ).fetchall()
            return [(r[0], r[1], json.loads(r[2])) for r in rows]

    # Chats ------------------------------------------------------------------------

    def add_chat(self, chat: Chat) -> None:
        with self._write() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO chats (id, profile, started_by, mode, created_at, profile_identity) VALUES (?,?,?,?,?,?)",
                (chat.id, chat.profile, chat.started_by, chat.mode, int(chat.created_at), chat.profile_identity))

    def chat(self, chat_id: str) -> Optional[Chat]:
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute(
                f"SELECT {_chat_columns(connection)} FROM chats WHERE id=?", (chat_id,)).fetchone()
            return Chat(*row) if row else None

    def chats(self, chat_ids: list[str]) -> dict[str, Chat]:
        """The ledger's rows for these chat ids, one read (a chat it doesn't
        know is left out)."""
        ids = list(dict.fromkeys(chat_ids))
        if not ids:
            return {}
        found: dict[str, Chat] = {}
        with self._read() as connection:
            if connection is None:
                return found
            for start in range(0, len(ids), 500):
                part = ids[start:start + 500]
                marks = ",".join("?" for _ in part)
                for row in connection.execute(
                        f"SELECT {_chat_columns(connection)} FROM chats WHERE id IN ({marks})", part):
                    found[row[0]] = Chat(*row)
        return found

    def chats_of(self, guest_id: str) -> list[Chat]:
        with self._read() as connection:
            if connection is None:
                return []
            rows = connection.execute(
                f"SELECT {_chat_columns(connection)} FROM chats WHERE started_by=? "
                "ORDER BY created_at, id", (guest_id,)).fetchall()
            return [Chat(*r) for r in rows]

    def forget_chat(self, chat_id: str) -> None:
        with self._write() as connection:
            connection.execute("DELETE FROM chats WHERE id=?", (chat_id,))

    def shared_chats(self) -> list[Chat]:
        """The Shared chats guests started. Private ones are never in it."""
        with self._read() as connection:
            if connection is None:
                return []
            return [Chat(*row) for row in connection.execute(
                f"SELECT {_chat_columns(connection)} FROM chats WHERE mode='shared' AND started_by<>'owner' ORDER BY id")]

    def private_chat_ids(self) -> frozenset[str]:
        with self._read() as connection:
            if connection is None:
                return frozenset()
            return frozenset(r[0] for r in connection.execute("SELECT id FROM chats WHERE mode='private'"))

    # Approval prompts -----------------------------------------------------------

    def open_prompt(self, turn_id: str, prompt: str, kind: str, patterns: list[str], choices: list[str]) -> None:
        """Notes a prompt the turn put to its guest, open until answered or
        the turn ends. ``patterns`` are what Always allow would keep."""
        with self._write() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO prompts (turn_id, prompt, kind, patterns, choices, open) VALUES (?,?,?,?,?,1)",
                (turn_id, prompt, kind, json.dumps(list(patterns)), json.dumps(list(choices))))

    def prompt(self, turn_id: str, prompt: str) -> Optional[dict]:
        """An open prompt of the turn, or None (never asked, answered, or the turn ended)."""
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute("SELECT prompt, kind, patterns, choices FROM prompts "
                                     "WHERE turn_id=? AND prompt=? AND open=1", (turn_id, prompt)).fetchone()
            if row is None:
                return None
            return {"prompt": row[0], "kind": row[1], "patterns": json.loads(row[2]), "choices": json.loads(row[3])}

    def open_prompts(self, turn_id: str) -> list[str]:
        with self._read() as connection:
            if connection is None:
                return []
            return [r[0] for r in connection.execute(
                "SELECT prompt FROM prompts WHERE turn_id=? AND open=1 ORDER BY rowid", (turn_id,))]

    def close_prompt(self, turn_id: str, prompt: str, *, run_id: Optional[str] = None) -> bool:
        """Claim the answer once, in the same transaction as the live-run check."""
        with self._write() as connection:
            if run_id is not None and not connection.execute(
                    "SELECT 1 FROM turns WHERE id=? AND run_id=? AND state IN ('running','waiting')",
                    (turn_id, run_id)).fetchone():
                return False
            return connection.execute("UPDATE prompts SET open=0 WHERE turn_id=? AND prompt=? AND open=1",
                                      (turn_id, prompt)).rowcount > 0

    def reopen_prompt(self, turn_id: str, prompt: str) -> None:
        """Opens a prompt an answer closed and Hermes never heard (its POST
        failed in a way that may pass), while the turn still runs."""
        with self._write() as connection:
            if connection.execute("SELECT 1 FROM turns WHERE id=? AND state IN ('running','waiting')",
                                  (turn_id,)).fetchone() is not None:
                connection.execute("UPDATE prompts SET open=1 WHERE turn_id=? AND prompt=?", (turn_id, prompt))

    # Always allow ---------------------------------------------------------------

    def allow(self, guest_id: str, profile: str, pattern: str) -> None:
        """Keeps a guest's Always allow of one approval pattern on one bot.
        Only the guest lane reads it: Hermes' own allowlist never changes."""
        with self._write() as connection:
            connection.execute("INSERT OR IGNORE INTO allows (guest_id, profile, pattern, at) VALUES (?,?,?,?)",
                               (guest_id, profile, pattern, self._now()))

    def allowed(self, guest_id: str, profile: str) -> list[dict]:
        """A guest's Always allows on a bot, oldest first: ``{pattern, at}``."""
        with self._read() as connection:
            if connection is None:
                return []
            return [{"pattern": r[0], "at": r[1]} for r in connection.execute(
                "SELECT pattern, at FROM allows WHERE guest_id=? AND profile=? ORDER BY at, pattern",
                (guest_id, profile))]

    def is_allowed(self, guest_id: str, profile: str, patterns: list[str]) -> bool:
        """True when the guest always allows every one of ``patterns`` on the
        bot (an approval Hermes flagged for two patterns needs both)."""
        if not patterns:
            return False
        kept = {row["pattern"] for row in self.allowed(guest_id, profile)}
        return all(pattern in kept for pattern in patterns)

    def disallow(self, guest_id: str, profile: str, pattern: str) -> None:
        with self._write() as connection:
            connection.execute("DELETE FROM allows WHERE guest_id=? AND profile=? AND pattern=?",
                               (guest_id, profile, pattern))

    # Request replies --------------------------------------------------------------

    def reply(self, guest_id: str, req: str) -> Optional[dict]:
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute(
                "SELECT body FROM replies WHERE guest_id=? AND req=? AND at>=?",
                (guest_id, req, self._now() - REPLY_KEEP_DAYS * _DAY)).fetchone()
            return json.loads(row[0]) if row else None

    def remember_reply(self, guest_id: str, req: str, body: dict) -> None:
        with self._write() as connection:
            connection.execute("INSERT OR REPLACE INTO replies (guest_id, req, body, at) VALUES (?,?,?,?)",
                               (guest_id, req, json.dumps(body), self._now()))

    # Usage ------------------------------------------------------------------------

    def usage_today(self, guest_id: str) -> dict:
        now = datetime.fromtimestamp(self.clock())
        return self._usage(guest_id, now.replace(hour=0, minute=0, second=0, microsecond=0))

    def usage_month(self, guest_id: str) -> dict:
        now = datetime.fromtimestamp(self.clock())
        return self._usage(guest_id, now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))

    def _usage(self, guest_id: str, since: datetime) -> dict:
        total = {"turns": 0, "input_tokens": 0, "output_tokens": 0}
        with self._read() as connection:
            if connection is None:
                return total
            rows = connection.execute("SELECT usage FROM turns WHERE guest_id=? AND started_at>=?",
                                      (guest_id, int(since.timestamp()))).fetchall()
            if _has_calls(connection):
                seconds = connection.execute(
                    "SELECT COALESCE(SUM(seconds), 0) FROM calls WHERE guest_id=? AND started_at>=?",
                    (guest_id, int(since.timestamp()))).fetchone()[0]
                if seconds:
                    total.update(call_seconds=seconds, call_cost_usd=math.ceil(seconds / 60 * CALL_MINUTE_USD * 100 - 1e-6) / 100)
        for (raw,) in rows:
            try:
                usage = json.loads(raw or "{}")
            except ValueError:
                usage = {}
            if not isinstance(usage, dict):
                usage = {}
            total["turns"] += 1
            total["input_tokens"] += _tokens(usage, "input_tokens", "prompt_tokens")
            total["output_tokens"] += _tokens(usage, "output_tokens", "completion_tokens")
        return total

    # Live calls -----------------------------------------------------------------------

    def begin_call(self, call_id: str, guest_id: str, device_id: str, profile: str) -> bool:
        """Notes a call before OpenAI is asked for it; False when there was one by this id."""
        with self._write() as connection:
            return connection.execute(
                "INSERT OR IGNORE INTO calls (id, guest_id, device_id, profile, started_at) VALUES (?,?,?,?,?)",
                (call_id, guest_id, device_id, profile, self._now())).rowcount == 1

    def set_call_session(self, call_id: str, session: str) -> None:
        with self._write() as connection:
            connection.execute("UPDATE calls SET session=? WHERE id=?", (session, call_id))

    def note_call(self, call_id: str, seconds: int) -> None:
        with self._write() as connection:
            connection.execute("UPDATE calls SET seconds=? WHERE id=? AND ended_at IS NULL", (seconds, call_id))

    def end_call(self, call_id: str, reason: str, seconds: Optional[int] = None) -> None:
        """Ends a call once; without ``seconds``, the last noted count stands."""
        with self._write() as connection:
            connection.execute("UPDATE calls SET ended_at=?, reason=?, seconds=COALESCE(?, seconds) "
                               "WHERE id=? AND ended_at IS NULL", (self._now(), reason, seconds, call_id))

    def leave_call(self, call_id: str, reason: str, seconds: Optional[int] = None) -> None:
        """A call that's over here but OpenAI didn't confirm closed: it stays among ``open_calls``."""
        with self._write() as connection:
            connection.execute("UPDATE calls SET reason=?, seconds=COALESCE(?, seconds) WHERE id=? AND ended_at IS NULL",
                               (reason, seconds, call_id))

    def call(self, call_id: str) -> Optional[dict]:
        rows = self._call_rows("id=?", (call_id,))
        return rows[0] if rows else None

    def open_calls(self) -> list[dict]:
        return self._call_rows("ended_at IS NULL", ())

    def _call_rows(self, where: str, values: tuple) -> list[dict]:
        with self._read() as connection:
            if connection is None or not _has_calls(connection):
                return []
            rows = connection.execute("SELECT id, guest_id, device_id, profile, session, seconds, reason, ended_at, "
                                      "started_at "
                                      f"FROM calls WHERE {where} ORDER BY started_at", values).fetchall()
        return [{"id": r[0], "guest": r[1], "device": r[2], "bot": r[3], "session": r[4], "seconds": r[5],
                 "reason": r[6], "ended_at": r[7], "started_at": r[8]} for r in rows]

    # Uploads ------------------------------------------------------------------------

    def add_upload(self, folder: str, guest_id: str, name: str, size: int, sha256: str) -> None:
        with self._write() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO uploads (folder, guest, name, size, sha256, at) VALUES (?,?,?,?,?,?)",
                (folder, guest_id, name, int(size), sha256, self._now()))

    def upload(self, folder: str) -> Optional[dict]:
        """The upload kept in ``folder``, with ``chats``: every chat a send named it in."""
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute(
                "SELECT folder, guest, name, size, sha256, at FROM uploads WHERE folder=?", (folder,)).fetchone()
            chats = [r[0] for r in connection.execute(
                "SELECT chat FROM upload_chats WHERE folder=?", (folder,)).fetchall()] if row else []
        if row is None:
            return None
        return {**dict(zip(("folder", "guest", "name", "size", "sha256", "at"), row)), "chats": chats}

    def upload_in_chat(self, chat_id: str, sha256: str) -> Optional[dict]:
        """The upload a message in ``chat_id`` sent as a picture, found by its digest (the newest such)."""
        with self._read() as connection:
            row = connection.execute(
                "SELECT u.folder, u.guest, u.name, u.size, u.sha256, u.at FROM uploads u "
                "JOIN upload_chats c ON c.folder = u.folder WHERE c.chat=? AND u.sha256=? "
                "ORDER BY u.at DESC LIMIT 1", (chat_id, sha256)).fetchone() if connection is not None else None
        if row is None:
            return None
        return dict(zip(("folder", "guest", "name", "size", "sha256", "at"), row))

    def uploads_of(self, guest_id: str) -> list[dict]:
        with self._read() as connection:
            if connection is None:
                return []
            folders = [r[0] for r in connection.execute("SELECT folder FROM uploads WHERE guest=?",
                                                        (guest_id,)).fetchall()]
            chats: dict[str, list[str]] = {folder: [] for folder in folders}
            for folder, chat in connection.execute(
                    "SELECT c.folder, c.chat FROM upload_chats c JOIN uploads u ON u.folder = c.folder "
                    "WHERE u.guest=?", (guest_id,)).fetchall():
                chats[folder].append(chat)
        return [{"folder": folder, "chats": chats[folder]} for folder in folders]

    def forget_upload(self, folder: str) -> None:
        with self._write() as connection:
            connection.execute("DELETE FROM uploads WHERE folder=?", (folder,))
            connection.execute("DELETE FROM upload_chats WHERE folder=?", (folder,))
            connection.execute("DELETE FROM upload_failures WHERE folder=?", (folder,))
            connection.execute("DELETE FROM offers WHERE path LIKE ?", (f"%{os.sep}{folder}{os.sep}%",))

    def fail_upload(self, folder: str, guest_id: str, code: str) -> None:
        """Remembers that an upload of ``guest_id``'s was refused (a digest
        mismatch), so a later guest.attach answers its code instead of no_upload."""
        with self._write() as connection:
            connection.execute("INSERT OR REPLACE INTO upload_failures (folder, guest, code, at) VALUES (?,?,?,?)",
                               (folder, guest_id, code, self._now()))

    def upload_failure(self, folder: str) -> Optional[dict]:
        """The refusal remembered for ``folder``: ``{folder, guest, code, at}``, or None."""
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute(
                "SELECT folder, guest, code, at FROM upload_failures WHERE folder=?", (folder,)).fetchone()
        return dict(zip(("folder", "guest", "code", "at"), row)) if row else None

    def clear_upload_failure(self, folder: str, guest_id: str) -> None:
        with self._write() as connection:
            connection.execute("DELETE FROM upload_failures WHERE folder=? AND guest=?", (folder, guest_id))

    def set_upload_chat(self, folder: str, chat_id: str) -> None:
        """A chat a send named the upload in (each one is kept: one upload can be sent in several chats)."""
        with self._write() as connection:
            connection.execute("INSERT OR IGNORE INTO upload_chats (folder, chat) VALUES (?,?)", (folder, chat_id))

    def uploaded_since(self, guest_id: str, since: int) -> int:
        """The bytes ``guest_id`` uploaded at or after ``since``."""
        with self._read() as connection:
            if connection is None:
                return 0
            row = connection.execute("SELECT COALESCE(SUM(size), 0) FROM uploads WHERE guest=? AND at>=?",
                                     (guest_id, int(since))).fetchone()
        return int(row[0] or 0)

    # Offers ---------------------------------------------------------------------------

    def put_offer(self, guest_id: str, path: str, size: int, mtime_ns: int, name: str, mime: str, *,
                  bot: Optional[str] = None, chat: Optional[str] = None, ino: Optional[int] = None,
                  dev: Optional[int] = None) -> str:
        """The offer id ``guest_id`` fetches ``path`` by, shown by ``bot`` in
        ``chat`` (None for a bot's picture): the one it was given while the
        file's size, mtime, inode and device hold, a new one once they change."""
        with self._write() as connection:
            # An earlier offer of the file as it was stays, so fetching it answers "gone".
            row = connection.execute(
                "SELECT id FROM offers WHERE guest=? AND path=? AND size=? AND mtime_ns=? AND ino IS ? "
                "AND dev IS ? AND bot IS ? AND chat IS ?",
                (guest_id, path, int(size), int(mtime_ns), ino, dev, bot, chat)).fetchone()
            if row is not None:
                return row[0]
            offer = "f." + secrets.token_hex(16)
            connection.execute(
                "INSERT INTO offers (id, guest, path, size, mtime_ns, name, mime, at, bot, chat, ino, dev) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (offer, guest_id, path, int(size), int(mtime_ns), name, mime, self._now(), bot, chat, ino, dev))
            return offer

    def offer(self, guest_id: str, offer_id: str) -> Optional[dict]:
        """``guest_id``'s offer ``offer_id``; None for one that isn't theirs."""
        with self._read() as connection:
            row = connection.execute(
                "SELECT id, path, size, mtime_ns, name, mime, sha256, bot, chat, ino, dev FROM offers "
                "WHERE id=? AND guest=?", (offer_id, guest_id)).fetchone() if connection is not None else None
        if row is None:
            return None
        return dict(zip(("id", "path", "size", "mtime_ns", "name", "mime", "sha256", "bot", "chat",
                         "ino", "dev"), row))

    def set_offer_sha(self, offer_id: str, sha256: str) -> None:
        with self._write() as connection:
            connection.execute("UPDATE offers SET sha256=? WHERE id=?", (sha256, offer_id))

    def forget_guest(self, guest_id: str, *, chats: bool) -> None:
        """Drops a guest's turns, replies and (with ``chats``) the Private chats
        they started. A Shared one stays in Hermes, so who started it does too."""
        with self._write() as connection:
            ids = [r[0] for r in connection.execute("SELECT id FROM turns WHERE guest_id=?", (guest_id,))]
            for turn_id in ids:
                for table in _TURN_TABLES:
                    connection.execute(f"DELETE FROM {table} WHERE turn_id=?", (turn_id,))
            connection.execute("DELETE FROM turns WHERE guest_id=?", (guest_id,))
            connection.execute("DELETE FROM replies WHERE guest_id=?", (guest_id,))
            connection.execute("DELETE FROM allows WHERE guest_id=?", (guest_id,))
            # One still open stays until it's closed at OpenAI (guest_live.Calls.recover).
            connection.execute("DELETE FROM calls WHERE guest_id=? AND ended_at IS NOT NULL", (guest_id,))
            connection.execute("DELETE FROM offers WHERE guest=?", (guest_id,))
            connection.execute("DELETE FROM upload_failures WHERE guest=?", (guest_id,))
            if chats:
                connection.execute("DELETE FROM chats WHERE started_by=? AND mode='private'", (guest_id,))


def _open_readonly(path: Path, busy_ms: int = 5000) -> Optional[sqlite3.Connection]:
    """A read-only connection, or None for a file this version doesn't know (no
    schema yet). Any other failure raises ``LedgerReadError``."""
    connection = None
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=busy_ms / 1000,
                                     factory=_LedgerConnection)
        connection.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
        connection.execute("PRAGMA query_only=ON")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            connection.close()
            return None
        connection.schema_version = version
        return connection
    except (sqlite3.Error, OSError) as exc:
        if connection is not None:
            with contextlib.suppress(sqlite3.Error):
                connection.close()
        raise LedgerReadError(type(exc).__name__) from exc


def _active(connection: Optional[sqlite3.Connection], session_id: str) -> Optional[Turn]:
    """The newest running or waiting turn whose chat, noted session or run id
    is ``session_id``. A file from before v3 has no ``turn_sessions``: the
    read fails (``LedgerReadError`` to the hooks), never "no guest turn"."""
    if connection is None:
        return None
    row = connection.execute(
        f"SELECT {_turn_columns(connection)} FROM turns WHERE state IN ('running','waiting') AND (chat_id=? OR run_id=? "
        "OR id IN (SELECT turn_id FROM turn_sessions WHERE session_id=?)) "
        "ORDER BY started_at DESC LIMIT 1", (session_id, session_id, session_id)).fetchone()
    return _turn(connection, row) if row else None


def _active_run(connection: Optional[sqlite3.Connection], run_id: str) -> Optional[Turn]:
    """The running or waiting turn whose Hermes run is ``run_id``."""
    if connection is None:
        return None
    row = connection.execute(
        f"SELECT {_turn_columns(connection)} FROM turns WHERE state IN ('running','waiting') AND run_id=? "
        "ORDER BY started_at DESC LIMIT 1", (run_id,)).fetchone()
    return _turn(connection, row) if row else None


def ledger_root(home: Path) -> Path:
    """The Hermes root the guest lane lives under: Hermes' own answer where it
    has one, else ``home`` with ``profiles/<name>`` taken off."""
    home = Path(home)
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root(home=home))
    except Exception:  # noqa: BLE001 — an older Hermes, or one that answers oddly: the plain rule
        pass
    return home.parent.parent if home.parent.name == "profiles" else home


def guest_turn_for_session(home: Path, session_id: str, *, by_run: bool = False) -> Optional[Turn]:
    """The running or waiting guest turn in a Hermes session (its chat, a
    session it moved to, or its run id), for the gateway's hooks. Read-only,
    read fresh every call (so the owner's turn right after a guest's in a
    Shared chat is never read as the guest's), and never creates the file.

    None means there is no guest turn: no file yet, or no schema yet. Any other
    failure to read raises ``LedgerReadError``; callers (the owner-tool block)
    treat that as "unknown" and block owner tools, never as "no guest turn".

    ``by_run`` matches ``session_id`` as a run id only (never a chat or a
    noted session): an approval hook's session key in a session-stream run
    names the run, so an owner's run in a guest's Shared chat stays the owner's.
    """
    return _hook_read(home, lambda connection: (_active_run(connection, session_id) if by_run
                                                else _active(connection, session_id)), None)


def approval_route(home: Path, run: str, session: str, held: tuple[str, ...],
                   ancestors: Callable[[], list[str]]) -> tuple[str, tuple[str, ...]]:
    """Route against one snapshot. An SSE run.started may not have reached set_run yet.
    A held candidate must positively bind to a *different* run before owner delivery;
    disappearance (revoke/prune), an unreadable DB or an unbound end is not proof.
    """
    def read(connection: sqlite3.Connection) -> tuple[str, tuple[str, ...]]:
        connection.execute("BEGIN")
        if connection.execute("SELECT 1 FROM turns WHERE run_id=? LIMIT 1", (run,)).fetchone():
            return "guest", ()
        pending = set(held)
        for turn_id in held:
            row = connection.execute("SELECT run_id, state FROM turns WHERE id=?", (turn_id,)).fetchone()
            if not row or (not row[0] and row[1] not in ("running", "waiting")):
                return "unknown", ()
            if row[0]:
                pending.remove(turn_id)
        # Resolve compaction outside the transaction: a slow state DB must not
        # keep a read lock on the ledger while run.started is being written.
        rows = connection.execute(
            "SELECT t.id,t.chat_id,s.session_id FROM turns t LEFT JOIN turn_sessions s ON t.id=s.turn_id "
            "WHERE t.state IN ('running','waiting') AND (t.run_id IS NULL OR t.run_id='')").fetchall()
        connection.rollback()
        if rows:
            sessions = {session}
            if session and all(session not in (chat, noted) for _, chat, noted in rows):
                sessions.update(ancestors())
            pending.update(tid for tid, chat, noted in rows if not session or chat in sessions or noted in sessions)
        return ("hold", tuple(sorted(pending))) if pending else ("owner", ())

    # Caller already observed a ledger. If it vanishes or has no usable schema,
    # don't convert the failed lookup into an owner's notification.
    return _hook_read(home, read, ("unknown", ()))


def upload_for_hook(home: Path, folder: str) -> Optional[dict]:
    """The upload kept in ``folder`` (``Ledger.upload``'s shape), for the
    gateway's hooks: read-only, like ``guest_turn_for_session``. None when
    there is none; ``LedgerReadError`` when it can't be read."""
    def read(connection: sqlite3.Connection) -> Optional[dict]:
        if connection.execute("PRAGMA user_version").fetchone()[0] < 5:
            return None  # before uploads existed: none kept
        row = connection.execute("SELECT folder, guest, name, size, sha256, at FROM uploads WHERE folder=?",
                                 (folder,)).fetchone()
        if row is None:
            return None
        chats = [r[0] for r in connection.execute("SELECT chat FROM upload_chats WHERE folder=?",
                                                  (folder,)).fetchall()]
        return {**dict(zip(("folder", "guest", "name", "size", "sha256", "at"), row)), "chats": chats}

    return _hook_read(home, read, None)


def _hook_read(home: Path, read: Callable[[sqlite3.Connection], Any], empty: Any) -> Any:
    """``read`` on a read-only connection to the ledger, for the gateway's
    hooks: ``empty`` when there is no file or no schema yet, and
    ``LedgerReadError`` for any other failure. Never cached, never creates the file."""
    path = ledger_root(home) / guest_lane.DIRECTORY / FILE_NAME
    try:
        exists = path.exists()
    except OSError as exc:
        raise LedgerReadError(type(exc).__name__) from exc
    if not exists:
        return empty
    connection = _open_readonly(path, HOOK_BUSY_MS)
    if connection is None:
        return empty
    try:
        return read(connection)
    except sqlite3.Error as exc:
        raise LedgerReadError(type(exc).__name__) from exc
    finally:
        connection.close()


def live_for_hooks(home: Path) -> tuple[bool, bool]:
    """Whether any guest turn is running or waiting, and whether any chat is
    Private: one read, so a hook with neither to find decides at once and
    walks no session store. (False, False) with no file or no schema yet."""
    def read(connection: sqlite3.Connection) -> tuple[bool, bool]:
        live = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM turns WHERE state IN ('running','waiting'))").fetchone()[0]
        private = connection.execute("SELECT EXISTS (SELECT 1 FROM chats WHERE mode='private')").fetchone()[0]
        return bool(live), bool(private)

    return _hook_read(home, read, (False, False))


def turn_for_hooks(home: Path, turn_id: str) -> Optional[Turn]:
    """``Ledger.get`` for the gateway's hooks: a guest's turn by its id, ended ones too."""
    def read(connection: sqlite3.Connection) -> Optional[Turn]:
        row = connection.execute(f"SELECT {_turn_columns(connection)} FROM turns WHERE id=?", (turn_id,)).fetchone()
        return _turn(connection, row) if row else None

    return _hook_read(home, read, None)


def chat_for_hooks(home: Path, chat_id: str) -> Optional[Chat]:
    """``Ledger.chat`` for the gateway's hooks (read-only, never cached)."""
    def read(connection: sqlite3.Connection) -> Optional[Chat]:
        row = connection.execute(
            f"SELECT {_chat_columns(connection)} FROM chats WHERE id=?", (chat_id,)).fetchone()
        return Chat(*row) if row else None

    return _hook_read(home, read, None)


def private_sessions_for_hooks(home: Path) -> frozenset[str]:
    """Every Hermes session of a Private chat: the chats' own ids and each
    session a turn in one ran under (a compression's continuation)."""
    return _hook_read(home, lambda connection: frozenset(r[0] for r in connection.execute(
        "SELECT id FROM chats WHERE mode='private' UNION SELECT s.session_id FROM turn_sessions s "
        "JOIN turns t ON t.id=s.turn_id JOIN chats c ON c.id=t.chat_id WHERE c.mode='private'")), frozenset())


def guest_sessions_for_hooks(home: Path, guest_id: str) -> frozenset[str]:
    """Every Hermes session of the chats ``guest_id`` started: the chats' own
    ids and each session a turn in one of them ran under. A turn of theirs in
    a chat someone else started doesn't count."""
    return _hook_read(home, lambda connection: frozenset(r[0] for r in connection.execute(
        "SELECT id FROM chats WHERE started_by=? UNION SELECT s.session_id FROM turn_sessions s "
        "JOIN turns t ON t.id=s.turn_id JOIN chats c ON c.id=t.chat_id WHERE c.started_by=?",
        (guest_id, guest_id))), frozenset())


def sent_for_hooks(home: Path, prompt_sha: str) -> bool:
    """Whether a guest's turn sent a prompt with this digest."""
    return _hook_read(home, lambda connection: connection.execute(
        "SELECT 1 FROM turns WHERE prompt_sha=? LIMIT 1", (prompt_sha,)).fetchone() is not None, False)


def chats_for_hooks(home: Path) -> tuple[dict[str, Chat], dict[str, str]]:
    """Every chat the guest lane knows, by id, and each Hermes session a turn
    in one moved to (a compression's continuation), mapped to its chat: for
    the gateway's past-chat search, read once per search."""
    def read(connection: sqlite3.Connection) -> tuple[dict[str, Chat], dict[str, str]]:
        chats = {row[0]: Chat(*row) for row in connection.execute(
            f"SELECT {_chat_columns(connection)} FROM chats")}
        moved = {row[0]: row[1] for row in connection.execute(
            "SELECT s.session_id, t.chat_id FROM turn_sessions s JOIN turns t ON t.id=s.turn_id")}
        return chats, moved

    return _hook_read(home, read, ({}, {}))
