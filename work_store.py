"""The registry of a bot's work (Bot workstreams, designs/bot-mode-coordinator).

Each bot coordinates its own work: the sessions its Bot Chat started, the asks
it sent other bots and the asks other bots sent it. One SQLite file per
profile, ``<profile home>/conduit/workstreams.db``, holds them. Only this
plugin writes it, from that profile's copy (its tools and hooks) and from the
launch profile's (the dashboard routes), so every write is a transaction and
nothing relies on a lock in one copy's memory.

Hermes keeps the sessions themselves; a row only says whose work a session
is, what it was asked to do and how it went. The model names work by ref (W1, W2 for workstreams, A1, A2 for asks), and a ref
is looked up in this bot's own file only.

Three tables beside ``work``: ``steps`` journals every tool call a workstream
starts and ends (what a restart reads to tell safe work from uncertain work),
``outbox`` keeps every turn the broker sends until Hermes takes it, and
``meta`` the bot's settings and ref counters.

Two more for coordination (work_coord): ``events`` is the ledger of what
happened in each workstream, each row with who said it and where it was read
from, and ``proposals`` what the Bot Chat asked the user and what they
answered.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

try:
    from . import sqlite_journal
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib
    import sys as _sys

    # One module under one name, so every by-path load of this file shares
    # its decisions instead of asking Hermes again from a cache of its own.
    _JOURNAL = "conduit_push_sqlite_journal"
    sqlite_journal = _sys.modules.get(_JOURNAL)
    if sqlite_journal is None:
        _spec = _util.spec_from_file_location(_JOURNAL, _pathlib.Path(__file__).with_name("sqlite_journal.py"))
        sqlite_journal = _util.module_from_spec(_spec)
        _sys.modules[_JOURNAL] = sqlite_journal
        try:
            _spec.loader.exec_module(sqlite_journal)
        except BaseException:
            _sys.modules.pop(_JOURNAL, None)
            raise

DIRECTORY = "conduit"
FILE_NAME = "workstreams.db"
SCHEMA_VERSION = 1

# What a Bot Chat may do itself (designs/bot-mode-coordinator C.4; work_tool
# has the rules): "off" is a Bot Chat without workstreams; "strict" ("Only
# Coordinates") keeps its own tools and what shows or asks the user; "lookups"
# ("Quick Things Here") also runs any tool for a few steps a turn; "open"
# ("Everything Here") runs everything itself, workstreams included. Lookups
# keeps its stored name, which Conduit and the CLI already send, though it
# no longer means read-only (Eric 2026-11-08, notifier issue 619).
POLICIES = ("off", "strict", "lookups", "open")
# On for every bot until the user turns it off (C.4, M3). Lookups (Eric
# 2026-11-03): a quick ask answered in the Bot Chat beats a workstream
# started for it; strict and open stay choices in Edit Bot > Work.
DEFAULT_POLICY = "lookups"
# Four at once (Eric 2026-11-10, raised from 2 after six ran cleanly in the
# two-hour coordination run); a bot with a saved number keeps it.
DEFAULT_MAX_RUNNING = 4
# How many steps a Quick Things Here turn does in the Bot Chat before the
# rest goes to a workstream (Eric 2026-11-10: "can that number be
# configurable?"). The first is the default.
QUICK_STEPS = (5, 10, 20)
AUTO_SEND_LIMITS = (4, 8, 16, 32)
DEFAULT_AUTO_SEND_LIMIT = 8


def _auto_send_limit(raw: Optional[str]) -> int:
    if raw is None:
        return DEFAULT_AUTO_SEND_LIMIT
    return next((limit for limit in AUTO_SEND_LIMITS if str(limit) == raw), min(AUTO_SEND_LIMITS))


@dataclass(frozen=True)
class SendRefusal:
    count: int
    retry_after: int  # zero when another send is still in flight
    alert_at: float = 0.0

# What a restart does with a workstream it stopped that had nothing
# uncertain in flight (C.7): continue it once, or only tell the coordinator.
AFTER_RESTART = ("continue", "ask")
DEFAULT_AFTER_RESTART = "continue"
# What counts as the user's go-ahead in the bot's workstreams (C.11, M3):
# "chats" follows the bot's approval mode in Hermes, "ask" holds them to the
# user's own words whatever Hermes does, "off" lets them run without asking.
WORKSTREAM_APPROVALS = ("chats", "ask", "off")
# How independently the Bot Chat keeps its workstreams working together in
# the turns it starts itself (work_coord; Eric 2026-11-10): "off" is a Bot
# Chat that only passes reports on, "ask" asks the user before it starts,
# stops or redirects work, "auto" does those on its own.
COORDINATION = ("off", "ask", "auto")
DEFAULT_COORDINATION = "ask"
WATCH_LIMITS = {"reads": 240, "wakeups": 120}


def valid_watch_budget(value: Any) -> bool:
    return (isinstance(value, dict) and value.keys() == WATCH_LIMITS.keys()
            and all(type(value[k]) is int and 1 <= value[k] <= ceiling for k, ceiling in WATCH_LIMITS.items()))


def _watch_budget(raw: Optional[str]) -> dict:
    if raw is None:  # no setting on older installations
        return {"reads": 30, "wakeups": 12}
    try:
        value = json.loads(raw)
        if valid_watch_budget(value):
            return value
    except (ValueError, RecursionError):
        pass
    # A corrupt setting must not silently raise a previously low budget.
    return {"reads": 1, "wakeups": 1}


EVENT_CHARS = 600
EVENTS_KEEP_S = 14 * 24 * 3600.0
DEFAULT_WORKSTREAM_APPROVALS = "chats"
# What Edit Bot > Work's Workstream Model keeps; Hermes' session.create takes the same names.
WORKSTREAM_MODEL_KEYS = ("model", "provider", "reasoning_effort")
WORKSTREAM_MODEL_MAX_CHARS = 200
# Hermes' levels and "none" for off, as work_models.REASONING has them (work_store
# loads on its own too, outside the package, so it keeps its own copy).
REASONING = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def model_pick_ok(picked: Any) -> bool:
    """A Workstream Model pick both the settings route and the CLI keep: a
    dict of WORKSTREAM_MODEL_KEYS with a model, or with only a reasoning
    level (the Bot Chat's model at a level of its own; Hermes' session.create
    takes the level alone), each value one short line."""
    if not isinstance(picked, dict) or set(picked) - set(WORKSTREAM_MODEL_KEYS):
        return False
    if not _filled(picked.get("model")) and (_filled(picked.get("provider")) or not _filled(picked.get("reasoning_effort"))):
        return False
    effort = picked.get("reasoning_effort")
    if _filled(effort) and effort.strip().lower() not in REASONING:
        return False
    return all(value is None or (isinstance(value, str) and len(value) <= WORKSTREAM_MODEL_MAX_CHARS
                                 and value.isprintable())
               for value in picked.values())


MAX_RUNNING_LIMIT = 12


def _filled(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _model_kept(value: Any) -> bool:
    """A kept Workstream Model: a model, or a reasoning level on the Bot Chat's."""
    return isinstance(value, dict) and (_filled(value.get("model")) or _filled(value.get("reasoning_effort")))

# When the bot an ask went to last said where it stands, by the ask's id.
HEARD = "ask-heard:"
KINDS = ("workstream", "ask_out", "ask_in")
# An outbox row's kind: the ask ``ref`` was answered, and its answer (the row's last_result) isn't on its way yet.
ANSWER_DUE = "answer_due"
# "needs_you": waiting on an approval or a question from the user;
# "waiting": an ask_out whose answer hasn't come; "ready": finished with
# something for the user to look at (a draft, a diff); "interrupted": a
# restart stopped it mid-turn.
STATUSES = ("starting", "running", "needs_you", "waiting", "ready", "done", "failed", "stopped", "interrupted")
# "ready" stays active: it waits on the user to look, until it's closed.
ACTIVE = ("starting", "running", "needs_you", "waiting", "ready")
RESULT_CHARS = 2000   # shown
KEPT_CHARS = 16_000   # kept: a report cut here went on as the whole answer (Raiden's A68, 2026-12-22)
TITLE_CHARS = 80
GOAL_CHARS = 2000
STEP_SUMMARY_CHARS = 200
REF = re.compile(r"^([WA])(\d{1,6})$")
# A request from a call's chat for the Bot Chat's coordinator (notifier issue
# 1785): its own ref, so it can't be taken for a workstream or an ask.
REQUEST_REF = re.compile(r"^RQ(\d{1,6})$")
# What the call's chat is told: taken by the coordinator's pending queue
# (accepted), kept to be sent (queued), refused (rejected), or needs the
# user's words first (clarification). "done" is the state once the
# coordinator's own tool call records what it did for it; a queued request
# whose delivery Hermes didn't confirm is uncertain and never resent blindly.
REQUEST_RECEIPTS = ("accepted", "queued", "rejected", "clarification")
REQUEST_STATES = REQUEST_RECEIPTS + ("doing", "done")
# What the call's chat may ask the coordinator to do (notifier issue 1785): the work tools a worker can't call.
REQUEST_KINDS = ("work_start", "work_close", "work_ask", "work_tell")
# The columns request_update may set.
_REQUEST_FIELDS = ("receipt", "status", "ref", "note", "words", "data", "admission_id", "outbox_id", "uncertain",
                   "tries", "done_at")
# A one-way handoff from one of a bot's own chats to another bot's Bot Chat
# (W13 cross-bot handoff): its own ref, so it can't be taken for work or a
# call's request. Its receipt says queued (kept, not yet in the Bot Chat),
# delivered (a visible entry is in the Bot Chat) or acknowledged (its Bot
# Chat's turn read it); failed is a delivery whose retries ran out.
HANDOFF_REF = re.compile(r"^H(\d{1,6})$")
HANDOFF_STATES = ("queued", "delivered", "acknowledged", "failed")
_HANDOFF_FIELDS = ("status", "note", "submission_id", "outbox_id", "note_written", "uncertain", "wake_inflight",
                   "tries", "delivered_at", "acknowledged_at", "receipt_pending")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS work (
    ref TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    coordinator TEXT NOT NULL DEFAULT '',
    requested_by TEXT NOT NULL DEFAULT '{}',
    executor TEXT NOT NULL DEFAULT '{}',
    reply_to TEXT NOT NULL DEFAULT '{}',
    ask_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    last_result TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    seen_at REAL NOT NULL DEFAULT 0,
    closed_at REAL NOT NULL DEFAULT 0,
    progress TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS work_session ON work (session_id);
CREATE INDEX IF NOT EXISTS work_ask ON work (ask_id);
CREATE INDEX IF NOT EXISTS work_open_status ON work (closed_at, status);
CREATE TABLE IF NOT EXISTS routine_heartbeats (
    ask_id TEXT PRIMARY KEY,
    peer TEXT NOT NULL,
    receipt TEXT NOT NULL,
    received_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS retire_routine_heartbeats AFTER UPDATE OF status, closed_at ON work
WHEN OLD.kind = 'ask_out' AND (NEW.status != 'waiting' OR NEW.closed_at != 0)
BEGIN DELETE FROM routine_heartbeats WHERE ask_id = OLD.ask_id; END;
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL DEFAULT '',
    tool_call_id TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS steps_open ON steps (ref, ended_at);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY,
    ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    accepted_at REAL NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (accepted_at, outcome, created_at);
CREATE INDEX IF NOT EXISTS outbox_ref_kind ON outbox (ref, kind, created_at);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    who TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL,
    key TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_ref ON events (ref, id);
CREATE INDEX IF NOT EXISTS events_at ON events (at);
CREATE UNIQUE INDEX IF NOT EXISTS events_key ON events (key) WHERE key != '';
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    ref TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    answer TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    answered_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS proposals_status ON proposals (status, answered_at);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    receipt TEXT NOT NULL,
    status TEXT NOT NULL,
    coordinator TEXT NOT NULL,
    chat TEXT NOT NULL,
    call_id TEXT NOT NULL DEFAULT '',
    ref TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}',
    words TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    submission_id TEXT NOT NULL DEFAULT '',
    admission_id TEXT NOT NULL DEFAULT '',
    outbox_id TEXT NOT NULL DEFAULT '',
    uncertain INTEGER NOT NULL DEFAULT 0,
    tries INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    done_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS requests_status ON requests (status, created_at);
CREATE INDEX IF NOT EXISTS requests_chat ON requests (chat, created_at);
CREATE INDEX IF NOT EXISTS requests_coordinator ON requests (coordinator, status, created_at);
CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    idem_key TEXT NOT NULL UNIQUE,
    origin_profile TEXT NOT NULL,
    origin_name TEXT NOT NULL,
    source_chat TEXT NOT NULL,
    target_profile TEXT NOT NULL,
    target_name TEXT NOT NULL,
    target_chat TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    attachment TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    submission_id TEXT NOT NULL DEFAULT '',
    outbox_id TEXT NOT NULL DEFAULT '',
    note_written INTEGER NOT NULL DEFAULT 0,
    uncertain INTEGER NOT NULL DEFAULT 0,
    wake_inflight INTEGER NOT NULL DEFAULT 0,
    tries INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    delivered_at REAL NOT NULL DEFAULT 0,
    acknowledged_at REAL NOT NULL DEFAULT 0,
    receipt_pending TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS handoffs_status ON handoffs (status, created_at);
CREATE INDEX IF NOT EXISTS handoffs_target ON handoffs (target_profile, target_chat, status);
"""

_JSON_FIELDS = ("requested_by", "executor", "reply_to", "progress")
# Columns added after a registry's first version: (name, definition).
_ADDED_COLUMNS = (("progress", "TEXT NOT NULL DEFAULT '{}'"), ("turn_at", "REAL NOT NULL DEFAULT 0"),
                  ("pinned_at", "REAL NOT NULL DEFAULT 0"), ("resolved_by", "TEXT NOT NULL DEFAULT ''"),
                  ("reopened_at", "REAL NOT NULL DEFAULT 0"), ("left_alone_at", "REAL NOT NULL DEFAULT 0"),
                  ("host", "TEXT NOT NULL DEFAULT ''"))
# The same for the outbox: when a send showed in its target's saved messages,
# and whether a turn the Bot Chat started itself sent it (work_coord).
_ADDED_OUTBOX_COLUMNS = (("delivered_at", "REAL NOT NULL DEFAULT 0"), ("own", "INTEGER NOT NULL DEFAULT 0"),
                         ("host", "TEXT NOT NULL DEFAULT ''"),
                         # Work wakes only: length of the leading answer block, zero for a report alone.
                         ("wake_answer_chars", "INTEGER"))
# A question about several workstreams names the rest in ``also`` (space
# apart), ``ref`` keeping the first for older apps; ``new`` is what a
# question asked again after a decline says came up since (Eric 2026-11-10).
_ADDED_HANDOFF_COLUMNS = (("receipt_pending", "TEXT NOT NULL DEFAULT ''"),
                          ("wake_inflight", "INTEGER NOT NULL DEFAULT 0"))
_ADDED_PROPOSAL_COLUMNS = (("also", "TEXT NOT NULL DEFAULT ''"), ("new", "TEXT NOT NULL DEFAULT ''"),
                           # The chat it was asked in, when not the Bot Chat (its answer goes there).
                           ("chat", "TEXT NOT NULL DEFAULT ''"),
                           # Its options (a JSON list), and which one the bot recommends.
                           ("choices", "TEXT NOT NULL DEFAULT '[]'"), ("recommended", "TEXT NOT NULL DEFAULT ''"),
                           # The bot goes ahead on its recommendation until the user answers.
                           ("going_ahead", "INTEGER NOT NULL DEFAULT 0"),
                           # "clarify": a clarify question that ran out unanswered, kept;
                           # ``source_id`` is its card's request id.
                           ("source", "TEXT NOT NULL DEFAULT ''"), ("source_id", "TEXT NOT NULL DEFAULT ''"))
# Who can start a job of their own that's kept here too (M5): a call's
# job runs as the call says, never under the coordinator's limit.
CALL_VIA = ("phone", "watch")
_FROM_CALL = "COALESCE(json_extract(requested_by, '$.by'), '') IN ('phone', 'watch')"
# A workstream at work, a call's job's too: closed or not, its session is still at it.
_AT_WORK = "kind = 'workstream' AND status IN ('starting', 'running', 'needs_you')"
# One whose turn is over, whatever its card says, with a job of its own nobody has accounted for: that job's end starts it
# again without asking, so it keeps its slot (Eric, 2026-12-26). Records that can't be read count as such a job, so a
# damaged or older one never shows a slot free that isn't. Read from the records alone: the apps' process has no jobs.
_GOES_ON = ("kind = 'workstream' AND closed_at = 0 AND status IN ('waiting', 'ready', 'done', 'failed', 'interrupted') "
            "AND COALESCE((SELECT CASE WHEN NOT json_valid(m.value) THEN work.status != 'done' "
            "WHEN COALESCE(json_extract(m.value, '$.state'), '') IN ('stopped', 'resolved') THEN 0 "
            "WHEN COALESCE(json_type(m.value, '$.jobs'), '') != 'object' THEN work.status != 'done' "
            "WHEN json_extract(m.value, '$.uncertain') THEN 1 "
            "ELSE EXISTS (SELECT 1 FROM json_each(m.value, '$.jobs') j WHERE CASE WHEN j.type != 'object' THEN 1 "
            "ELSE NOT (COALESCE(json_extract(j.value, '$.seen'), 0) OR COALESCE(json_extract(j.value, '$.refused'), 0)) END) END "
            "FROM meta m WHERE m.key = 'assignment:v1:' || work.ref), status = 'waiting')")
# A workstream holding one of its bot's running slots (a call's job holds none). What a start is refused by and what the
# apps show are both this.
_HOLDS = f"(({_AT_WORK}) OR ({_GOES_ON})) AND NOT ({_FROM_CALL})"


def _room(con: sqlite3.Connection, limit: int, ref: str = "", *, back: bool = False, nudge: bool = False) -> bool:
    """Whether a new workstream, or ``ref``, may run now. One that holds a slot already goes on in it, also when the bot
    is over its limit, but not for a ``nudge``: what another workstream tells it can wait. ``back``: a restart cut it off,
    so it had a slot; others that merely go on by themselves don't keep it out, since nothing new started meanwhile."""
    held = f"{_AT_WORK} AND NOT ({_FROM_CALL})" if back else _HOLDS
    if con.execute(f"SELECT COUNT(*) FROM work WHERE {held} AND ref != ?", (ref,)).fetchone()[0] < limit:
        return True
    return bool(ref and not nudge and con.execute(f"SELECT 1 FROM work WHERE ref = ? AND {_HOLDS}", (ref,)).fetchone())


class StartedMeanwhile(Exception):
    """Another workstream was started since the caller looked for work like its own. ``upto``: ``started_upto`` now."""

    def __init__(self, upto: int) -> None:
        super().__init__(f"workstreams were started up to {upto}")
        self.upto = upto


@dataclass
class Work:
    ref: str
    kind: str
    status: str
    title: str = ""
    goal: str = ""
    session_id: str = ""
    coordinator: str = ""
    requested_by: dict = field(default_factory=dict)
    executor: dict = field(default_factory=dict)
    reply_to: dict = field(default_factory=dict)
    ask_id: str = ""
    idempotency_key: str = ""
    last_result: str = ""
    error: str = ""
    cwd: str = ""
    repo: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    seen_at: float = 0.0
    closed_at: float = 0.0
    # The worker's own checklist (work_progress): {"steps": [{"step", "state"}],
    # "ready": bool}.
    progress: dict = field(default_factory=dict)
    # When the workstream's latest turn started: a restart reads the steps
    # since then as the turn it stopped.
    turn_at: float = 0.0
    # The user pinned it in Conduit's Work panel (0: not pinned).
    pinned_at: float = 0.0
    # Who resolved it (closed it): "user" from the Work panel, "bot" with
    # work_close; empty while it's open.
    resolved_by: str = ""
    # When the user last reopened it from the Work panel's Resolved list.
    reopened_at: float = 0.0
    # The user kept the Bot Chat out of it, "Keep {bot} out of this" (0: not): the Bot Chat sends it nothing
    # and doesn't stop it in a turn the user didn't start.
    left_alone_at: float = 0.0
    # The Hermes process that ran its latest turn ("pid:start time",
    # host_stamp): only that process, or one after it, may take it for
    # stopped by a restart (notifier#744). Empty: not known.
    host: str = ""

    @property
    def active(self) -> bool:
        return self.status in ACTIVE and not self.closed_at

    @property
    def changed_since_seen(self) -> bool:
        return self.updated_at > self.seen_at


def path_for(home: Path) -> Path:
    return Path(home) / DIRECTORY / FILE_NAME


def exists(home: Path) -> bool:
    return path_for(home).is_file()


# The host's own default (notifier#1251): what every bot of this Hermes that
# never picked a setting runs, new profiles included, in the root home. Set
# with `hermes conduit-push work on|off --default`; a bot's own pick wins.
HOST_DEFAULTS_FILE = "conduit-host-defaults.json"

# What the user's last tap on Restart Now (Conduit's update and restart screens)
# stops, in the root home: when, and the chats that were running. The app then
# stops each of those itself, which ends its turn just as their own Stop does.
RESTART_ASKED_FILE = "conduit-restart-asked"
RESTART_ASKED_S = 120.0


def note_restart_asked(home: Path, chats: list[str]) -> None:
    path = host_root(home) / RESTART_ASKED_FILE
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps({"at": time.time(), "chats": chats}), encoding="utf-8")
    temp.replace(path)


def forget_restart_asked(home: Path) -> None:
    (host_root(home) / RESTART_ASKED_FILE).unlink(missing_ok=True)


def restart_asked(home: Path, chat: str, began: float) -> float:
    """When Restart Now was tapped, if that's what just stopped this chat's
    turn (one that ran at the tap, a moment ago), else 0."""
    try:
        kept = json.loads((host_root(home) / RESTART_ASKED_FILE).read_text(encoding="utf-8"))
        at, chats = float(kept["at"]), kept["chats"]
    except (OSError, ValueError, TypeError, KeyError):
        return 0.0
    return at if began <= at <= time.time() <= at + RESTART_ASKED_S and isinstance(chats, list) and chat in chats else 0.0


def host_root(home: Path) -> Path:
    """The root Hermes home ``home`` belongs to: Hermes' own answer where it
    has one, else ``home`` with ``profiles/<name>`` taken off."""
    home = Path(home)
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root(home=home))
    except Exception:  # noqa: BLE001 — an older Hermes, or one that answers oddly: the plain rule
        pass
    return home.parent.parent if home.parent.name == "profiles" else home


# A bot with no registry reads the host default on every tool call (the
# Bot Chat's policy check), so a read is kept this long; this process's own
# change clears it at once, another process's shows within it.
HOST_DEFAULT_CACHE_S = 2.0
_host_default_cache: dict[str, tuple[float, Optional[str]]] = {}
_host_default_cache_lock = threading.Lock()
_host_default_write_lock = threading.Lock()

# Per-(realpath, st_dev, st_ino) schema init cache -> SQLite PRAGMA schema_version so hot
# writes don't re-run DDL while in-place schema changes still trigger migration.
_schema_ready: dict[tuple[str, int, int], int] = {}
_schema_lock = threading.Lock()
_LOCK_BUSY = frozenset({errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)})


def _file_identity(path: Path) -> Optional[tuple[str, int, int]]:
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
        if st.st_ino == 0:
            return None
        return (real, st.st_dev, st.st_ino)
    except OSError:
        return None


@contextmanager
def _exclusive_file(handle: Any) -> Iterator[None]:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError as exc:
                if exc.errno not in _LOCK_BUSY or attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield


def kept_chars(home: Path) -> int:
    """How much of a report is kept: all of it that fits in the new way of working, as much as is shown in the old."""
    from . import work_passive

    return KEPT_CHARS if work_passive.enabled(home) else RESULT_CHARS


class HostDefaultUnreadable(OSError):
    """The host's defaults file is there but couldn't be read this time."""


def host_default_policy(home: Path, *, raise_unreadable: bool = False) -> Optional[str]:
    """The host's default setting, or None when it has none. A value this
    version doesn't know reads as strict, as a bot's own does. A file that
    is there but can't be read is no default this time and is read again
    next time, so a default of off never lapses for a while because one
    read failed; with ``raise_unreadable`` it raises HostDefaultUnreadable
    instead, for a caller that keeps what it answers (work_tool.policy).
    A file that isn't JSON is no default, kept like any read: reading it on
    every call wouldn't help."""
    path = host_root(home) / HOST_DEFAULTS_FILE
    key = str(path)
    now = time.monotonic()
    with _host_default_cache_lock:
        hit = _host_default_cache.get(key)
    if hit and now - hit[0] < HOST_DEFAULT_CACHE_S:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = None
    except (ValueError, RecursionError):
        data = None
    except OSError as error:
        if raise_unreadable:
            raise HostDefaultUnreadable(str(error)) from error
        return None
    value = data.get("workstreams") if isinstance(data, dict) else None
    if value is not None and value not in POLICIES:
        value = "strict"
    with _host_default_cache_lock:
        _host_default_cache[key] = (now, value)
    return value


def default_policy(home: Path, *, raise_unreadable: bool = False) -> str:
    """What a bot that never picked a setting runs: the host's default, else
    DEFAULT_POLICY (workstreams on)."""
    return host_default_policy(home, raise_unreadable=raise_unreadable) or DEFAULT_POLICY


def set_host_default_policy(home: Path, policy: Optional[str]) -> None:
    """Sets the host's default (None takes it away), written whole so a
    reader never sees half a file."""
    if policy is not None and policy not in POLICIES:
        raise ValueError(f"policy must be one of {', '.join(POLICIES)}")

    def change(data: dict) -> None:
        if policy is None:
            data.pop("workstreams", None)
        else:
            data["workstreams"] = policy

    _change_host_defaults(home, change)


def _change_host_defaults(home: Path, change: Any) -> None:
    path = host_root(home) / HOST_DEFAULTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with _host_default_write_lock, open(lock_path, "a+b") as lock_handle, _exclusive_file(lock_handle):
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        change(data)
        body = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, path)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
        with _host_default_cache_lock:
            _host_default_cache.pop(str(path), None)
            _managed_cache.pop(str(path), None)


# Whether bots of this Hermes that never picked run the new way of working.
# Conduit 2.8.0 and later turns it on once; nothing kept is off.
MANAGED_WORK = ("on", "off")
_managed_cache: dict[str, tuple[float, Optional[str]]] = {}


def host_managed_work(home: Path) -> Optional[str]:
    """``on``, ``off`` or None when nobody chose. A file that can't be read is None, and read again next time."""
    path = host_root(home) / HOST_DEFAULTS_FILE
    key, now = str(path), time.monotonic()
    with _host_default_cache_lock:
        hit = _managed_cache.get(key)
    if hit and now - hit[0] < HOST_DEFAULT_CACHE_S:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError):
        data = None
    except OSError:
        return None
    value = data.get("managed_work") if isinstance(data, dict) else None
    value = value if value in MANAGED_WORK else None
    with _host_default_cache_lock:
        _managed_cache[key] = (now, value)
    return value


def set_host_managed_work(home: Path, value: str, *, only_if_unset: bool = False) -> None:
    """Keeps the host's choice. With ``only_if_unset`` one already made stands."""
    if value not in MANAGED_WORK:
        raise ValueError("managed_work is on or off")

    def change(data: dict) -> None:
        if not only_if_unset or data.get("managed_work") not in MANAGED_WORK:
            data["managed_work"] = value

    _change_host_defaults(home, change)


class _Reads:
    """The connection ``Store.reading`` keeps for one thread: opened by the
    first read, and every read after it sees the registry as it was then."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.con: Optional[sqlite3.Connection] = None

    def current(self) -> sqlite3.Connection:
        if self.con is None:
            con = _connect(self.path)
            con.execute("PRAGMA query_only=1")
            self.con = con
        if not self.con.in_transaction:
            self.con.execute("BEGIN DEFERRED")
        return self.con

    def let_go(self) -> None:
        """Ends what the reads see: a write of this thread never waits on its
        own reads, and the reads after it see what it wrote."""
        if self.con is not None and self.con.in_transaction:
            self.con.execute("COMMIT")

    def close(self) -> None:
        if self.con is not None:
            self.con.close()
            self.con = None


_reads = threading.local()


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=10000")
    except BaseException:
        con.close()
        raise
    return con


class Store:
    """One bot's registry. Cheap to make: each call opens its own connection,
    so a Store can be shared between threads and profile copies."""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.path = path_for(self.home)

    @contextmanager
    def _db(self, write: bool = True) -> Iterator[sqlite3.Connection]:
        """A transaction: a write takes the lock up front; a read (the hooks
        read on every tool call) never waits on one under WAL."""
        kept = getattr(_reads, "kept", None)
        if kept is not None and kept.path == self.path:
            if not write:
                yield kept.current()
                return
            kept.let_go()
        needs_init = False
        ident: Optional[tuple[str, int, int]] = None
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                try:
                    os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
                except OSError:
                    pass
            ident = _file_identity(self.path)
        con = _connect(self.path)
        try:
            if write:
                sqlite_journal.apply(con, self.path)
                ver = con.execute("PRAGMA schema_version").fetchone()[0]
                with _schema_lock:
                    needs_init = ident is None or _schema_ready.get(ident) != ver
                if needs_init:
                    con.executescript(_SCHEMA)
            else:
                con.execute("PRAGMA query_only=1")
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN DEFERRED")
            committed_ver: Optional[int] = None
            try:
                if needs_init:
                    _add_columns(con)  # under the write lock: two first writers can't both add it
                yield con
                if needs_init:
                    committed_ver = con.execute("PRAGMA schema_version").fetchone()[0]
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
            if needs_init:
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
                ident = _file_identity(self.path)
                if ident is not None and committed_ver is not None:
                    with _schema_lock:
                        if len(_schema_ready) >= 256:
                            _schema_ready.clear()
                        _schema_ready[ident] = committed_ver
        finally:
            con.close()

    @contextmanager
    def reading(self) -> Iterator[None]:
        """One connection for every read this thread makes in here, for a list
        that asks a few things of each row. In a busy Hermes each SQLite call
        can wait its turn for the interpreter (5 ms), so a list that opened a
        connection for each took seconds."""
        if getattr(_reads, "kept", None) is not None:
            yield  # one is kept already: this bot's, or another's it's asked from
            return
        kept = _reads.kept = _Reads(self.path)
        try:
            yield
        finally:
            _reads.kept = None
            kept.close()

    def let_go(self) -> None:
        """For ``reading``, before a wait that isn't the registry's (a request
        to the gateway): the reads so far are done with, so a registry without
        WAL can be written meanwhile, and the next read looks afresh."""
        kept = getattr(_reads, "kept", None)
        if kept is not None and kept.path == self.path:
            kept.let_go()

    # Settings

    def get_meta(self, key: str, default: str = "") -> str:
        kept = getattr(_reads, "kept", None)
        if (kept is None or kept.path != self.path or kept.con is None) and not self.path.is_file():
            return default
        with self._db(write=False) as con:
            row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def meta_keys(self, prefix: str) -> list[str]:
        """The keys that start with ``prefix`` and hold a value."""
        if not self.path.is_file():
            return []
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._db(write=False) as con:
            rows = con.execute("SELECT key FROM meta WHERE key LIKE ? ESCAPE '\\' AND value != ''",
                               (escaped + "%",)).fetchall()
        return [row["key"] for row in rows]

    def set_meta(self, key: str, value: str) -> None:
        with self._db() as con:
            con.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                        (key, value, value))

    def policy(self, *, raise_unreadable: bool = False) -> str:
        value = self.get_meta("policy", None)
        if value is None:
            return default_policy(self.home, raise_unreadable=raise_unreadable)
        # A value this version doesn't know holds the Bot Chat to strict.
        return value if value in POLICIES else "strict"

    def set_policy(self, policy: str) -> None:
        if policy not in POLICIES:
            raise ValueError(f"policy must be one of {', '.join(POLICIES)}")
        self.set_meta("policy", policy)

    def max_running(self) -> int:
        try:
            value = int(self.get_meta("max_running", str(DEFAULT_MAX_RUNNING)))
        except ValueError:
            return DEFAULT_MAX_RUNNING
        return min(max(value, 1), MAX_RUNNING_LIMIT)

    def set_max_running(self, value: int) -> None:
        self.set_meta("max_running", str(min(max(int(value), 1), MAX_RUNNING_LIMIT)))

    def quick_steps(self) -> int:
        try:
            value = int(self.get_meta("quick_steps", str(QUICK_STEPS[0])))
        except ValueError:
            return QUICK_STEPS[0]
        return value if value in QUICK_STEPS else QUICK_STEPS[0]

    def set_quick_steps(self, value: int) -> None:
        if value not in QUICK_STEPS:
            raise ValueError(f"quick_steps must be one of {', '.join(str(n) for n in QUICK_STEPS)}")
        self.set_meta("quick_steps", str(value))

    def after_restart(self) -> str:
        value = self.get_meta("after_restart", DEFAULT_AFTER_RESTART)
        return value if value in AFTER_RESTART else DEFAULT_AFTER_RESTART

    def set_after_restart(self, value: str) -> None:
        if value not in AFTER_RESTART:
            raise ValueError(f"after_restart must be one of {', '.join(AFTER_RESTART)}")
        self.set_meta("after_restart", value)

    def workstream_approvals(self) -> str:
        value = self.get_meta("workstream_approvals", DEFAULT_WORKSTREAM_APPROVALS)
        return value if value in WORKSTREAM_APPROVALS else DEFAULT_WORKSTREAM_APPROVALS

    def set_workstream_approvals(self, value: str) -> None:
        if value not in WORKSTREAM_APPROVALS:
            raise ValueError(f"workstream_approvals must be one of {', '.join(WORKSTREAM_APPROVALS)}")
        self.set_meta("workstream_approvals", value)

    def auto_send_limit(self) -> int:
        return _auto_send_limit(self.get_meta("auto_send_limit", None))

    def watch_budget(self) -> dict:
        return _watch_budget(self.get_meta("watch_budget", None))

    def set_watch_budget(self, value: dict) -> None:
        if not valid_watch_budget(value):
            raise ValueError("invalid watch budget")
        self.set_meta("watch_budget", json.dumps(value))

    def coordination(self) -> str:
        value = self.get_meta("coordination", DEFAULT_COORDINATION)
        return value if value in COORDINATION else DEFAULT_COORDINATION

    def set_coordination(self, value: str) -> None:
        if value not in COORDINATION:
            raise ValueError(f"unknown coordination {value}")
        self.set_meta("coordination", value)

    def workstream_model(self) -> dict:
        """The model new workstreams start on, and new work sent to one whose
        model the user didn't change in its chat (``model``, and ``provider``
        and ``reasoning_effort`` when picked), ``reasoning_effort`` alone for
        the Bot Chat's model at that level, or {} for the bot's own, the one
        its Bot Chat uses."""
        try:
            value = json.loads(self.get_meta("workstream_model", "") or "{}")
        except ValueError:
            return {}
        if not _model_kept(value):
            return {}
        return {key: value[key].strip() for key in WORKSTREAM_MODEL_KEYS
                if isinstance(value.get(key), str) and value[key].strip()}

    def set_workstream_model(self, value: Optional[dict]) -> None:
        """``value`` with a ``model`` or a ``reasoning_effort`` (model_pick_ok),
        or None for the bot's own."""
        if value is not None and not model_pick_ok(value):
            raise ValueError("workstream_model needs a model or a reasoning level, each value one short line")
        kept = {key: str(value[key]).strip() for key in WORKSTREAM_MODEL_KEYS
                if isinstance(value, dict) and isinstance(value.get(key), str) and value[key].strip()}
        if kept.get("reasoning_effort"):
            # Kept as Hermes spells its levels, whatever case it came in.
            kept["reasoning_effort"] = kept["reasoning_effort"].lower()
        self.set_meta("workstream_model", json.dumps(kept if _model_kept(kept) else {}))

    # Work

    def started_upto(self) -> int:
        """The number the next workstream gets. Read before looking for work like a new one, for ``add``'s ``looked_upto``."""
        return int(self.get_meta("next_W", "1"))

    def add(self, kind: str, *, title: str, goal: str = "", coordinator: str = "", requested_by: Optional[dict] = None,
            executor: Optional[dict] = None, reply_to: Optional[dict] = None, ask_id: str = "", cwd: str = "",
            repo: str = "", status: str = "starting", running_limit: Optional[int] = None,
            session_id: str = "", ask_guard: Optional[tuple] = None, looked_upto: Optional[int] = None,
            pulse_key: str = "") -> Optional[Work]:
        """A new row under the next ref of its kind, with a fresh idempotency
        key for the session it will start (Hermes answers a repeated create
        under it with the same session; a new start is a new row and key).
        With ``running_limit``, None instead when that many
        workstreams are running already, counted in the same transaction.
        With ``session_id``, the row has it from the start, and a row that
        already has it answers instead (one row per session).
        With ``looked_upto``, StartedMeanwhile instead when another
        workstream was started since: the caller looks again, so the same
        task handed out twice at once can't start twice (issue 1879)."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind}")
        if status not in STATUSES:
            raise ValueError(f"unknown status {status}")
        letter = "W" if kind == "workstream" else "A"
        now = time.time()
        with self._db() as con:
            if ask_guard:
                # Serialize the caller revision, outstanding chain and hourly slot with creation.
                w, target, cap, tell, chain, depth = ask_guard
                current = con.execute('SELECT * FROM work WHERE ref=?',(w.ref,)).fetchone()
                if (not current or _work(current)!=w or w.status!='running' or kind!='ask_out'
                        or con.execute('SELECT count(*) FROM work WHERE session_id=?',(w.session_id,)).fetchone()[0]!=1):
                    return None
                live = {chain[0]}
                for row in con.execute("SELECT requested_by FROM work WHERE kind='ask_in' AND closed_at=0 AND status='running'"):
                    live.update(json.loads(row[0])['chain'])
                if live != set(chain) or len(live)>depth or target in live:
                    return None
                since = now - 3600
                used = sum(json.loads(x[0]).get('bot') == target for x in con.execute(
                    "SELECT executor FROM work WHERE kind='ask_out' AND created_at>=?",(since,)))
                used += con.execute('SELECT count(*) FROM outbox WHERE kind=? AND target=? AND created_at>=?',
                                    (tell,target,since)).fetchone()[0]
                used += con.execute('SELECT count(*) FROM handoffs WHERE target_profile=? AND created_at>=?',
                                    (target,since)).fetchone()[0]
                if used>=cap:
                    return None
            if session_id:
                kept = con.execute("SELECT * FROM work WHERE session_id = ? AND kind = 'workstream' "
                                   "ORDER BY created_at LIMIT 1",
                                   (session_id,)).fetchone()
                if kept is not None:
                    return _work(kept)
            if pulse_key and con.execute("SELECT 1 FROM meta WHERE key=?", (pulse_key,)).fetchone():
                return None
            counter = f"next_{letter}"
            row = con.execute("SELECT value FROM meta WHERE key = ?", (counter,)).fetchone()
            number = int(row["value"]) if row else 1
            # Ahead of the limit: a second copy hears of the first, not that the bot is full.
            if looked_upto is not None and number != looked_upto:
                raise StartedMeanwhile(number)
            if running_limit is not None:
                if not _room(con, running_limit):
                    return None
            con.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                        (counter, str(number + 1), str(number + 1)))
            work = Work(ref=f"{letter}{number}", kind=kind, status=status, title=_clip(title, TITLE_CHARS),
                        goal=_clip(goal, GOAL_CHARS), coordinator=coordinator, requested_by=requested_by or {},
                        executor=executor or {}, reply_to=reply_to or {}, ask_id=ask_id,
                        idempotency_key=f"conduit-work-{uuid.uuid4().hex}", cwd=cwd, repo=repo, created_at=now,
                        updated_at=now, seen_at=now, session_id=session_id)
            con.execute(
                "INSERT INTO work (ref, kind, session_id, coordinator, requested_by, executor, reply_to, ask_id, "
                "idempotency_key, title, goal, status, last_result, error, cwd, repo, created_at, updated_at, "
                "seen_at, closed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (work.ref, work.kind, work.session_id, work.coordinator, json.dumps(work.requested_by),
                 json.dumps(work.executor), json.dumps(work.reply_to), work.ask_id, work.idempotency_key, work.title,
                 work.goal, work.status, "", "", work.cwd, work.repo, now, now, now, 0.0))
            if pulse_key:
                con.execute("INSERT INTO meta(key,value) VALUES(?,?)", (pulse_key, work.ref))
        return work

    def get(self, ref: Any) -> Optional[Work]:
        """The row a ref names in this bot's registry, else None. Anything
        that isn't a ref (a session id, another bot's name) names nothing."""
        ref = normalize_ref(ref)
        if not ref or not self.path.is_file():
            return None
        with self._db(write=False) as con:
            row = con.execute("SELECT * FROM work WHERE ref = ?", (ref,)).fetchone()
        return _work(row) if row else None

    def by_session(self, session_id: Any) -> Optional[Work]:
        """The workstream a session is, else None."""
        if not isinstance(session_id, str) or not session_id or not self.path.is_file():
            return None
        with self._db(write=False) as con:
            row = con.execute("SELECT * FROM work WHERE session_id = ? AND kind = 'workstream' "
                              "ORDER BY created_at LIMIT 1", (session_id,)).fetchone()
        return _work(row) if row else None

    def session_lookup(self, session_id: Any) -> tuple[Optional[Work], int]:
        """``by_session`` and ``running_count(calls=True)`` in one read: the
        hooks ask both for every tool call (notifier issue 960)."""
        if not isinstance(session_id, str) or not session_id or not self.path.is_file():
            return None, 0
        with self._db(write=False) as con:
            row = con.execute("SELECT * FROM work WHERE session_id = ? AND kind = 'workstream' "
                              "ORDER BY created_at LIMIT 1", (session_id,)).fetchone()
            count = con.execute(f"SELECT COUNT(*) AS n FROM work WHERE {_AT_WORK}").fetchone()
        return (_work(row) if row else None), int(count["n"])

    def titles(self, refs: Any) -> dict[str, str]:
        """``{ref: title}`` for these refs, open or closed, reading only those
        two columns of only those rows (the Work panel's poll names the work
        its coordination items cite, notifier issue 822)."""
        wanted = sorted({str(ref) for ref in refs if ref})
        if not wanted or not self.path.is_file():
            return {}
        out: dict[str, str] = {}
        with self._db(write=False) as con:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                for row in con.execute(f"SELECT ref, title FROM work WHERE ref IN ({', '.join('?' * len(chunk))})",
                                       chunk):
                    out[row["ref"]] = row["title"] or ""
        return out

    def list(self, *, active_only: bool = False, include_closed: bool = False, limit: int = 50,
             active_or_changed: bool = False, changed_since: float | None = None,
             by_change: bool = False, calls: Optional[bool] = None) -> list[Work]:
        """Newest first (``by_change``: last changed first). A ``limit`` of
        -1 takes every row. ``active_or_changed``: open rows that are active
        or changed since the coordinator last saw them, chosen before the
        limit. ``changed_since``: only rows changed at or after that time,
        also chosen before the limit."""
        if not self.path.is_file():
            return []
        query = "SELECT * FROM work"
        where = []
        if active_only:
            where.append(f"status IN ({', '.join('?' * len(ACTIVE))}) AND closed_at = 0")
        elif active_or_changed:
            where.append(f"closed_at = 0 AND (status IN ({', '.join('?' * len(ACTIVE))}) OR updated_at > seen_at)")
        elif not include_closed:
            where.append("closed_at = 0")
        if changed_since is not None:
            where.append("updated_at >= ?")
        if calls is not None:
            # Only a call's jobs (True), or only the rest (False).
            where.append(_FROM_CALL if calls else f"NOT ({_FROM_CALL})")
        if where:
            query += " WHERE " + " AND ".join(where)
        order = "updated_at DESC, created_at DESC" if by_change else "created_at DESC"
        if active_or_changed:
            # Active work first, so newer changes never push it out.
            order = f"(status IN ({', '.join('?' * len(ACTIVE))})) DESC, " + order
        query += f" ORDER BY {order} LIMIT ?"
        since = () if changed_since is None else (changed_since,)
        params: tuple = ((*ACTIVE, *since, *ACTIVE, limit) if active_or_changed else (*ACTIVE, *since, limit)
                         if active_only else (*since, limit))
        with self._db(write=False) as con:
            rows = con.execute(query, params).fetchall()
        return [_work(row) for row in rows]

    def resolved(self, *, before: float | None = None, limit: int = 50) -> list[Work]:
        """Closed rows, last closed first; ``before``: only those closed
        before that time (the next page)."""
        if not self.path.is_file():
            return []
        query = "SELECT * FROM work WHERE closed_at > 0"
        params: tuple = ()
        if before is not None:
            query += " AND closed_at < ?"
            params = (before,)
        query += " ORDER BY closed_at DESC, created_at DESC LIMIT ?"
        with self._db(write=False) as con:
            rows = con.execute(query, (*params, limit)).fetchall()
        return [_work(row) for row in rows]

    def session_ids(self) -> list[str]:
        """Every workstream's chat, open or resolved, but a call's job's."""
        if not self.path.is_file():
            return []
        with self._db(write=False) as con:
            # A call's job stays in the chat lists, under Voice Jobs.
            rows = con.execute("SELECT session_id FROM work WHERE kind = 'workstream' AND session_id != '' "
                               f"AND NOT ({_FROM_CALL})").fetchall()
        return [row[0] for row in rows]

    def count(self, *, closed: bool) -> int:
        """How many rows are closed (``closed``) or open."""
        if not self.path.is_file():
            return 0
        with self._db(write=False) as con:
            return con.execute("SELECT COUNT(*) FROM work WHERE closed_at " + ("> 0" if closed else "= 0")).fetchone()[0]

    def by_ask(self, ask_id: Any, kind: str) -> Optional[Work]:
        """The row of this kind an ask between bots shares its id with."""
        if not isinstance(ask_id, str) or not ask_id or not self.path.is_file():
            return None
        with self._db(write=False) as con:
            row = con.execute("SELECT * FROM work WHERE ask_id = ? AND kind = ?", (ask_id, kind)).fetchone()
        return _work(row) if row else None

    def routine_progress(self, ask_id: str, peer: str) -> bool:
        """One pending heartbeat per live ask, across processes and restarts.

        No free text and no wake. Check ownership and liveness under the
        same lock as the upsert, so a close/answer always wins. Replacing
        the receipt makes an earlier render unable to consume newer news.
        """
        with self._db() as con:
            row = con.execute("SELECT * FROM work WHERE ask_id = ? AND kind = 'ask_out' "
                              "AND status = 'waiting' AND closed_at = 0", (ask_id,)).fetchone()
            if not row or not peer or (_work(row).executor or {}).get("bot") != peer:
                return False
            con.execute("INSERT OR REPLACE INTO routine_heartbeats (ask_id, peer, receipt, received_at) "
                        "VALUES (?, ?, ?, ?)", (ask_id, peer, uuid.uuid4().hex[:16], time.time()))
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (HEARD + ask_id, str(time.time())))
        return True

    def ask_heard(self, ask_id: str) -> None:
        """The bot asked said where the ask stands. Kept apart from the heartbeat, which goes once it's read."""
        self.set_meta(HEARD + ask_id, str(time.time()))

    def routine_pending(self) -> list[dict]:
        return self._read("SELECT p.*, w.ref FROM routine_heartbeats p JOIN work w ON w.ask_id = p.ask_id "
                          "WHERE w.kind = 'ask_out' AND w.status = 'waiting' AND w.closed_at = 0 "
                          "ORDER BY p.received_at, w.ref")

    def routine_seen(self, rows: list[dict]) -> None:
        if rows:
            with self._db() as con:
                con.executemany("DELETE FROM routine_heartbeats WHERE ask_id = ? AND receipt = ?",
                                [(row["ask_id"], row["receipt"]) for row in rows])

    def asks_since(self, kind: str, since: float) -> list[Work]:
        """Asks of this kind made at or after ``since``, newest first."""
        if not self.path.is_file():
            return []
        with self._db(write=False) as con:
            rows = con.execute("SELECT * FROM work WHERE kind = ? AND created_at >= ? ORDER BY created_at DESC",
                               (kind, since)).fetchall()
        return [_work(row) for row in rows]

    def running_count(self, *, calls: bool = False) -> int:
        """Workstreams holding a slot; ``calls``: a call's jobs at work too."""
        if not self.path.is_file():
            return 0
        with self._db(write=False) as con:
            row = con.execute(f"SELECT COUNT(*) AS n FROM work WHERE {_AT_WORK if calls else _HOLDS}").fetchone()
        return int(row["n"])

    def slots(self) -> dict[str, str]:
        """The workstreams that hold a slot, and what each does in it: working, waiting (it goes on by itself: a job, an
        answer or its agents), needs_you, or unclear, when its records can't tell."""
        out: dict[str, str] = {}
        if not self.path.is_file():
            return out
        with self._db(write=False) as con:
            for ref, status, kept, held in con.execute(
                    "SELECT ref, status, (SELECT value FROM meta WHERE key = 'assignment:v1:' || work.ref), "
                    f"(SELECT value FROM meta WHERE key = 'held:' || work.ref) FROM work WHERE {_HOLDS} ORDER BY created_at"):
                try:
                    assignment = json.loads(kept) if kept else {}
                    state = assignment.get("state") or ""
                    jobs = any(not (job.get("seen") or job.get("refused")) for job in (assignment.get("jobs") or {}).values())
                except (ValueError, AttributeError):
                    state, jobs = "", False
                if status == "needs_you":
                    out[ref] = "needs_you"
                elif status in ("starting", "running"):
                    # ``held``: its turn ended and it waits for its agents or a job (work_tool._keep_held).
                    out[ref] = "waiting" if state in ("waiting", "recovering") or held else "working"
                else:
                    out[ref] = "waiting" if jobs else "unclear"
        return out

    def capacity(self, slots: Optional[dict[str, str]] = None) -> dict[str, int]:
        """How much more this bot can take, by the count a start is refused by: ``free`` is how many it could start now.
        ``working``, ``waiting``, ``needs_you`` and ``unclear`` add up to ``held``. ``slots``: those just read."""
        limit = self.max_running()
        doing = list((self.slots() if slots is None else slots).values())
        return {"limit": limit, "held": len(doing), "free": max(0, limit - len(doing)),
                **{one: doing.count(one) for one in ("working", "waiting", "needs_you", "unclear")}}

    def reopen(self, ref: str, *, running_limit: int, if_open: bool = False, back: bool = False, nudge: bool = False) -> bool:
        """An idle workstream back to running, if the bot has a slot for it,
        counted in the same transaction (as ``add`` does). ``if_open``: not
        one that's been closed (a send reopens it; recovery doesn't).
        ``back`` and ``nudge``: as in ``_room``."""
        with self._db() as con:
            # A call's job holds no slot, so the limit never keeps it waiting.
            mine = con.execute(f"SELECT {_FROM_CALL} FROM work WHERE ref = ?", (ref,)).fetchone()
            if not (mine and mine[0]) and not _room(con, running_limit, ref, back=back, nudge=nudge):
                return False
            changed = con.execute("UPDATE work SET status = 'running', closed_at = 0, resolved_by = '', error = '', "
                                  "updated_at = ? "
                                  "WHERE ref = ?" + (" AND closed_at = 0" if if_open else ""),
                                  (time.time(), ref)).rowcount
        return bool(changed)

    def update(self, ref: str, *, only_if: Optional[tuple[str, ...]] = None,
               outbox: Optional[tuple[str, str, str, str]] = None, **fields: Any) -> Optional[Work]:
        """Sets fields on a row and stamps it changed (unless only ``seen_at``
        or ``progress`` moves). Unknown fields raise. With ``only_if``, only while the row's
        status is one of those (a turn's end may have settled it meanwhile).
        ``outbox`` (id, kind, target, text) is what someone has to hear of
        the change: kept in the same write, so no restart falls between the
        two (notifier issue 2107). A bot's line names no row, as its others do.
        The row as written, or None when nothing was (no row, or not in
        those states)."""
        allowed = {"session_id", "status", "last_result", "error", "title", "goal", "cwd", "repo", "seen_at",
                   "closed_at", "turn_at", "pinned_at", "resolved_by", "reopened_at", "left_alone_at", "host",
                   *_JSON_FIELDS}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown fields {sorted(unknown)}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"unknown status {fields['status']}")
        if "last_result" in fields:
            fields["last_result"] = _clip(fields["last_result"], kept_chars(self.home))
        if "title" in fields:
            fields["title"] = _clip(fields["title"], TITLE_CHARS)
        values = {key: (json.dumps(value) if key in _JSON_FIELDS else value) for key, value in fields.items()}
        # Seen marks, a worker's checklist and the user's pin aren't changes
        # the coordinator's "new since your last turn" is about, nor is which process runs it.
        if set(fields) - {"seen_at", "progress", "turn_at", "pinned_at", "left_alone_at", "host"}:
            values["updated_at"] = time.time()
        if not values:
            return self.get(ref)
        with self._db() as con:
            where, args = "ref = ?", [ref]
            if only_if is not None:
                where += f" AND status IN ({', '.join('?' for _ in only_if)})"
                args.extend(only_if)
            changed = con.execute(f"UPDATE work SET {', '.join(f'{key} = ?' for key in values)} WHERE {where}",
                                  (*values.values(), *args)).rowcount
            if changed and outbox is not None:
                item, kind, target, text = outbox
                con.execute("INSERT INTO outbox (id, ref, kind, target, text, created_at, host) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (item, ref if kind == ANSWER_DUE else "", kind, target, text, time.time(), host_stamp()))
            row = con.execute("SELECT * FROM work WHERE ref = ?", (ref,)).fetchone() if changed else None
        return _work(row) if row else None

    def mark_seen(self, refs: list[str]) -> None:
        if not refs or not self.path.is_file():
            return
        now = time.time()
        with self._db() as con:
            con.executemany("UPDATE work SET seen_at = ? WHERE ref = ?", [(now, ref) for ref in refs])

    def interrupt_running(self, live_session_ids: set[str], *, before: Optional[float] = None,
                          hosted_elsewhere: Optional[Callable[[str], bool]] = None,
                          host_gone: Optional[Callable[[str], bool]] = None) -> list[str]:
        """Rows that say they're running on a session this process doesn't
        have live: a restart stopped them. Marked interrupted (never
        continued here: that's the restart sweep's call), their refs back.
        With ``before``, only rows made before then (when the live set was
        read), so a start made since isn't caught. With ``hosted_elsewhere``,
        a row whose ``host`` it says is another live process is left alone:
        that process runs it, and no restart stopped it (notifier#744). With
        ``host_gone``, a row whose process has ended was stopped even if its
        chat is open here: Hermes opens local chats again as it starts, and
        an app does by showing one, with no turn running in either."""
        if not self.path.is_file():
            return []
        with self._db() as con:
            rows = con.execute("SELECT ref, session_id, host FROM work WHERE kind = 'workstream' AND closed_at = 0 "
                               "AND status IN ('starting', 'running', 'needs_you') AND created_at < ?",
                               (before if before is not None else float("inf"),)).fetchall()
            stopped = [row["ref"] for row in rows
                       if (row["session_id"] not in live_session_ids
                           or (host_gone is not None and host_gone(row["host"])))
                       and not (hosted_elsewhere is not None and hosted_elsewhere(row["host"]))]
            now = time.time()
            con.executemany("UPDATE work SET status = 'interrupted', updated_at = ? WHERE ref = ?",
                            [(now, ref) for ref in stopped])
        return stopped

    # The step journal

    def step_started(self, ref: str, session_id: str, tool: str, *, turn_id: str = "", tool_call_id: str = "",
                     summary: str = "") -> int:
        with self._db() as con:
            cursor = con.execute(
                "INSERT INTO steps (ref, session_id, turn_id, tool_call_id, tool, summary, started_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ref, session_id, turn_id, tool_call_id, tool, _clip(summary, STEP_SUMMARY_CHARS), time.time()))
            return int(cursor.lastrowid)

    def step_ended(self, ref: str, *, tool: str, tool_call_id: str = "", outcome: str = "ok", prefix: str = "", strict: bool = False) -> bool:
        """Closes the step: by its call id, else the oldest open step of that
        tool (or, with a prefix, journaled under a name that starts with it).
        False when no open step matched."""
        with self._db() as con:
            row = None
            if tool_call_id:
                row = con.execute("SELECT id FROM steps WHERE ref = ? AND tool_call_id = ? AND ended_at = 0 "
                                  "ORDER BY id LIMIT 1", (ref, tool_call_id)).fetchone()
            if strict:
                from . import work_runtime
                assignment = work_runtime.get(con, ref)
                strict = bool(assignment and assignment['state']=='working')
            if strict:
                if not tool_call_id or not row or tool_call_id.startswith('cell-child:'):
                    return False
                actual = con.execute('SELECT tool FROM steps WHERE id=?', (row['id'],)).fetchone()[0]
                if actual != tool and not (prefix and actual.startswith(prefix)):
                    return False
            if row is None and prefix:
                row = con.execute("SELECT id FROM steps WHERE ref = ? AND substr(tool, 1, ?) = ? AND ended_at = 0 "
                                  "ORDER BY id LIMIT 1", (ref, len(prefix), prefix)).fetchone()
            if row is None:
                row = con.execute("SELECT id FROM steps WHERE ref = ? AND tool = ? AND ended_at = 0 "
                                  "ORDER BY id LIMIT 1", (ref, tool)).fetchone()
            if row is None:
                return False
            con.execute("UPDATE steps SET ended_at = ?, outcome = ? WHERE id = ?", (time.time(), outcome, row["id"]))
        return True

    def close_open_steps(self, ref: str, outcome: str) -> int:
        """Closes every step of the row still open (a restart cut them off)."""
        if not self.path.is_file():
            return 0
        with self._db() as con:
            return con.execute("UPDATE steps SET ended_at = ?, outcome = ? WHERE ref = ? AND ended_at = 0",
                               (time.time(), outcome, ref)).rowcount

    def steps(self, ref: str, *, open_only: bool = False, limit: int = 50) -> list[dict]:
        if not self.path.is_file():
            return []
        query = "SELECT * FROM steps WHERE ref = ?" + (" AND ended_at = 0" if open_only else "")
        with self._db(write=False) as con:
            rows = con.execute(query + " ORDER BY id DESC LIMIT ?", (ref, limit)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def unsettled_steps(self, ref: str, since: float) -> list[dict]:
        """Every step since then that's still open or timed out, however
        many steps came after it."""
        if not self.path.is_file():
            return []
        with self._db(write=False) as con:
            rows = con.execute("SELECT * FROM steps WHERE ref = ? AND started_at >= ? AND "
                               "(ended_at = 0 OR outcome = 'timed_out') ORDER BY id", (ref, since)).fetchall()
        return [dict(row) for row in rows]

    # The outbox

    def outbox_add(self, ref: str, kind: str, target: str, text: str, own: bool = False, *, item: str = "",
                   wake_answer_chars: Optional[int] = None, due: str = "") -> str:
        """Written before Hermes is asked, so a send a restart cut off can be
        found and checked against the target's transcript. ``own``: sent
        from a turn the Bot Chat started itself. Its ``host`` is the process
        writing it, which settles it while it runs (notifier#744). ``due``:
        the ANSWER_DUE row this delivers, settled in the same write; "" (and
        nothing written) when someone else delivered it."""
        item = item or f"out-{uuid.uuid4().hex[:16]}"
        with self._db() as con:
            if due and not con.execute("UPDATE outbox SET outcome = 'handed' WHERE id = ? AND kind = ? AND outcome = ''",
                                       (due, ANSWER_DUE)).rowcount:
                return ""
            con.execute("INSERT INTO outbox (id, ref, kind, target, text, created_at, own, host, wake_answer_chars) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (item, ref, kind, target, text, time.time(), 1 if own else 0, host_stamp(), wake_answer_chars))
        return item

    @staticmethod
    def _answer_revision(con, item: str, ask_ref: str, chat: str, line: str) -> dict:
        # Bind the immutable transport to the *current* ask and owner generation.
        # This is a receipt for data, not an answer to a user's proposal.
        answer = con.execute("SELECT * FROM outbox WHERE id=? AND kind='answer'", (item,)).fetchone()
        ask = con.execute("SELECT * FROM work WHERE ref=? AND kind='ask_out'", (ask_ref,)).fetchone()
        if not answer or not ask or not ask["ask_id"] or ask["status"] != "done" or ask["closed_at"]:
            return {}
        owner = con.execute("SELECT * FROM work WHERE ref=? AND kind='workstream'", (answer["ref"],)).fetchone()
        target = json.loads(ask["reply_to"])
        if (not owner or not chat or owner["coordinator"] != chat or ask["coordinator"] != chat
                or owner["closed_at"] or owner["session_id"] != answer["target"] or target.get("to") != "work"
                or target.get("ref") != owner["ref"] or not answer["text"].endswith(f"[delivery:{item}]")):
            return {}
        if json.loads(ask['requested_by']) not in ({'by': by, 'work': owner['ref']} for by in ('worker','coordinator')):
            return {}
        material = [ask["ask_id"], ask["updated_at"], ask["last_result"], ask["executor"], ask["reply_to"],
                    owner["created_at"], owner["reopened_at"], owner["session_id"], owner["ref"], chat,
                    answer["created_at"], answer["text"], line]
        return {"v": 1, "ask": ask_ref, "ask_id": ask["ask_id"], "worker": owner["ref"], "item": item,
                "revision": hashlib.sha256(json.dumps(material).encode()).hexdigest()}

    def queued_answer(self, item: str, ask: Work, owner: Work, chat: str, line: str) -> str:
        """Commit broker acceptance, queue notice and causal edge together."""
        notice = "queued-" + item
        with self._db() as con:
            now = time.time()
            proof = self._answer_revision(con, item, ask.ref, chat, line)
            if (not proof or proof["ask_id"] != ask.ask_id or proof["worker"] != owner.ref
                    or not con.execute("SELECT 1 FROM work WHERE ref=? AND updated_at=? AND last_result=?",
                                       (ask.ref, ask.updated_at, ask.last_result)).fetchone()
                    or not con.execute("SELECT 1 FROM work WHERE ref=? AND session_id=? AND created_at=? "
                                       "AND reopened_at=?", (owner.ref, owner.session_id, owner.created_at,
                                                             owner.reopened_at)).fetchone()):
                return ""
            if not con.execute("UPDATE outbox SET outcome='queued', accepted_at=? WHERE id=? AND outcome=''",
                               (now, item)).rowcount:
                return ""
            con.execute("INSERT INTO outbox (id,ref,kind,target,text,created_at,host) VALUES (?,'','line',?,?,?,?)",
                        (notice, chat, line, now, host_stamp()))
            con.execute("INSERT INTO events(ref,kind,who,source,detail,at,key) "
                        "VALUES (?,'answer_queued','plugin',?,?,?,?)",
                        (owner.ref, notice, json.dumps(proof), now, 'queued:' + item))
        return notice

    def answer_pair(self, item: str) -> Optional[dict]:
        rows = self._read("SELECT a.target, a.text, a.created_at, n.target AS chat, n.text AS line FROM outbox a "
                          "JOIN outbox n ON n.id='queued-' || a.id AND n.kind='line' "
                          "WHERE a.id=? AND a.kind='answer' AND a.outcome='queued'", (item,))
        return rows[0] if rows else None

    def acknowledge_answer(self, item: str, chat: str, line: str, message: int, *, retire: bool) -> bool:
        """A single, current owner transcript receipt. Never dispatch or change a decision."""
        notice = 'queued-' + item
        with self._db() as con:
            queued = con.execute("SELECT detail FROM events WHERE key=? AND kind='answer_queued' AND source=?",
                                 ('queued:' + item, notice)).fetchone()
            row = con.execute("SELECT * FROM outbox WHERE id=? AND kind='line' AND target=? AND text=?",
                              (notice, chat, line)).fetchone()
            if not queued or not row or (retire and row['outcome'] not in ('', 'redundant')):
                return False
            proof = json.loads(queued[0])
            if not proof or self._answer_revision(con, item, proof['ask'], chat, line) != proof:
                return False
            if retire:
                target = con.execute("SELECT * FROM work WHERE ref=? AND status='running' AND left_alone_at=0",
                                     (proof['worker'],)).fetchone()
                if not target:
                    return False
                owner = _work(target)
                if owner.repo:
                    # Only a transport receipt, not a PR verdict. Do not retire
                    # ordinary legacy queue notices or stale dependency edges.
                    from . import work_runtime, work_passive
                    if not work_runtime.enabled(self.home):return False
                    assignment=work_runtime.get(con,owner.ref)
                    ask=con.execute('SELECT * FROM work WHERE ref=?',(proof['ask'],)).fetchone()
                    edge=con.execute("SELECT detail FROM events WHERE key=? AND kind='dependency_bound' AND ref=?",
                                     ('edge:'+proof['ask_id'],owner.ref)).fetchone()
                    if (not assignment or assignment['state'] not in ('working','waiting','recovering')
                            or work_runtime.current(con,assignment)!=owner or not ask or not edge
                            or edge[0]!=work_passive.edge(_work(ask),owner)
                            or not work_runtime.same_task(self.home,assignment,owner)):
                        return False
                from . import work_worker_ask
                if (owner.error or owner.progress.get('ready') or owner.progress.get('screen')
                        or owner.ask_id or owner.reply_to != {'to': 'coordinator', 'session': chat}
                        or work_worker_ask.owner(owner) != {'by': 'user', 'via': chat}
                        or con.execute("SELECT 1 FROM proposals WHERE status='open'").fetchone()
                        or con.execute("SELECT 1 FROM events WHERE ref IN (?,?) AND kind IN "
                                       "('flag','assumes','user','failed','changed','found','sent') AND at>=?",
                                       (owner.ref, proof['ask'], owner.turn_at)).fetchone()):
                    return False
                # Only the directed ask -> worker edge is satisfied. Never
                # infer completion of a sibling edge or an unknown target.
                pending = con.execute("SELECT reply_to FROM work WHERE kind='ask_out' "
                                      "AND closed_at=0 AND status='waiting'")
                for other in pending:
                    link = json.loads(other[0])
                    if not ((link.get('to') == 'work' and link.get('ref') and link['ref'] != owner.ref)
                            or link == {'to':'coordinator','session':chat}):
                        return False
            if not con.execute("SELECT 1 FROM outbox WHERE id=? AND outcome='queued' AND accepted_at>0",
                               (item,)).fetchone():
                return False
            detail = json.dumps({**proof, 'message': message}, sort_keys=True)
            now = time.time()
            con.execute("INSERT OR IGNORE INTO events(ref,kind,who,source,detail,at,key) "
                        "VALUES (?,'answer_owner_received','plugin',?,?,?,?)",
                        (proof['worker'], item, detail, now, 'owner:' + item))
            if not con.execute("SELECT 1 FROM events WHERE key=? AND kind='answer_owner_received' "
                               "AND source=? AND detail=?", ('owner:' + item, item, detail)).fetchone():
                return False
            con.execute("UPDATE outbox SET delivered_at=? WHERE id=? AND delivered_at=0", (now, item))
            if retire:
                con.execute("UPDATE outbox SET outcome='redundant' WHERE id=? AND outcome=''", (notice,))
            return True

    def outbox_delivered(self, item: str) -> None:
        """The send showed in its target's saved messages."""
        with self._db() as con:
            con.execute("UPDATE outbox SET delivered_at = ? WHERE id = ? AND delivered_at = 0", (time.time(), item))

    def outbox_undelivered(self, ref: str, since: float) -> list[dict]:
        """The sends Hermes took that haven't shown in the workstream's
        saved messages yet."""
        return self._read("SELECT * FROM outbox WHERE ref = ? AND kind IN ('send', 'answer', 'user_send') AND "
                          "accepted_at > 0 AND delivered_at = 0 AND created_at >= ? ORDER BY created_at",
                          (ref, since))

    def outbox_states(self, ref: str) -> dict[str, dict]:
        """Each send to the workstream by its id: its outcome and when it
        was delivered."""
        rows = self._read("SELECT id, outcome, accepted_at, delivered_at FROM outbox WHERE ref = ? AND kind = 'send' "
                          "ORDER BY created_at DESC LIMIT 50", (ref,))
        return {row["id"]: row for row in rows}

    def outbox_states_of(self, ids: list[str]) -> dict[str, dict]:
        """The same for the sends with these ids, however many came since."""
        ids = [item for item in dict.fromkeys(ids) if item][:500]
        if not ids:
            return {}
        rows = self._read("SELECT id, outcome, accepted_at, delivered_at FROM outbox WHERE kind = 'send' AND id IN "
                          f"({', '.join('?' for _ in ids)})", tuple(ids))
        return {row["id"]: row for row in rows}

    def outbox_refs_of(self, ids: list[str], kind: str) -> list[str]:
        """The refs the rows with these ids and this kind were written for."""
        ids = [item for item in dict.fromkeys(ids) if item][:500]
        if not ids:
            return []
        rows = self._read(f"SELECT ref FROM outbox WHERE kind = ? AND ref != '' AND id IN "
                          f"({', '.join('?' for _ in ids)}) ORDER BY created_at", (kind, *ids))
        return [row["ref"] for row in rows]

    def outbox_texts_of(self, ids: list[str], kind: str) -> list[tuple[str, str]]:
        """(ref, text) of the rows with these ids and this kind."""
        ids = [item for item in dict.fromkeys(ids) if item][:500]
        if not ids:
            return []
        rows = self._read(f"SELECT ref, text FROM outbox WHERE kind = ? AND ref != '' AND id IN "
                          f"({', '.join('?' for _ in ids)}) ORDER BY created_at", (kind, *ids))
        return [(row["ref"], row["text"]) for row in rows]

    def outbox_count_since(self, kind: str, target: str, since: float) -> int:
        rows = self._read("SELECT COUNT(*) AS n FROM outbox WHERE kind = ? AND target = ? AND created_at >= ?",
                          (kind, target, since))
        return int(rows[0]["n"]) if rows else 0

    def check_auto_send(self, ref: str, *, target: Optional[str] = None, text: str = "",
                        replay: Optional[dict] = None) -> SendRefusal | str:
        """Check and reserve together before changing the plan or dispatching. Only accepted
        sends count; an outstanding reservation can block a racing send but never trigger an alert.
        Claim the alert before leaving the transaction, not after notification I/O.
        """
        with self._db() as con:
            now = time.time()
            row = con.execute("SELECT value FROM meta WHERE key='auto_send_limit'").fetchone()
            limit = _auto_send_limit(row[0] if row else None)
            # Recovery: retire just this still-pending snapshot before counting. Renew its
            # slot at today's send time only on admission. Another recovering process
            # holding the same snapshot cannot claim the delivery again.
            if replay and not con.execute(
                    "UPDATE outbox SET outcome='refused' WHERE id=? AND ref=? AND own=1 AND kind='send' "
                    "AND created_at=? AND host=? AND accepted_at=0 AND outcome=''",
                    (replay["id"], ref, replay["created_at"], replay["host"])).rowcount:
                return ""
            rows = con.execute("SELECT created_at, accepted_at FROM outbox WHERE ref=? AND kind='send' "
                               "AND own=1 AND created_at>? AND (accepted_at>0 OR outcome='') "
                               "ORDER BY created_at DESC", (ref, now - 3600)).fetchall()
            accepted = [r[0] for r in rows if r[1] > 0]
            if len(accepted) >= limit:
                # After lowering the cap several sends may need to expire, not just the oldest.
                retry = max(1, math.ceil(accepted[limit - 1] + 3600 - now))
                key = "auto_send_alert:" + ref
                last = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                if last and float(last[0]) > now - 3600:
                    return SendRefusal(len(accepted), retry)
                con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, str(now)))
                return SendRefusal(len(accepted), retry, now)
            if len(rows) >= limit:
                return SendRefusal(len(accepted), 0)
            if replay:
                con.execute("UPDATE outbox SET outcome='', created_at=?, host=? WHERE id=?",
                            (now, host_stamp(), replay["id"]))
                return replay["id"]
            if target is None:
                return ""
            item = f"out-{uuid.uuid4().hex[:16]}"
            con.execute("INSERT INTO outbox (id, ref, kind, target, text, created_at, own, host) "
                        "VALUES (?, ?, 'send', ?, ?, ?, 1, ?)", (item, ref, target, text, now, host_stamp()))
            return item

    def _read(self, query: str, args: tuple = ()) -> list[dict]:
        """A read that finds nothing in a registry written before its table
        or column was added (the next write adds them)."""
        if not self.path.is_file():
            return []
        try:
            with self._db(write=False) as con:
                return [dict(row) for row in con.execute(query, args).fetchall()]
        except sqlite3.OperationalError:
            return []

    # The ledger (work_coord)

    @staticmethod
    def _watch_limit(con: sqlite3.Connection, key: str) -> int:
        row = con.execute("SELECT value FROM meta WHERE key = 'watch_budget'").fetchone()
        return _watch_budget(row[0] if row else None)[key]

    def reserve_watch_read(self, source: str) -> Optional[int]:
        """Charge before calling the model. BEGIN IMMEDIATE serializes the last
        slot across gateways without holding a lock during the model call.
        Timeouts and crashes count too: the provider may have billed them."""
        with self._db() as con:
            now = time.time()
            used = con.execute("SELECT COUNT(*) FROM events WHERE kind = 'watch' AND at >= ?",
                               (now - 3600,)).fetchone()[0]
            if used >= self._watch_limit(con, "reads"):
                return None
            return con.execute("INSERT INTO events (ref, kind, who, source, at) VALUES ('', 'watch', 'watch', ?, ?)",
                               (source, now)).lastrowid

    def finish_watch_read(self, row: int, tokens: int, flagged: bool) -> None:
        with self._db() as con:
            con.execute("UPDATE events SET detail = ? WHERE id = ? AND kind = 'watch'",
                        (json.dumps({"tokens": tokens, "flag": flagged}), row))

    def keep_watch_flag(self, ref: str, why: str, source: str, key: str, others: list, upto: int) -> Optional[bool]:
        """None for a duplicate. Decide at insert time, not before the model
        answers: another reader or a budget edit can intervene."""
        with self._db() as con:
            if con.execute("SELECT 1 FROM events WHERE key = ?", (key,)).fetchone():
                return None
            now = time.time()
            limit = self._watch_limit(con, "wakeups")
            rows = con.execute("SELECT detail FROM events WHERE kind = 'flag' AND at >= ?", (now - 3600,))
            used = 0
            for row in rows:
                try:
                    used += bool(json.loads(row[0]).get("woke"))
                except (ValueError, AttributeError, RecursionError):
                    used += 1  # a damaged record cannot free a slot
            woke = used < limit
            detail = json.dumps({"with": others, "woke": woke, "upto": upto, "limit": limit})
            con.execute("INSERT INTO events (ref, kind, who, source, text, detail, at, key) "
                        "VALUES (?, 'flag', 'watch', ?, ?, ?, ?, ?)", (ref, source, _clip(why, EVENT_CHARS), detail, now, key))
            return woke

    def event_add(self, ref: str, kind: str, who: str, text: str, *, source: str = "", key: str = "",
                  detail: str = "", at: Optional[float] = None, transaction=None) -> bool:
        """One thing that happened in a workstream: what (``kind``), who
        said it (worker, user, coordinator or plugin) and where it was read
        from (``source``: a session, a saved message, an outbox row).
        ``key`` names it, so the same thing read twice is kept once: False
        then. Rows older than EVENTS_KEEP_S go as new ones come."""
        now = time.time()
        with (self._db() if transaction is None else nullcontext(transaction)) as con:
            if key and con.execute("SELECT 1 FROM events WHERE key = ?", (key,)).fetchone():
                return False
            con.execute("INSERT INTO events (ref, kind, who, source, text, detail, at, key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (ref, kind, who, source, _clip(text, EVENT_CHARS), _clip(detail, STEP_SUMMARY_CHARS),
                         now if at is None else at, key))
            con.execute("DELETE FROM events WHERE at < ?", (now - EVENTS_KEEP_S,))
        return True

    def event_by_key(self, key: str) -> Optional[dict]:
        """The event named ``key`` (event_add's), if it's kept."""
        rows = self._read("SELECT * FROM events WHERE key = ? LIMIT 1", (key,)) if key else []
        return rows[0] if rows else None

    def events(self, ref: str, *, since: float = 0.0, kinds: Optional[tuple[str, ...]] = None,
               limit: int = 50) -> list[dict]:
        """A workstream's newest events, oldest first."""
        where, args = "ref = ? AND at >= ?", [ref, since]
        if kinds:
            where += f" AND kind IN ({', '.join('?' for _ in kinds)})"
            args.extend(kinds)
        rows = self._read(f"SELECT * FROM events WHERE {where} ORDER BY id DESC LIMIT ?", (*args, limit))
        return list(reversed(rows))

    def ledger(self, *, after_id: int = 0, since: float = 0.0, kinds: Optional[tuple[str, ...]] = None,
               limit: int = 50, oldest: bool = False) -> list[dict]:
        """The newest events of every workstream of the bot (with ``oldest``
        the first of them, for a reader working through them), oldest first:
        those after an event (``after_id``) or a time (``since``)."""
        where, args = "id > ? AND at >= ?", [after_id, since]
        if kinds:
            where += f" AND kind IN ({', '.join('?' for _ in kinds)})"
            args.extend(kinds)
        order = "ASC" if oldest else "DESC"
        rows = self._read(f"SELECT * FROM events WHERE {where} ORDER BY id {order} LIMIT ?", (*args, limit))
        return rows if oldest else list(reversed(rows))

    def sends_since(self, since: float, *, kind: str = "send") -> list[dict]:
        """The outbox rows of one kind written since then, oldest first."""
        return self._read("SELECT * FROM outbox WHERE kind = ? AND created_at >= ? ORDER BY created_at", (kind, since))

    # What the Bot Chat asked the user (work_propose)

    def proposal_add(self, refs: Any, text: str, new: str = "", *, chat: str = "",
                     choices: Optional[list[str]] = None, recommended: str = "", going_ahead: bool = False,
                     source: str = "", source_id: str = "") -> str:
        """A question the Bot Chat asked the user, about the workstreams in
        ``refs`` (one ref, or a list; the first is ``ref``), or one another
        chat asked (``chat``, its session). ``choices`` are its options
        (none: a yes or no), ``recommended`` the one the bot would pick,
        and ``going_ahead`` that it does so until the user answers."""
        refs = [refs] if isinstance(refs, str) else list(refs or ())
        with self._db() as con:
            row = con.execute("SELECT value FROM meta WHERE key = 'next_P'").fetchone()
            number = int(row["value"]) if row else 1
            con.execute("INSERT INTO meta (key, value) VALUES ('next_P', ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                        (str(number + 1), str(number + 1)))
            con.execute("INSERT INTO proposals (id, ref, also, text, new, created_at, chat, choices, recommended, "
                        "going_ahead, source, source_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (f"P{number}", refs[0] if refs else "", " ".join(refs[1:]), text, new, time.time(), chat,
                         json.dumps(list(choices or [])), recommended, int(bool(going_ahead)), source, source_id))
        return f"P{number}"

    def proposal_reword(self, item: str, refs: list[str], text: str, new: Optional[str] = None, *,
                        choices: list[str], recommended: str = "",
                        going_ahead: bool = False) -> Optional[dict]:
        """An open question asked again with new wording (and evidence),
        about ``refs`` (the caller adds them to the ones it had), keeping
        its workstreams when none are given and its ``new`` when that is
        None ("" clears it); None when it isn't open. Its choices,
        recommended one and going ahead are as given (the caller passes the
        ones it had to keep them)."""
        with self._db() as con:
            changed = con.execute("UPDATE proposals SET ref = CASE WHEN ? THEN ? ELSE ref END, "
                                  "also = CASE WHEN ? THEN ? ELSE also END, text = ?, "
                                  "new = CASE WHEN ? THEN ? ELSE new END, "
                                  "choices = ?, recommended = ?, going_ahead = ? "
                                  "WHERE id = ? AND status = 'open'",
                                  (bool(refs), refs[0] if refs else "", bool(refs), " ".join(refs[1:]), text,
                                   new is not None, new or "",
                                   json.dumps(choices or [], ensure_ascii=False), recommended or "",
                                   1 if going_ahead else 0, item)).rowcount
            row = con.execute("SELECT * FROM proposals WHERE id = ?", (item,)).fetchone() if changed else None
        return dict(row) if row else None

    def proposal(self, item: str) -> Optional[dict]:
        """One question by its id, answered or not."""
        if not self.path.is_file():
            return None
        rows = self._read("SELECT * FROM proposals WHERE id = ?", (item,))
        return rows[0] if rows else None

    def proposal_about(self, refs: list[str], *, status: str, since: float = 0.0,
                       besides: str = "") -> Optional[dict]:
        """The newest question in ``status`` about any of ``refs``, other than
        ``besides``: open ones whenever asked, answered ones answered since
        then."""
        if not refs or not self.path.is_file():
            return None
        rows = self._read("SELECT * FROM proposals WHERE status = ? AND (status = 'open' OR answered_at >= ?) "
                          "AND id != ? ORDER BY created_at DESC", (status, since, besides))
        wanted = set(refs)
        return next((row for row in rows if wanted & set(proposal_refs(row))), None)

    def proposal_answer(self, item: str, status: str, answer: str = "", *, target: str = "",
                        line: Optional[Callable[[dict], str]] = None) -> Optional[dict]:
        """The user's answer to an open proposal; None when it isn't open.
        With ``target`` and ``line`` (the answer's line for that Bot Chat's
        next work update), the line is in the outbox in the same write, as
        ``outbox`` on the row: an answer a restart catches before its update
        is queued still goes out (``line_answer``)."""
        if status not in ("approved", "declined", "answered", "dismissed"):
            raise ValueError(f"unknown answer {status}")
        with self._db() as con:
            changed = con.execute("UPDATE proposals SET status = ?, answer = ?, answered_at = ? WHERE id = ? AND "
                                  "status = 'open'", (status, answer, time.time(), item)).rowcount
            row = con.execute("SELECT * FROM proposals WHERE id = ?", (item,)).fetchone() if changed else None
            done = dict(row) if row else None
            if done is not None and target and line is not None:
                done["outbox"] = f"out-{uuid.uuid4().hex[:16]}"
                done["line"] = line(done)
                con.execute("INSERT INTO outbox (id, ref, kind, target, text, created_at, own, host) "
                            "VALUES (?, '', 'line_answer', ?, ?, ?, 0, ?)",
                            (done["outbox"], target, done["line"], time.time(), host_stamp()))
        return done

    def proposals(self, *, since: float = 0.0, limit: int = 20, chat: Optional[str] = None) -> list[dict]:
        """The open ones, and those the user answered since then, oldest
        first; only one chat's when ``chat`` is given ("" the Bot Chat's)."""
        where = "" if chat is None else " AND COALESCE(chat, '') = ?"
        rows = self._read("SELECT * FROM proposals WHERE (status = 'open' OR (status != 'withdrawn' AND "
                          f"answered_at >= ?)){where} ORDER BY status = 'open' DESC, created_at DESC LIMIT ?",
                          (since, *(() if chat is None else (chat,)), limit))
        return sorted(rows, key=lambda row: row["created_at"])

    def proposals_answered(self, *, since: float = 0.0, limit: int = 20, refused_in: str | None = None) -> list[dict]:
        """The ``limit`` the user answered most recently since then (not
        withdrawn ones), oldest asked first: one asked long ago and
        answered last is among them. ``refused_in`` keeps only the ones
        they declined or dismissed in that chat, so other answers don't use
        up the limit."""
        where, args = "status NOT IN ('open', 'withdrawn')", [since]
        if refused_in is not None:
            where, args = "status IN ('declined', 'dismissed') AND COALESCE(chat, '') = ?", [since, refused_in]
        rows = self._read(f"SELECT * FROM proposals WHERE answered_at >= ? AND {where} "
                          "ORDER BY answered_at DESC LIMIT ?", (*args, limit))
        return sorted(rows, key=lambda row: row["created_at"])

    def proposals_open(self) -> list[dict]:
        """Every question still waiting on the user, oldest first."""
        if not self.path.is_file():
            return []
        return self._read("SELECT * FROM proposals WHERE status = 'open' ORDER BY created_at")

    def proposals_withdraw(self, items: list[str]) -> None:
        """Open questions that need no answer any more (their work was
        resolved): off the lists, and never the user's yes or no."""
        with self._db() as con:
            con.executemany("UPDATE proposals SET status = 'withdrawn', answered_at = ? WHERE id = ? AND "
                            "status = 'open'", [(time.time(), item) for item in items])

    # Requests from a call's chat for the Bot Chat's coordinator (issue 1785)

    def request_add(self, kind: str, *, coordinator: str, chat: str, receipt: str, data: Optional[dict] = None,
                    words: str = "", note: str = "", ref: str = "", call_id: str = "",
                    submission_id: str = "") -> Optional[dict]:
        """A request a call's side chat passes to the Bot Chat's coordinator,
        under the next RQ ref: what the call's chat was told (``receipt``),
        its state (the same until the coordinator's tool call records what it
        did, "done"), what it asks (``data``), the user's words it quotes, and
        the gateway submission id its delivery retries reuse, so it runs once.
        None for a kind or receipt this store doesn't keep."""
        if kind not in REQUEST_KINDS or receipt not in REQUEST_RECEIPTS:
            return None
        now = time.time()
        with self._db() as con:
            row = con.execute("SELECT value FROM meta WHERE key = 'next_RQ'").fetchone()
            number = int(row["value"]) if row else 1
            con.execute("INSERT INTO meta (key, value) VALUES ('next_RQ', ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                        (str(number + 1), str(number + 1)))
            req_id = f"RQ{number}"
            con.execute(
                "INSERT INTO requests (id, kind, receipt, status, coordinator, chat, call_id, ref, data, words, note, "
                "submission_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (req_id, kind, receipt, receipt, coordinator, chat, call_id, ref, json.dumps(data or {}),
                 _clip(words, 2000), _clip(note, 500), submission_id, now, now))
        return self.request_get(req_id)

    def request_get(self, req_id: Any) -> Optional[dict]:
        """The request an RQ ref names, else None."""
        if not isinstance(req_id, str):
            return None
        req_id = req_id.strip().upper()
        if not REQUEST_REF.match(req_id) or not self.path.is_file():
            return None
        rows = self._read("SELECT * FROM requests WHERE id = ?", (req_id,))
        return _request(rows[0]) if rows else None

    def request_update(self, req_id: str, *, unless_done: bool = False, **fields: Any) -> Optional[dict]:
        """Changes a request's state: the columns in _REQUEST_FIELDS, always
        its updated_at. None when nothing changed or a value isn't one this
        store keeps. ``unless_done``: leave a request the coordinator is
        acting on or already finished alone (its status and receipt stay)."""
        kept = {key: value for key, value in fields.items() if key in _REQUEST_FIELDS}
        if not kept:
            return self.request_get(req_id)
        if "status" in kept and kept["status"] not in REQUEST_STATES:
            raise ValueError(f"unknown request status {kept['status']}")
        if "receipt" in kept and kept["receipt"] not in REQUEST_RECEIPTS:
            raise ValueError(f"unknown request receipt {kept['receipt']}")
        if "data" in kept:
            kept["data"] = json.dumps(kept["data"] or {})
        kept["updated_at"] = time.time()
        columns = ", ".join(f"{key} = ?" for key in kept)
        guard = " AND status NOT IN ('done', 'doing')" if unless_done else ""
        with self._db() as con:
            con.execute(f"UPDATE requests SET {columns} WHERE id = ?{guard}", (*kept.values(), req_id))
        return self.request_get(req_id)

    def request_same(self, chat: str, kind: str, data: dict, since: float) -> Optional[dict]:
        """The call's chat's request for the same thing since then, still
        standing (not refused or needing the user's words): the one a repeated
        tool call after a lost answer gets back, so it passes on once."""
        wanted = json.dumps(data or {}, sort_keys=True)
        rows = self._read("SELECT * FROM requests WHERE chat = ? AND kind = ? AND created_at >= ? "
                          "AND status IN ('accepted', 'queued', 'doing', 'done') ORDER BY created_at DESC LIMIT 20",
                          (chat, kind, since))
        for row in rows:
            req = _request(row)
            if json.dumps(req["data"] or {}, sort_keys=True) == wanted:
                return req
        return None

    def requests_queued(self, coordinator: Optional[str] = None, *, since: float = 0.0) -> "list[dict]":
        """Requests kept for the coordinator that were never delivered: not
        the ones whose uncertain delivery is never resent blind, and not the
        ones a restart's sweep is too late for. Oldest first."""
        where, args = ["status = 'queued' AND uncertain = 0"], []
        if since:
            where.append("created_at >= ?")
            args.append(since)
        if coordinator is not None:
            where.append("coordinator = ?")
            args.append(coordinator)
        return [_request(row) for row in self._read(
            f"SELECT * FROM requests WHERE {' AND '.join(where)} ORDER BY created_at, id", tuple(args))]

    def requests(self, *, chat: Optional[str] = None, coordinator: Optional[str] = None,
                 since: float = 0.0, limit: int = 50) -> "list[dict]":
        """Requests newest last, optionally one chat's or one coordinator's
        and since then, at most ``limit``."""
        where, args = ["created_at >= ?"], [since]
        if chat is not None:
            where.append("chat = ?")
            args.append(chat)
        if coordinator is not None:
            where.append("coordinator = ?")
            args.append(coordinator)
        rows = self._read(f"SELECT * FROM requests WHERE {' AND '.join(where)} ORDER BY created_at DESC, id DESC "
                          "LIMIT ?", (*args, max(1, min(int(limit), 200))))
        return [_request(row) for row in reversed(rows)]

    # One-way handoffs to another bot's Bot Chat (W13 cross-bot handoff)

    def handoff_add(self, *, idem_key: str, origin_profile: str, origin_name: str, source_chat: str,
                    target_profile: str, target_name: str, target_chat: str, text: str = "",
                    attachment: str = "", status: str = "queued", submission_id: str = "") -> Optional[dict]:
        """Keeps a handoff under the next H ref: the selected text or
        attachment, where it came from and its Bot Chat, and the destination
        Bot Chat. ``idem_key`` is the caller's idempotency key (or the
        auto-derived one): a second add with the same key keeps the first.
        None for a status this store doesn't keep, or a key already used."""
        if status not in HANDOFF_STATES:
            return None
        now = time.time()
        with self._db() as con:
            row = con.execute("SELECT value FROM meta WHERE key = 'next_H'").fetchone()
            number = int(row["value"]) if row else 1
            ref_id = f"H{number}"
            try:
                con.execute(
                    "INSERT INTO handoffs (id, idem_key, origin_profile, origin_name, source_chat, target_profile, "
                    "target_name, target_chat, text, attachment, status, submission_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (ref_id, idem_key, origin_profile, origin_name, source_chat, target_profile, target_name,
                     target_chat, _clip(text, 4000), _clip(attachment, 1024), status, submission_id, now, now))
            except sqlite3.IntegrityError:
                return None
            con.execute("INSERT INTO meta (key, value) VALUES ('next_H', ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                        (str(number + 1), str(number + 1)))
        return self.handoff_get(ref_id)

    def handoff_get(self, ref_id: Any) -> Optional[dict]:
        """The handoff an H ref names, else None."""
        if not isinstance(ref_id, str):
            return None
        ref_id = ref_id.strip().upper()
        if not HANDOFF_REF.match(ref_id) or not self.path.is_file():
            return None
        rows = self._read("SELECT * FROM handoffs WHERE id = ?", (ref_id,))
        return dict(rows[0]) if rows else None

    def handoff_by_key(self, idem_key: Any) -> Optional[dict]:
        """The handoff kept for ``idem_key``, else None."""
        if not isinstance(idem_key, str) or not idem_key or not self.path.is_file():
            return None
        rows = self._read("SELECT * FROM handoffs WHERE idem_key = ?", (idem_key,))
        return dict(rows[0]) if rows else None

    def handoff_update(self, ref_id: str, *, only_if: Optional[tuple] = None, **fields: Any) -> Optional[dict]:
        """Changes a handoff's state: the columns in _HANDOFF_FIELDS, always
        its updated_at. Returns the row as stored afterward (even when
        ``only_if`` skipped the update because its status wasn't one of those,
        so a caller sees the acknowledgement that landed first)."""
        kept = {key: value for key, value in fields.items() if key in _HANDOFF_FIELDS}
        if not kept:
            return self.handoff_get(ref_id)
        if "status" in kept and kept["status"] not in HANDOFF_STATES:
            raise ValueError(f"unknown handoff status {kept['status']}")
        kept["updated_at"] = time.time()
        columns = ", ".join(f"{key} = ?" for key in kept)
        guard, extra = "", ()
        if only_if:
            guard = f" AND status IN ({', '.join('?' for _ in only_if)})"
            extra = tuple(only_if)
        with self._db() as con:
            con.execute(f"UPDATE handoffs SET {columns} WHERE id = ?{guard}", (*kept.values(), ref_id, *extra))
        return self.handoff_get(ref_id)

    def handoffs_queued(self, since: float = 0.0) -> "list[dict]":
        """Handoffs kept in the outbox that were never delivered (queued and
        not uncertain), oldest first."""
        where, args = ["status = 'queued' AND uncertain = 0"], []
        if since:
            where.append("created_at >= ?")
            args.append(since)
        return [dict(row) for row in self._read(
            f"SELECT * FROM handoffs WHERE {' AND '.join(where)} ORDER BY created_at, id", tuple(args))]

    def handoff_count_since(self, target_profile: str, since: float) -> int:
        """How many handoffs this bot sent to ``target_profile`` since then."""
        rows = self._read("SELECT COUNT(*) AS n FROM handoffs WHERE target_profile = ? AND created_at >= ?",
                          (target_profile, since))
        return int(rows[0]["n"]) if rows else 0

    def handoff_recent_auto(self, prefix: str, since: float) -> Optional[dict]:
        """The newest automatic handoff under ``prefix`` (content digest)
        created since ``since``: a repeat inside the window keeps it even
        across a clock-bucket boundary."""
        if not isinstance(prefix, str) or not prefix or not self.path.is_file():
            return None
        rows = self._read(
            "SELECT * FROM handoffs WHERE idem_key LIKE ? AND created_at >= ? ORDER BY created_at DESC LIMIT 1",
            (prefix + ":%", since))
        return dict(rows[0]) if rows else None

    def handoff_receipt_waiting(self, ref_id: str, status: str, waiting: bool = True) -> Optional[dict]:
        """Marks a source-chat receipt note as waiting to be written (or
        clears it once written), atomically, so a busy source chat doesn't
        lose it."""
        if status not in HANDOFF_STATES:
            raise ValueError(f"unknown handoff status {status}")
        now = time.time()
        with self._db() as con:
            if waiting:
                con.execute(
                    "UPDATE handoffs SET receipt_pending = CASE WHEN receipt_pending = '' THEN ? "
                    "WHEN instr(',' || receipt_pending || ',', ',' || ? || ',') > 0 THEN receipt_pending "
                    "ELSE receipt_pending || ',' || ? END, updated_at = ? WHERE id = ?",
                    (status, status, status, now, ref_id))
            else:
                con.execute(
                    "UPDATE handoffs SET receipt_pending = TRIM(REPLACE(',' || receipt_pending || ',', "
                    "',' || ? || ',', ','), ','), updated_at = ? WHERE id = ?",
                    (status, now, ref_id))
        return self.handoff_get(ref_id)

    def handoffs_receipt_pending(self) -> "list[dict]":
        """Handoffs whose source-chat receipt notes still need writing."""
        return [dict(row) for row in self._read(
            "SELECT * FROM handoffs WHERE receipt_pending != '' ORDER BY created_at, id")]

    def outbox_done(self, item: str, outcome: str) -> None:
        with self._db() as con:
            con.execute("UPDATE outbox SET accepted_at = ?, outcome = ? WHERE id = ?",
                        (time.time() if outcome in ("accepted", "queued") else 0.0, outcome, item))

    def answer_refused(self, item: str, ask_ref: str) -> str:
        """An answer its workstream couldn't take, due again in the same write, for the Bot Chat now (its target).
        The new ANSWER_DUE row."""
        due = f"due-{uuid.uuid4().hex[:16]}"
        with self._db() as con:
            con.execute("UPDATE outbox SET accepted_at = 0, outcome = 'refused' WHERE id = ?", (item,))
            con.execute("INSERT INTO outbox (id, ref, kind, target, text, created_at, host) VALUES (?, ?, ?, 'chat', '', ?, ?)",
                        (due, ask_ref, ANSWER_DUE, time.time(), host_stamp()))
        return due

    def outbox_drop(self, item: str) -> None:
        """Forgets a row that never went out and is tried again as a new one
        (a work update held for a busy Bot Chat's turn), so the retries
        leave no trail of refused copies."""
        with self._db() as con:
            con.execute("DELETE FROM outbox WHERE id = ? AND accepted_at = 0", (item,))

    def outbox_rows(self, ref: str, kind: str) -> list[dict]:
        if not self.path.is_file():
            return []
        with self._db(write=False) as con:
            rows = con.execute("SELECT * FROM outbox WHERE ref = ? AND kind = ? ORDER BY created_at",
                               (ref, kind)).fetchall()
        return [dict(row) for row in rows]

    def outbox_pending(self) -> list[dict]:
        """Rows nothing has been heard of yet: not taken, refused, lost or dropped."""
        if not self.path.is_file():
            return []
        with self._db(write=False) as con:
            rows = con.execute("SELECT * FROM outbox WHERE accepted_at = 0 AND outcome = '' ORDER BY created_at").fetchall()
        return [dict(row) for row in rows]


def host_stamp() -> str:
    """This Hermes process, as a workstream's or a pending send's host:
    "pid:start time", the start time (psutil's, as Hermes' own session
    leases pair it) telling a reused pid apart; "pid:" when it can't be read."""
    try:
        import psutil  # a Hermes dependency

        started = f"{float(psutil.Process(os.getpid()).create_time()):.3f}"
    except Exception:  # noqa: BLE001 — the pid alone still names the process
        started = ""
    return f"{os.getpid()}:{started}"


def _add_columns(con: sqlite3.Connection) -> None:
    """A registry from before a column was added gets it (a write opens the
    file this way first, so reads after any write see it)."""
    for table, added in (("work", _ADDED_COLUMNS), ("outbox", _ADDED_OUTBOX_COLUMNS),
                         ("proposals", _ADDED_PROPOSAL_COLUMNS), ("handoffs", _ADDED_HANDOFF_COLUMNS)):
        have = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for name, definition in added:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def proposal_choices(row: dict) -> list[str]:
    """A question's options, as it was asked; none for a yes or no."""
    try:
        choices = json.loads(row.get("choices") or "[]")
    except (TypeError, ValueError):
        return []
    return [str(choice) for choice in choices if isinstance(choice, str) and choice] if isinstance(choices, list) else []


def proposal_refs(row: dict) -> list[str]:
    """The workstreams a question is about, first one first."""
    return [ref for ref in [row.get("ref") or "", *str(row.get("also") or "").split()] if ref]


def normalize_ref(value: Any) -> str:
    """"w3", " W3 " -> "W3"; anything else -> ""."""
    if not isinstance(value, str):
        return ""
    text = value.strip().upper()
    return text if REF.match(text) else ""


def _request(row: dict) -> dict:
    """A requests row with its data read back as the object it was kept as."""
    data = dict(row)
    try:
        kept = json.loads(data.get("data") or "{}")
    except ValueError:
        kept = {}
    data["data"] = kept if isinstance(kept, dict) else {}
    return data


def _work(row: sqlite3.Row) -> Work:
    data = dict(row)
    for key in _JSON_FIELDS:
        try:
            value = json.loads(data.get(key) or "{}")
        except ValueError:
            value = {}
        data[key] = value if isinstance(value, dict) else {}
    return Work(**data)


def _clip(value: Any, limit: int) -> str:
    text = " ".join(value.split()) if isinstance(value, str) and limit <= TITLE_CHARS else (
        value.strip() if isinstance(value, str) else "")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
