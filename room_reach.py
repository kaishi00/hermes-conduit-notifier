"""A group chat's member on a saved machine: a stalled connection is tried again, and a failure says where it stopped.

The Hermes that runs a group chat can seat a member from another machine it has saved
(``groups.peer.seat``, tui_gateway/hosted_room_saved_routes.py). It looks the saved connection up, opens the
machine's ``/api/ws`` socket and makes one call there (tui_gateway/hosted_room_machine_link.py). Two things
went wrong with that (hermes-conduit#5675):

- One stalled socket upgrade took the whole 20 seconds and ended the attempt, though the next connection to the
  same machine opens at once. Nothing has been sent while a socket is opening, so an upgrade that stalls is
  given up on after ``FIRST_TRY_SECONDS`` and opened once more, with a ticket of its own and the full time
  Hermes allows: a machine that is only slow is never given less than before.
- Every failure read ``unreachable``, whether the lookup, the address, the socket or the call had stopped, so
  a person with a working sign-in was sent to sign in again. Each step now notes on its exception what it was
  and how long it took. ``groups.peer.seat`` gives that as its reason, in a sentence, which Hermes Desktop shows
  as it is. ``groups.disband`` keeps ``peer_unreachable``, which the apps know, and carries the sentence
  as its ``detail``.

What Hermes decides stays Hermes': the reason its own code reads (retries, a route's status) is untouched, and
a failure this module can't place is passed on as it came.
"""

from __future__ import annotations

import functools
import importlib
import logging
import threading
import time
import urllib.error
from typing import Any, Callable, Optional

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

LINK = "tui_gateway.hosted_room_machine_link"
ROUTES = "tui_gateway.hosted_room_saved_routes"
CONTROLS = "gateway.session_group_controls"
_GUARD_FLAG = "__conduit_room_reach__"
# Every load's guards on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_room_reach_guards"
# Where a step's exception carries (step, sentence).
NOTE = "conduit_room_reach"

# How long the first upgrade may take before another is tried. One that works takes well under a second.
FIRST_TRY_SECONDS = 8.0
# The reasons that say only that the machine wasn't reached.
VAGUE = frozenset({"unreachable", "peer_unreachable"})

_lock = threading.Lock()
# What this load put on: (owner, attribute, Hermes' own, the guard).
_installed: list[tuple[Any, str, Callable[..., Any], Callable[..., Any]]] = []


def _took(started: float) -> str:
    seconds = time.monotonic() - started
    return f"{seconds:.1f} s" if seconds < 10 else f"{seconds:.0f} s"


def _note(exc: BaseException, step: str, sentence: str) -> None:
    """Says on *exc* which step it ended. The innermost step's word stands."""
    if getattr(exc, NOTE, None) is None:
        try:
            setattr(exc, NOTE, (step, sentence))
        except Exception:  # noqa: BLE001 - an exception that takes no attribute goes on without one
            logger.debug("conduit_push: couldn't note where a member's machine stopped", exc_info=True)


def noted(exc: Optional[BaseException]) -> Optional[tuple[str, str]]:
    """The step and sentence noted on *exc* or on what caused it."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        note = getattr(exc, NOTE, None)
        if note is not None:
            return note
        seen.add(id(exc))
        exc = exc.__cause__
    return None


def _resolve(own: Callable[..., Any]) -> Callable[..., Any]:
    def resolve(*args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        try:
            return own(*args, **kwargs)
        except Exception as exc:
            _note(exc, "lookup", _lookup_failure(exc, _took(started)))
            raise
    return resolve


def _lookup_failure(exc: Exception, took: str) -> str:
    reason = getattr(exc, "reason", None)
    if isinstance(reason, str) and reason not in VAGUE:  # sign_in_required, asleep: Hermes knows why
        return f"The saved connection can't be used ({' '.join(reason.split())[:60]})."
    # Hermes raises its own error over the wait's timeout, which stays as the context.
    if isinstance(exc.__context__, TimeoutError):
        return f"The saved connection's sign-in or SSH tunnel wasn't ready after {took}."
    if exc.__cause__ is not None:  # the list of saved connections itself, before any sign-in
        return f"The list of saved connections couldn't be read, after {took}."
    return f"The saved connection's sign-in or SSH tunnel failed after {took}."


def _socket(own: Callable[..., Any]) -> Callable[..., Any]:
    def opened(connection_id: Any, target: Any, background: Any, timeout: float, *args: Any, **kwargs: Any) -> Any:
        started, tries = time.monotonic(), 1
        try:
            if timeout <= FIRST_TRY_SECONDS:
                return own(connection_id, target, background, timeout, *args, **kwargs)
            try:
                return own(connection_id, target, background, FIRST_TRY_SECONDS, *args, **kwargs)
            except TimeoutError:  # the socket's own; the ticket's request has httpx's
                tries = 2
                logger.info("conduit_push: a member's machine didn't open its live connection in %s, trying again",
                            _took(started))
                return own(connection_id, target, background, timeout, *args, **kwargs)
        except Exception as exc:
            _note(exc, *_socket_failure(exc, target, _took(started), tries))
            raise
    return opened


def _socket_failure(exc: Exception, target: Any, took: str, tries: int) -> tuple[str, str]:
    again = " (2 tries)" if tries > 1 else ""
    if type(exc).__module__.split(".")[0] in ("httpx", "httpcore"):
        return "address", f"The saved address didn't answer the sign-in check, after {took}{again}."
    if isinstance(exc, TimeoutError):
        # With a sign-in, that address has just handed out the ticket this socket carried.
        fine = " The saved address and sign-in work." if "Authorization" in (getattr(target, "headers", None) or {}) else ""
        return "socket", f"The live connection (/api/ws) didn't open in {took}{again}.{fine}"
    if type(exc).__module__.split(".")[0] == "hermes_cli":  # Hermes asks for the socket's ticket first
        return "ticket", f"The machine gave no ticket for the live connection, after {took}{again}."
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return "socket", f"The live connection (/api/ws) was refused with HTTP {status}, after {took}{again}."
    if isinstance(exc, OSError):
        return "address", f"The saved address couldn't be connected to, after {took}{again}."
    return "socket", f"The live connection (/api/ws) couldn't be opened, after {took}{again}."


def _answer(own: Callable[..., Any]) -> Callable[..., Any]:
    def answer(ws: Any, method: str, *args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        try:
            return own(ws, method, *args, **kwargs)
        except Exception as exc:
            _note(exc, "call", f"The live connection opened, but {method} "
                  + (f"got no answer in {_took(started)}." if isinstance(exc, TimeoutError)
                     else f"failed after {_took(started)}."))
            raise
    return answer


def _http(own: Callable[..., Any]) -> Callable[..., Any]:
    def open_direct(*args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        try:
            return own(*args, **kwargs)
        except urllib.error.HTTPError as exc:
            _note(exc, "request", f"The saved address answered a group chat request with HTTP {exc.code}, "
                                  f"after {_took(started)}.")
            raise
        except Exception as exc:
            _note(exc, "request", f"The saved address didn't answer a group chat request, after {_took(started)}.")
            raise
    return open_direct


def _refused(own: Callable[..., Any], *, said_as_reason: bool) -> Callable[..., Any]:
    """Hermes' refusal, with where it stopped: as the reason itself, or as the detail beside the code."""
    def told(*args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        try:
            return own(*args, **kwargs)
        except Exception as exc:
            if getattr(exc, "reason", None) not in VAGUE:
                raise
            note = noted(exc)
            if note is None:
                if said_as_reason:
                    raise
                # Answered, but the answer never finished or wasn't one Hermes takes.
                note = ("request", f"The machine gave no usable answer to a group chat request, after {_took(started)}.")
            step, sentence = note
            try:
                better = type(exc)(sentence if said_as_reason else exc.reason, field=step, detail=sentence)
            except Exception:  # noqa: BLE001 - a refusal of another shape goes on as it came
                logger.debug("conduit_push: couldn't say where a member's machine stopped", exc_info=True)
                raise exc
            raise better from exc
    return told


def _targets() -> list[tuple[str, Optional[str], str, Callable[..., Any]]]:
    return [
        (LINK, None, "resolve", _resolve),
        (LINK, None, "_socket", _socket),
        (LINK, None, "_answer", _answer),
        (LINK, None, "open_direct", _http),
        (ROUTES, "SavedRoutes", "seat", functools.partial(_refused, said_as_reason=True)),
        (CONTROLS, None, "_revoke_routes_first", functools.partial(_refused, said_as_reason=False)),
    ]


def install() -> bool:
    """Puts the guards on, once per process and load. False when this Hermes reaches no saved machine for a
    group chat (before v1.1.2). One function it lacks is left out: the rest still work."""
    with _lock:
        if _installed:
            return True
        for module_name, owner_name, attribute, guard_for in _targets():
            try:
                owner: Any = importlib.import_module(module_name)
                if owner_name:
                    owner = getattr(owner, owner_name)
            except Exception:  # noqa: BLE001 - not in Hermes' process (tests, the relay), or an older Hermes
                logger.debug("conduit_push: no %s to guard", module_name, exc_info=True)
                continue
            own = vars(owner).get(attribute)
            # A guard an earlier load of the plugin left behind wraps Hermes' own.
            while callable(own) and getattr(own, _GUARD_FLAG, False):
                own = getattr(own, "__wrapped__", None)
            if not callable(own):
                logger.info("conduit_push: this Hermes has no %s.%s, so that step of reaching a member's machine is "
                            "left as Hermes has it", module_name, attribute)
                continue
            guard = guard_for(own)
            functools.update_wrapper(guard, own)
            setattr(guard, _GUARD_FLAG, True)
            on_duty.put_on(ON_DUTY, owner, attribute, guard)
            _installed.append((owner, attribute, own, guard))
        return bool(_installed)


def uninstall() -> None:
    """Takes this load's guards off duty (the plugin unloads): another load's take over, else Hermes' own go
    back (on_duty)."""
    with _lock:
        while _installed:
            owner, attribute, own, guard = _installed.pop()
            on_duty.hand_back(ON_DUTY, owner, attribute, own, guard)
