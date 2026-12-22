"""How fast each reply was written, in tokens per second, for Conduit's
reply row ("Show reply speed", hermes-conduit's feature map: Reply speed).

Hermes' own figure (the ``avg_tps`` its desktop status bar shows) divides
the provider's output tokens by the whole time of the chat's last ten model
calls: the wait before the first token, prefill and the short tool-call steps
included, so it reads low and belongs to no one reply. This keeps a reply's
own: Hermes' ``post_api_request`` hook reports every model call of a turn
with the provider's token counts and its times, and each turn adds up its
calls here. A call is timed from its first streamed chunk to its end, the
model writing. A call with no streamed chunk, or one whose provider reports
reasoning tokens (hidden thinking can come before the first chunk, and its
tokens are counted), is timed from the request instead, so a speed can read
low but never higher than the model wrote.

Each turn also keeps who served its calls when Hermes names it: an
aggregator such as OpenRouter picks a provider per request and stamps it on
the response, and the hook passes it as the response's ``upstream_provider``
(Conduit's Show provider, beside the speed). A call with no token counts still
names its provider.

Each turn also keeps its prompt/cache counts and when its first token
arrived, for the Usage card's last-turn figures: ``input_tokens`` is the
prompt billed uncached, ``cache_read_tokens`` / ``cache_write_tokens`` what
the cache served / stored, and ``ttft_s`` the first call's wait for its first
chunk (None when the first call did not stream one). A call that gave no speed still
counts its tokens here when the provider reported them.

The dashboard's route (dashboard/api/session_usage.py) ties each turn to the
reply it ended on in state.db: the last assistant row with words written
between the turn's first call and its end (or the next turn's start).

State lives in the profile's ``conduit-reply-speeds.db``, the newest
MAX_TURNS turns of every chat together, the oldest dropped first. Failing
here only leaves a reply without a speed.

Standalone (no imports from the plugin package): the dashboard loads it from
its file, the plugin imports it.
"""

from __future__ import annotations

import math
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable

try:
    from . import sqlite_journal
except ImportError:  # this file loaded on its own, by path (dashboard, tests)
    import importlib.util as _util
    import sys as _sys

    _JOURNAL = "conduit_push_sqlite_journal"
    sqlite_journal = _sys.modules.get(_JOURNAL)
    if sqlite_journal is None:
        _spec = _util.spec_from_file_location(_JOURNAL, Path(__file__).with_name("sqlite_journal.py"))
        sqlite_journal = _util.module_from_spec(_spec)
        _sys.modules[_JOURNAL] = sqlite_journal
        try:
            _spec.loader.exec_module(sqlite_journal)
        except BaseException:
            _sys.modules.pop(_JOURNAL, None)
            raise

FILE_NAME = "conduit-reply-speeds.db"
# Thousands of chats' recent replies; the file stays a few MB.
MAX_TURNS = 20000
# Prune once every this many writes per store instead of scanning on every call.
PRUNE_EVERY = 200
MAX_ID_LENGTH = 200
# A provider's name as the response gives it ("DeepInfra"); longer is no name.
MAX_PROVIDER_LENGTH = 64
# The distinct providers one turn keeps, in the order they first served it.
MAX_PROVIDERS = 4
# Shorter than this a call's writing time is noise (a cached or empty answer).
MIN_SECONDS = 0.05
# A row is the turn's reply when written up to this long after its last call
# ended (Hermes saves a turn's rows as it finishes).
REPLY_GRACE_S = 120.0
_lock = threading.Lock()
# Per-(realpath, st_dev, st_ino) schema init cache -> SQLite PRAGMA schema_version.
_schema_ready: dict[tuple[str, int, int], int] = {}
_schema_lock = threading.Lock()
_write_counts: dict[str, int] = {}


def _file_identity(path: Path) -> tuple[str, int, int] | None:
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
        if st.st_ino == 0:
            return None
        return (real, st.st_dev, st.st_ino)
    except OSError:
        return None


def _number(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= MAX_ID_LENGTH else ""


def provider_name(value: Any) -> str:
    """The serving provider an aggregator named, "" when it named none."""
    if not isinstance(value, str):
        return ""
    name = " ".join(value.split())
    return name if 0 < len(name) <= MAX_PROVIDER_LENGTH and name.isprintable() else ""


def _providers(value: Any) -> list[str]:
    return [name for name in (value or "").split("\n") if name] if isinstance(value, str) else []


def _with_provider(kept: Any, name: str) -> str:
    names = _providers(kept)
    if name and name not in names and len(names) < MAX_PROVIDERS:
        names.append(name)
    return "\n".join(names)


def call_measure(started_at: Any, ended_at: Any, first_chunk_at: Any, usage: Any) -> tuple[int, float] | None:
    """(output tokens, seconds writing) for one model call, or None when it
    can't give a speed (no token count from the provider, no times)."""
    if not isinstance(usage, dict):
        return None
    tokens = _number(usage.get("output_tokens"))
    started, ended, first = _number(started_at), _number(ended_at), _number(first_chunk_at)
    if tokens is None or tokens < 1 or started is None or ended is None or ended <= started:
        return None
    reasoning = _number(usage.get("reasoning_tokens")) or 0
    begin = first if first is not None and started <= first < ended and reasoning <= 0 else started
    seconds = ended - begin
    if seconds < MIN_SECONDS:
        seconds = ended - started
    if seconds < MIN_SECONDS:
        return None
    return int(tokens), seconds


def call_context(started_at: Any, first_chunk_at: Any, usage: Any) -> tuple[int, int, int, float | None]:
    """(input, cache read, cache write, seconds to first chunk) for one call:
    what the provider reported, each 0 when it didn't. The wait is None when
    the call streamed no chunk Hermes timed."""
    if not isinstance(usage, dict):
        usage = {}
    started, first = _number(started_at), _number(first_chunk_at)
    wait = first - started if started is not None and first is not None and first >= started else None
    return (max(0, int(_number(usage.get("input_tokens")) or 0)),
            max(0, int(_number(usage.get("cache_read_tokens")) or 0)),
            max(0, int(_number(usage.get("cache_write_tokens")) or 0)),
            wait)


class ReplySpeedStore:
    def __init__(self, home: Any) -> None:
        self.path = Path(home) / FILE_NAME

    def add_call(self, session_id: Any, turn_id: Any, started_at: Any, ended_at: Any,
                 first_chunk_at: Any = None, usage: Any = None, provider: Any = None) -> bool:
        """Adds one model call to its turn; whether it counted. A call with no
        speed still counts when it names its serving provider."""
        session, turn = _text(session_id), _text(turn_id)
        measured = call_measure(started_at, ended_at, first_chunk_at, usage)
        name = provider_name(provider)
        started, ended = _number(started_at), _number(ended_at)
        prompt, cached, written, wait = call_context(started_at, first_chunk_at, usage)
        if not session or not turn or started is None or ended is None or ended < started:
            return False
        if wait is not None and wait > ended - started:
            wait = None
        counts = usage if isinstance(usage, dict) else {}
        reasoning = max(0, int(_number(counts.get("reasoning_tokens")) or 0))
        # A very short call can still have reported output. Keep it separate:
        # the speed numerator must only count calls in the timed denominator.
        untimed = 0 if measured else max(0, int(_number(counts.get("output_tokens")) or 0))
        if not (measured or name or prompt or cached or written or reasoning or untimed or wait is not None):
            return False
        tokens, seconds = measured if measured is not None else (0, 0.0)
        key = os.path.realpath(self.path)
        with _lock, closing(self._open()) as db:
            every = max(1, PRUNE_EVERY)
            count = _write_counts.get(key, 0) + 1
            prune = (count - 1) % every == 0
            db.execute("BEGIN IMMEDIATE")
            try:
                kept = db.execute("SELECT providers FROM turns WHERE session_id = ? AND turn_id = ?",
                                  (session, turn)).fetchone()
                providers = _with_provider(kept[0] if kept else "", name)
                first_chunk = started + wait if wait is not None else None
                db.execute(
                    "INSERT INTO turns (session_id, turn_id, started_at, ended_at, output_tokens, seconds, calls, "
                    "providers, input_tokens, cache_read_tokens, cache_write_tokens, first_chunk_at, "
                    "reasoning_tokens, untimed_output) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (session_id, turn_id) DO UPDATE SET "
                    "started_at = MIN(started_at, excluded.started_at), ended_at = MAX(ended_at, excluded.ended_at), "
                    "output_tokens = output_tokens + excluded.output_tokens, seconds = seconds + excluded.seconds, "
                    "calls = calls + 1, providers = excluded.providers, "
                    "input_tokens = input_tokens + excluded.input_tokens, "
                    "cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens, "
                    "cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens, "
                    "reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens, "
                    "untimed_output = untimed_output + excluded.untimed_output, "
                    "first_chunk_at = CASE WHEN excluded.started_at < started_at THEN excluded.first_chunk_at "
                    "ELSE first_chunk_at END",
                    (session, turn, started, ended, tokens, seconds, providers,
                     prompt, cached, written, first_chunk, reasoning, untimed))
                if prune:
                    # The turns that ended longest ago go, never by insertion order: a long turn still reporting
                    # calls keeps its row and its totals.
                    db.execute("DELETE FROM turns WHERE rowid IN (SELECT rowid FROM turns ORDER BY ended_at DESC "
                               "LIMIT -1 OFFSET ?)", (MAX_TURNS,))
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
            if len(_write_counts) >= 256 and key not in _write_counts:
                _write_counts.clear()
            _write_counts[key] = count % every
        return True

    def turns(self, session_ids: Iterable[Any]) -> list[dict[str, Any]]:
        """The kept turns of ``session_ids`` (a chat and its compactions'
        continuations), oldest first."""
        ids = [value for value in dict.fromkeys(_text(item) for item in session_ids) if value]
        if not ids or not self.path.exists():
            return []
        marks = ", ".join("?" for _ in ids)
        try:
            with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(turns)")}
                # A file from before providers were kept has no such column until its next write.
                providers = "providers" if "providers" in columns else "''"
                fields = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "first_chunk_at",
                          "reasoning_tokens", "untimed_output")
                context = ", ".join(key if key in columns else "NULL" if key == "first_chunk_at" else "0"
                                    for key in fields)
                rows = db.execute(
                    f"SELECT session_id, started_at, ended_at, output_tokens, seconds, calls, {providers}, {context} "
                    f"FROM turns WHERE session_id IN ({marks}) ORDER BY started_at", ids).fetchall()
        except sqlite3.Error:
            return []
        return [{"session_id": row[0], "started_at": row[1], "ended_at": row[2], "output_tokens": row[3],
                 "seconds": row[4], "calls": row[5], "providers": _providers(row[6]),
                 "input_tokens": row[7], "cache_read_tokens": row[8], "cache_write_tokens": row[9],
                 "first_chunk_at": row[10], "reasoning_tokens": row[11], "untimed_output": row[12]} for row in rows]

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        ident = _file_identity(self.path)
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("PRAGMA busy_timeout=5000")
            sqlite_journal.apply(db, self.path)
            ver = db.execute("PRAGMA schema_version").fetchone()[0]
            with _schema_lock:
                needs_init = ident is None or _schema_ready.get(ident) != ver
            if needs_init:
                db.execute("CREATE TABLE IF NOT EXISTS turns (session_id TEXT NOT NULL, turn_id TEXT NOT NULL, "
                           "started_at REAL NOT NULL, ended_at REAL NOT NULL, output_tokens INTEGER NOT NULL, "
                           "seconds REAL NOT NULL, calls INTEGER NOT NULL, providers TEXT NOT NULL DEFAULT '', "
                           "input_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0, "
                           "cache_write_tokens INTEGER NOT NULL DEFAULT 0, first_chunk_at REAL, "
                           "reasoning_tokens INTEGER NOT NULL DEFAULT 0, untimed_output INTEGER NOT NULL DEFAULT 0, "
                           "PRIMARY KEY (session_id, turn_id))")
                db.execute("CREATE INDEX IF NOT EXISTS turns_by_session ON turns (session_id, started_at)")
                # Who served each turn's calls, one name a line: a file from before they were kept gains the column.
                have = {row[1] for row in db.execute("PRAGMA table_info(turns)")}
                for name, kind in (("providers", "TEXT NOT NULL DEFAULT ''"),
                                   ("input_tokens", "INTEGER NOT NULL DEFAULT 0"),
                                   ("cache_read_tokens", "INTEGER NOT NULL DEFAULT 0"),
                                   ("cache_write_tokens", "INTEGER NOT NULL DEFAULT 0"),
                                   ("reasoning_tokens", "INTEGER NOT NULL DEFAULT 0"),
                                   ("untimed_output", "INTEGER NOT NULL DEFAULT 0"),
                                   ("first_chunk_at", "REAL")):
                    if name in have:
                        continue
                    try:
                        db.execute(f"ALTER TABLE turns ADD COLUMN {name} {kind}")
                    except sqlite3.OperationalError as exc:
                        # Another process (the gateway beside a CLI chat) added it first.
                        if "duplicate column" not in str(exc):
                            raise
                # The trim in add_call orders every kept turn by its end periodically.
                db.execute("CREATE INDEX IF NOT EXISTS turns_by_end ON turns (ended_at)")
                ident = _file_identity(self.path)
                if ident is not None:
                    ver = db.execute("PRAGMA schema_version").fetchone()[0]
                    with _schema_lock:
                        if len(_schema_ready) >= 256:
                            _schema_ready.clear()
                        _schema_ready[ident] = ver
        except BaseException:
            db.close()
            raise
        return db


def speed(turn: dict[str, Any]) -> float | None:
    seconds = _number(turn.get("seconds"))
    tokens = _number(turn.get("output_tokens"))
    if not seconds or seconds < MIN_SECONDS or not tokens:
        return None
    return round(tokens / seconds, 1)


def last_turn(turns: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest kept turn as the Usage card's last-turn figures, or None when
    no turn was kept. Output and writing seconds ride along under their
    reply-route names, so a client reads one shape for a turn. The output here
    counts every call of the turn, short and untimed ones included (what it
    used); ``replies`` counts only the timed ones its speed is made of."""
    if not turns:
        return None
    turn = max(turns, key=lambda item: float(item["started_at"]))
    first = _number(turn.get("first_chunk_at"))
    started = _number(turn.get("started_at"))
    ttft = first - started if first is not None and started is not None and first >= started else None
    return {"tokens_per_s": speed(turn), "ttft_s": ttft,
            "output_tokens": int(turn["output_tokens"]) + int(turn.get("untimed_output", 0)),
            "reasoning_tokens": int(turn.get("reasoning_tokens", 0)),
            "seconds": round(float(_number(turn.get("seconds")) or 0), 2),
            "input_tokens": int(_number(turn.get("input_tokens")) or 0),
            "cache_read_tokens": int(_number(turn.get("cache_read_tokens")) or 0),
            "cache_write_tokens": int(_number(turn.get("cache_write_tokens")) or 0),
            "calls": int(_number(turn.get("calls")) or 0)}


def replies(turns: list[dict[str, Any]], rows: list[tuple[int, float]]) -> list[dict[str, Any]]:
    """Each turn's speed with the reply it ended on: ``rows`` are the chat's
    assistant rows with words, as (row id, timestamp). A turn whose reply isn't
    saved yet has ``row_id`` None (the reply a client is still drawing).
    ``tokens_per_s`` is None for a turn that only kept its providers (no token
    counts); ``providers`` names who served the turn, oldest first, empty when
    no aggregator said."""
    ordered = sorted(rows, key=lambda row: (row[1], row[0]))
    # The row pointer and the next-turn clamp below need the turns oldest first.
    turns = sorted(turns, key=lambda turn: float(turn["started_at"]))
    out = []
    claimed: set = set()
    first = 0  # turns run oldest first: rows before an earlier turn's window aren't any later turn's
    for index, turn in enumerate(turns):
        rate = speed(turn)
        start = float(turn["started_at"]) - 1.0
        end = float(turn["ended_at"]) + REPLY_GRACE_S
        if index + 1 < len(turns):
            end = min(end, float(turns[index + 1]["started_at"]))
        while first < len(ordered) and ordered[first][1] < start:
            first += 1
        found = None
        at = first
        while at < len(ordered) and ordered[at][1] < end:
            if ordered[at][0] not in claimed:
                found = ordered[at][0]
            at += 1
        providers = list(turn.get("providers") or [])
        if rate is None and not providers:
            continue
        # A row an earlier turn ended on is that turn's reply, never a second one's.
        if found is not None:
            claimed.add(found)
        out.append({"row_id": found, "tokens_per_s": rate,
                    "output_tokens": int(turn["output_tokens"]), "seconds": round(float(turn["seconds"]), 2),
                    "ended_at": float(turn["ended_at"]), "providers": providers})
    return out
