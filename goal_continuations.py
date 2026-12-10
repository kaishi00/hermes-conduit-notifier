"""A standing goal waits in its chat's queue once, never as a pile of copies.

While a chat has a standing goal (``/goal``), Hermes judges every turn that
ends there and, when the goal isn't met, queues the next "[Continuing toward
your standing goal]" turn (gateway/run_goals.py,
``_post_turn_goal_continuation``): through the session authority's queue for a
desktop chat (``admit_route_wake``, producer ``goal-continuation``), through the
adapter's FIFO for a messaging chat (``_enqueue_fifo``). It never looks at the
queue first. Each turn that ends while the continuation from an earlier turn
still waits queues another: a background process's results, a message the
user queued, and every continuation after them. A long autonomous chat ended
up with three or four identical continuations behind each other (Abdullah's
Webapp chat, 2026-12-10), each running a turn of its own and spending the
goal's turn budget on a repeat.

Until Hermes looks first, a continuation that would queue behind one with the
same words still waiting is left out: the waiting one runs, and its own turn
queues the next. A continuation with other words (the goal or its criteria
changed since) is queued as Hermes queues it, and so is anything else. The
judge, the goal's turn count and its notices are Hermes' as before.
"""

from __future__ import annotations

import functools
import importlib
import json
import logging
import sys
import threading
from typing import Any, Callable

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

RUNNER = "gateway.run"
AUTOMATION = "gateway.session_automation"
ADMIT = "admit_route_wake"
BUSY = "gateway.run_busy"
MIXIN = "GatewayBusySessionMixin"
ENQUEUE = "_enqueue_fifo"
# gateway/run_goals.py names its queue admissions this.
PRODUCER = "goal-continuation"
_ADMIT_FLAG = "__conduit_goal_continuation_admit__"
_ENQUEUE_FLAG = "__conduit_goal_continuation_fifo__"
# Every load's guards on duty (on_duty, notifier#1196).
ON_DUTY_ADMIT = "conduit_push_goal_continuation_admit_guards"
ON_DUTY_ENQUEUE = "conduit_push_goal_continuation_fifo_guards"

_lock = threading.Lock()
# (owner, attribute, on-duty name, Hermes' own, the guard) once installed.
_installed: list[tuple[Any, str, str, Callable[..., Any], Callable[..., Any]]] = []


def _producer(identity: Any) -> str:
    """The producer an admission identity names (``route_wake_identity``: a
    JSON list, producer first), or ""."""
    try:
        decoded = json.loads(identity) if isinstance(identity, str) else None
    except ValueError:
        return ""
    return decoded[0] if isinstance(decoded, list) and decoded and isinstance(decoded[0], str) else ""


def waiting_continuation(rows: Any, text: str) -> bool:
    """Whether *rows* (a route's admissions) hold a goal continuation with
    these words that still waits its turn."""
    for row in rows or ():
        if getattr(row, "status", None) != "queued":
            continue
        payload = getattr(row, "payload", None)
        if not isinstance(payload, dict) or payload.get("text") != text:
            continue
        descriptor = payload.get("local_automation_v1") or (payload.get("native_text_v1") or {}).get("automation") or {}
        if isinstance(descriptor, dict) and _producer(descriptor.get("identity")) == PRODUCER:
            return True
    return False


def _queued_rows(runner: Any, source: Any) -> Any:
    """The route's admissions, read as Hermes' own completion fold reads them
    (gateway/session_automation.py ``_waiting_completion``); None without an
    authority or route."""
    automation = sys.modules.get(AUTOMATION) or importlib.import_module(AUTOMATION)
    authority = importlib.import_module("gateway.session_authorities").active_authority(runner)
    if authority is None:
        return None
    entry = importlib.import_module("gateway.session_detached").route_entry(
        authority, runner._session_key_for_source(source))
    if entry is None:
        return None
    owner = automation._route_owner(authority, entry)
    return automation.authority_persistence(authority).admissions.list(session_id=owner)


def _admit_guard(own: Callable[..., Any]) -> Callable[..., Any]:
    async def admit_route_wake(runner: Any, adapter: Any, source: Any, text: Any, producer: Any,
                               *args: Any, **kwargs: Any) -> Any:
        if producer == PRODUCER and isinstance(text, str):
            try:
                import asyncio

                rows = await asyncio.to_thread(_queued_rows, runner, source)
                if waiting_continuation(rows, text):
                    logger.info("conduit_push: a goal continuation already waits in this chat's queue; "
                                "Hermes' copy of it isn't queued again")
                    return True
            except Exception:  # noqa: BLE001 - Hermes queues it as it would
                logger.debug("conduit_push: couldn't read the chat's queue for its goal continuation", exc_info=True)
        return await own(runner, adapter, source, text, producer, *args, **kwargs)

    functools.update_wrapper(admit_route_wake, own)
    setattr(admit_route_wake, _ADMIT_FLAG, True)
    return admit_route_wake


def _fifo_holds(runner: Any, session_key: Any, adapter: Any, text: str) -> bool:
    """Whether the adapter's FIFO for *session_key* already holds a goal
    continuation with these words (its pending slot or overflow, as Hermes'
    ``_clear_goal_pending_continuations`` reads them)."""
    waiting = []
    slot = getattr(adapter, "_pending_messages", None) if adapter is not None else None
    if isinstance(slot, dict) and session_key in slot:
        waiting.append(slot[session_key])
    waiting.extend(runner._overflow_queue(session_key) or ())
    return any(runner._is_goal_continuation_event(event) and getattr(event, "text", None) == text
               for event in waiting)


def _enqueue_guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def enqueue_fifo(self: Any, session_key: Any, queued_event: Any, adapter: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            text = getattr(queued_event, "text", None)
            if (isinstance(text, str) and self._is_goal_continuation_event(queued_event)
                    and _fifo_holds(self, session_key, adapter, text)):
                logger.info("conduit_push: a goal continuation already waits for this chat; "
                            "Hermes' copy of it isn't queued again")
                return None
        except Exception:  # noqa: BLE001 - Hermes queues it as it would
            logger.debug("conduit_push: couldn't read the chat's FIFO for its goal continuation", exc_info=True)
        return own(self, session_key, queued_event, adapter, *args, **kwargs)

    functools.update_wrapper(enqueue_fifo, own)
    setattr(enqueue_fifo, _ENQUEUE_FLAG, True)
    return enqueue_fifo


def _own(owner: Any, attribute: str, flag: str) -> Any:
    own = vars(owner).get(attribute) if isinstance(owner, type) else getattr(owner, attribute, None)
    # A guard an earlier load of the plugin left behind wraps Hermes' own.
    while callable(own) and getattr(own, flag, False):
        own = getattr(own, "__wrapped__", None)
    return own


def install() -> bool:
    """Puts both guards on, once per process. False outside Hermes' gateway
    (the CLI, the relay, tests without stand-ins), or when this Hermes has
    neither queue path, whose continuations then go as Hermes queues them."""
    with _lock:
        if _installed:
            return True
        if RUNNER not in sys.modules:
            # Only the gateway queues continuations; a CLI run never loads it.
            return False
        try:
            automation = importlib.import_module(AUTOMATION)
            busy = importlib.import_module(BUSY)
        except Exception:  # noqa: BLE001 - not this Hermes
            logger.debug("conduit_push: no Hermes goal queue to guard", exc_info=True)
            return False
        mixin = getattr(busy, MIXIN, None)
        for owner, attribute, flag, name, make in (
                (automation, ADMIT, _ADMIT_FLAG, ON_DUTY_ADMIT, _admit_guard),
                (mixin, ENQUEUE, _ENQUEUE_FLAG, ON_DUTY_ENQUEUE, _enqueue_guard)):
            own = _own(owner, attribute, flag) if owner is not None else None
            if not callable(own):
                logger.info("conduit_push: this Hermes has no %s; its goal continuations queue as Hermes has them",
                            attribute)
                continue
            guard = make(own)
            on_duty.put_on(name, owner, attribute, guard)
            _installed.append((owner, attribute, name, own, guard))
        return bool(_installed)


def uninstall() -> None:
    """Takes this load's guards off duty (the plugin unloads): another load's
    take over, else Hermes' own go back (on_duty)."""
    with _lock:
        while _installed:
            owner, attribute, name, own, guard = _installed.pop()
            on_duty.hand_back(name, owner, attribute, own, guard)
