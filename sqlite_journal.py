"""The journal mode Conduit's SQLite stores open with.

SQLite's write-ahead log keeps its index in a memory-mapped ``-shm`` file.
Across a VM boundary (virtiofs/9p: Docker Desktop, OrbStack, Lima, Podman on
macOS) that mapping is not coherent, and a process touching it dies with
SIGBUS. Each of Conduit's stores used to run ``PRAGMA journal_mode=WAL`` on
every connection it opened, so on such a host the Hermes gateway died every
few minutes (Hermes' own stores hit the same class,
NousResearch/hermes-agent#110848).

Hermes' stores go through ``apply_wal_with_fallback``, which honours
``database.journal_mode`` from config.yaml, refuses to ENABLE WAL on a
cross-VM (virtiofs/9p) or unconfigured network filesystem, and never
live-downgrades a database already WAL on disk. Conduit uses it too.

These stores open a connection per operation and per tool call (#565, #960),
and the Hermes helper reads the file header and resolves config on every call.
So the decision is made once per resolved database path per process and
remembered here; later connections pay one ``PRAGMA journal_mode`` at most:

* ``_WAL``: WAL is safe for this path. Set it on each connection (a new file
  after a wipe starts in DELETE mode).
* ``_LEAVE``: never enable WAL. Leave whatever mode the file has, which also
  means never issuing ``journal_mode=DELETE`` against a live WAL file.
* ``_KEEP``: the file was already WAL when first seen. Leave it (the cache
  must never downgrade it); if it stops being WAL, decide again. This keeps a
  fresh database after a wipe on a cross-VM path out of WAL.

Where the helper cannot be imported (a Hermes before v0.21.6, or the plugin
test environment), the old behaviour stands: ``PRAGMA journal_mode=WAL``.
"""

from __future__ import annotations

import inspect
import logging
import os
import sqlite3
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Hermes moved the helper in v0.23.6 (hermes_state_wal -> sqlite_support).
# Both calls are guarded, so either may be absent: an older Hermes ships only
# the first, and the plugin's own test environment ships neither.
try:  # Hermes v0.23.6 and later
    from sqlite_support import apply_wal_with_fallback as _hermes_apply_wal
except ImportError:  # Hermes v0.21.6-v0.23.5; and no Hermes at all (tests, a plain install)
    try:
        from hermes_state_wal import apply_wal_with_fallback as _hermes_apply_wal
    except ImportError:
        _hermes_apply_wal = None  # type: ignore[assignment]

# What a path's cached decision means (see the module docstring).
_WAL = "wal"
_LEAVE = "leave"
_KEEP = "keep"

_decisions: dict[str, str] = {}
_lock = threading.RLock()
_warned: set[str] = set()
_adapter: Optional[Callable[[sqlite3.Connection, str], Any]] = None
_adapter_for: Optional[Callable[..., Any]] = None


def reset() -> None:
    """Forget every cached decision and warning (tests, and a moved home)."""
    global _adapter, _adapter_for
    with _lock:
        _decisions.clear()
        _warned.clear()
        _adapter = None
        _adapter_for = None


def _key(path: Any) -> str:
    """The resolved path a decision is kept for; the file need not exist yet."""
    try:
        return os.path.realpath(os.fspath(path))
    except (TypeError, ValueError, OSError):
        return str(path)


def _mode(conn: sqlite3.Connection) -> Optional[str]:
    """``conn``'s current journal mode, lower-cased, or None if it can't be read."""
    try:
        row = conn.execute("PRAGMA journal_mode").fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]).strip().lower() if row and row[0] is not None else None


def _adapt(helper: Callable[..., Any]) -> Callable[[sqlite3.Connection, str], Any]:
    """Call ``helper`` the way its signature expects it.

    The helper's published signature is ``(conn, *, db_label=..., require_wal=...)``;
    an older or reshaped one that takes only the connection is still usable.
    """
    try:
        params = inspect.signature(helper).parameters
    except (TypeError, ValueError):
        params = {}
    label = params.get("db_label")
    if label is None:
        return lambda conn, db_label: helper(conn)
    if label.kind is inspect.Parameter.POSITIONAL_ONLY:
        return lambda conn, db_label: helper(conn, db_label)
    return lambda conn, db_label: helper(conn, db_label=db_label)


def _warn_once(key: str, message: str) -> None:
    with _lock:
        if key in _warned:
            return
        _warned.add(key)
    logger.warning("conduit_push: %s", message)


def _call_helper(conn: sqlite3.Connection, label: str) -> Optional[str]:
    """Ask Hermes for this path's journal mode, or None when the helper failed.

    A helper with another signature falls back to the pre-helper behaviour.
    A filesystem/SQLite error leaves the connection's mode untouched (the
    next connection tries again), rather than forcing WAL the helper refused.
    """
    global _adapter, _adapter_for
    helper = _hermes_apply_wal
    if helper is None:
        return None
    if _adapter_for is not helper:
        _adapter = _adapt(helper)
        _adapter_for = helper
    try:
        return _adapter(conn, label)  # type: ignore[misc]
    except TypeError:
        _warn_once("signature", "Hermes' SQLite journal helper has an unexpected signature; using WAL")
        conn.execute("PRAGMA journal_mode=WAL")
        return "wal"
    except sqlite3.Error:
        _warn_once("sqlite", "couldn't apply Hermes' SQLite journal policy; leaving the journal mode as it is")
        return None
    except Exception:  # noqa: BLE001 - a Hermes/config failure must not break a store
        _warn_once("other", "couldn't apply Hermes' SQLite journal policy; leaving the journal mode as it is")
        return None


def _decide(conn: sqlite3.Connection, key: str, label: str) -> str:
    """Make and cache ``key``'s decision; the caller holds the lock.

    Returns the action for this connection: ``"wal"`` to set WAL now,
    ``"applied"`` when the helper already left it WAL, or ``""`` for none.
    """
    before = _mode(conn)
    if before == "wal":
        # Already WAL: leave it. Asking the helper to decide again could only
        # risk a live downgrade; if a wipe replaces the file, the next
        # connection re-decides from a non-WAL header.
        _decisions[key] = _KEEP
        return ""
    result = _call_helper(conn, label)
    if result is None:
        return ""  # failed: leave it and retry on the next connection
    after = _mode(conn)
    if after == "wal":
        # A known non-WAL file the helper put in WAL: WAL is safe here, so a
        # new file after a wipe may be set to WAL too. An unreadable "before"
        # proves nothing, so keep deciding only if the file stops being WAL.
        _decisions[key] = _WAL if before is not None else _KEEP
        return "applied" if before is not None else ""
    if str(result).strip().lower() == "wal":
        # The helper answered "wal" but left the file non-WAL: it could not
        # read the header (a concurrent opener) and assumed the mode without
        # touching it. Don't turn that into a lasting "no WAL"; ask again on
        # the next connection, when the probe may succeed.
        return ""
    _decisions[key] = _LEAVE
    return ""


def apply(conn: sqlite3.Connection, path: Any, *, db_label: Optional[str] = None) -> str:
    """Set ``conn``'s journal mode the way Hermes' stores do for ``path``.

    Cheap after the first connection to a path: one ``PRAGMA journal_mode=WAL``
    when WAL is safe there, one read when the file was already WAL, and
    nothing when WAL was refused. Returns ``"wal"`` when this call set WAL,
    else ``""``.
    """
    key = _key(path)
    label = db_label or os.path.basename(key) or "conduit.db"
    with _lock:
        decision = _decisions.get(key)
    if decision == _LEAVE:
        return ""
    if decision == _WAL:
        # The one pragma a later connection pays, outside the lock so one
        # store's connection never serializes every other store's.
        conn.execute("PRAGMA journal_mode=WAL")
        return "wal"
    if decision == _KEEP and _mode(conn) == "wal":
        return ""
    # Undecided, or a KEEP file that stopped being WAL (a wipe): decide once,
    # under the lock so concurrent connections share one helper call.
    with _lock:
        decision = _decisions.get(key)
        if decision == _LEAVE:
            return ""
        if decision == _WAL:
            action = "wal"
        elif decision == _KEEP and _mode(conn) == "wal":
            return ""
        elif _hermes_apply_wal is None:
            # No Hermes helper: the stores' behaviour before this module.
            _decisions[key] = _WAL
            action = "wal"
        else:
            action = _decide(conn, key, label)
    if action == "wal":
        conn.execute("PRAGMA journal_mode=WAL")
        return "wal"
    return ""
