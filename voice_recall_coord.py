"""Let a short voice memory recall finish before the turn's own recall starts.

The dashboard's bounded ``/memory/recall`` route (dashboard/api/memory.py)
marks an automatic voice recall while its provider call runs. Hermes' own
turn recall goes through ``MemoryManager._prefetch_provider`` in the gateway
process, a separate provider instance, so the notifier's per-profile call
lock cannot serialize the two. Both share a remote reranker (issue 5032), so
the voice recall, whose budget is tighter, gets the provider to itself: a
turn recall that sees a fresh marker waits for it to clear (briefly, bounded)
before calling its provider.

Markers are tiny files under the profile's ``plugin-data/conduit_push``
directory, one per running voice recall, so the two processes need no socket
and a missing or read-only home simply disables the wait. A crashed voice
call's marker is ignored after ``LEASE_S``; a waiting recall never waits
longer than ``WAIT_S``. This module imports nothing from the plugin so the
dashboard can load it by path, like ``prefs_store.py``.
"""

from __future__ import annotations

import functools
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

try:
    from . import on_duty
except ImportError:  # loaded on its own, by path (tests, the dashboard)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

# A voice recall's provider thread may run past its HTTP deadline (up to the
# 2000 ms cap plus provider cleanup); older markers are stale.
LEASE_S = 5.0
# A turn recall waits at most this long for a voice recall to finish, so a
# hung voice provider cannot hold up an ordinary chat turn.
WAIT_S = 3.0
POLL_S = 0.02
DIR_PARTS = ("plugin-data", "conduit_push", "voice-recall")

_lock = threading.Lock()
_guarded_class: Any = None
_guarded: dict[str, tuple[Callable[..., Any], Callable[..., Any]]] = {}
ON_DUTY = "conduit_push_voice_recall_coord"
_GUARD_FLAG = "__conduit_voice_recall_coord_guard__"


def _marker_dir(home: Any) -> Optional[Path]:
    """The marker directory for a profile home, or None when it isn't one."""
    if not isinstance(home, (str, os.PathLike)):
        return None
    try:
        path = Path(home)
    except (TypeError, ValueError):
        return None
    if not path.is_absolute():
        return None
    return path.joinpath(*DIR_PARTS)


def begin(home: Any, *, clock: Callable[[], float] = time.time) -> Optional[Path]:
    """Mark a voice provider call as running in ``home``'s profile.

    Returns the marker path to pass to :func:`end`, or None when there is no
    usable home. Never raises.
    """
    directory = _marker_dir(home)
    if directory is None:
        return None
    marker = directory / f"{os.getpid()}-{uuid.uuid4().hex}"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{clock():.3f}\n", encoding="ascii")
    except OSError:
        return None
    _prune(directory, clock())
    return marker


def end(marker: Optional[Path]) -> None:
    """Remove a marker made by :func:`begin`; never raises."""
    if marker is None:
        return
    try:
        marker.unlink()
    except OSError:
        pass


def _prune(directory: Path, now: float) -> None:
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file() and now - entry.stat().st_mtime > LEASE_S:
                entry.unlink()
        except OSError:
            continue


def active(home: Any, *, now: Optional[float] = None) -> bool:
    """Whether a fresh voice recall marker exists for ``home``'s profile."""
    directory = _marker_dir(home)
    if directory is None:
        return False
    moment = time.time() if now is None else now
    try:
        entries = list(directory.iterdir())
    except OSError:
        return False
    fresh = False
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            if moment - entry.stat().st_mtime > LEASE_S:
                try:
                    entry.unlink()
                except OSError:
                    pass
                continue
            fresh = True
        except OSError:
            continue
    return fresh


def wait_for_voice(home: Any, *, timeout_s: float = WAIT_S,
                   poll_s: float = POLL_S) -> bool:
    """Wait for a running voice recall in this profile to finish.

    Returns True when it saw no fresh marker (or the marker cleared in time),
    False when the bounded wait expired with a marker still present. Never
    raises.
    """
    directory = _marker_dir(home)
    if directory is None:
        return True
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if not active(home):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll_s, remaining))


def _manager_home(manager: Any) -> Optional[str]:
    """The profile home a MemoryManager is bound to, when one is known."""
    # Hermes captures its home key at build time; it is the resolved home path.
    for candidate in (getattr(manager, "_home_key", None),):
        if isinstance(candidate, str) and Path(candidate).is_absolute():
            return candidate
    try:
        from hermes_constants import get_hermes_home

        home = get_hermes_home()
    except Exception:  # noqa: BLE001 — no Hermes runtime here
        return None
    try:
        return str(Path(home).resolve())
    except OSError:
        return None


def _guard(original: Callable[..., Any], wrapper: Callable[..., Any]) -> Callable[..., Any]:
    # updated=() keeps room_memory's flag (when this wraps its guard) off this
    # wrapper, so a second load's peel loop only unwraps voice coord guards.
    functools.update_wrapper(wrapper, original, updated=())
    setattr(wrapper, _GUARD_FLAG, True)
    return wrapper


def _prefetch_provider(original: Callable[..., Any]) -> Callable[..., Any]:
    def prefetch_provider(self: Any, provider: Any, *args: Any, **kwargs: Any) -> Any:
        # The builtin store is local and instant; only external providers can
        # contend for a shared remote reranker.
        if getattr(provider, "name", None) != "builtin":
            home = _manager_home(self)
            if home is not None:
                try:
                    wait_for_voice(home)
                except Exception:  # noqa: BLE001 — coordination must never break a turn
                    logger.debug("conduit_push: voice recall coordination failed", exc_info=True)
        return original(self, provider, *args, **kwargs)
    return _guard(original, prefetch_provider)


def install() -> bool:
    """Wrap Hermes' MemoryManager._prefetch_provider once per process.

    Wrapping the per-provider call (instead of prefetch_all) keeps the room
    memory guard outermost: a room/Pulse recall it suppresses never reaches
    this hook, and the two plugin modules never stack on the same attribute.
    """
    global _guarded_class
    with _lock:
        if _guarded_class is not None:
            return True
        try:
            from agent.memory_manager import MemoryManager
        except Exception:  # noqa: BLE001 — tests or a Hermes without memory
            logger.debug("conduit_push: no Hermes memory manager to coordinate for voice recalls", exc_info=True)
            return False
        method = getattr(MemoryManager, "_prefetch_provider", None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(method) and getattr(method, _GUARD_FLAG, False):
            method = getattr(method, "__wrapped__", None)
        if not callable(method):
            logger.debug("conduit_push: this Hermes' MemoryManager has no _prefetch_provider to coordinate for voice recalls")
            return False
        guard = _prefetch_provider(method)
        on_duty.put_on(ON_DUTY, MemoryManager, "_prefetch_provider", guard)
        _guarded["_prefetch_provider"] = (method, guard)
        _guarded_class = MemoryManager
        return True


def uninstall() -> None:
    """Take this load's wrapper off duty (the plugin unloads)."""
    global _guarded_class
    with _lock:
        manager_class, _guarded_class = _guarded_class, None
        for name, (own, guard) in _guarded.items():
            if manager_class is not None:
                on_duty.hand_back(ON_DUTY, manager_class, name, own, guard)
        _guarded.clear()
