"""A bot asking to act on the user's computer tells the phone (notifier issue 1748).

Hermes 1.0's "Execution on this computer" (Hermes Desktop's, and Conduit for desktop's Run on this computer)
asks the app on that computer before a ``device="user"`` tool call: ``device.authorize``, a server request sent
to the computer's socket alone. Hermes Desktop asks with a card in its window and Conduit for desktop with a
window of its own; nothing reaches the phone, so a user who started the task there saw the bot stall until
someone walked to the computer (Hermes waits up to ten minutes). It fires no approval hook, so the plugin wraps
the gateway's device route (``gateway.user_device_bridge.SessionDeviceRoute.request``): an ask the computer
hasn't answered after a few seconds gets an Input needed push naming the computer and what the bot asks to do,
and the chat's step shows it waiting on the user until the computer answers.

The app on the computer mints the grant every command carries and refuses any other, so only that app can say
yes. Conduit for desktop keeps a copy of its ask for the phone, which answers it there (``POST /pc/asks``, the
phone and the computer being one user, Eric 2026-12-24): that copy's own push replaces this notice. Hermes
Desktop's ask stays the computer's, and gets the notice. An ask the computer answers at once (an agent already allowed, a chat
grant still held) never pushes. Fails open: anything that goes wrong here leaves Hermes' request as it was.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import sys
import threading
import uuid
from typing import Any, Callable

from hermes_constants import get_hermes_home

try:
    from . import client, live_activity, live_steps, on_duty, push_place, session_titles
    from .events import event_id, push_event
    from .present_store import PresentStore
except ImportError:  # loaded on its own (tests)
    import client  # type: ignore[no-redef]
    import live_activity  # type: ignore[no-redef]
    import live_steps  # type: ignore[no-redef]
    import on_duty  # type: ignore[no-redef]
    import push_place  # type: ignore[no-redef]
    import session_titles  # type: ignore[no-redef]
    from events import event_id, push_event  # type: ignore[no-redef]
    from present_store import PresentStore  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

METHOD = "device.authorize"
# An ask still open this long is waiting on a person: an agent the app already allows, or a chat grant it
# still holds, is answered well inside it, and never pushes.
NOTICE_AFTER_S = 3.0
SUMMARY_MAX = 200
COMPUTER_MAX = 64
ON_DUTY = "conduit_push_device_asks_on_duty"
_GUARD_FLAG = "_conduit_push_device_ask"

_lock = threading.Lock()
_wrapped_owner: Any = None
_wrapped: tuple[Callable[..., Any], Callable[..., Any]] | None = None


def _text(value: Any, limit: int) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def notice_body(summary: str, computer: str) -> str:
    """The push's line: where to answer, then what the bot asks to do there."""
    where = computer or "your computer"
    return f"Waiting for your Allow on {where}: {summary}" if summary else f"Waiting for your Allow on {where}."


class _Wait:
    """One ``device.authorize`` in flight: pushes once it has waited NOTICE_AFTER_S, and puts the chat's step
    back when the computer answers, whatever it said."""

    def __init__(self, route: Any, params: Any, push: Callable[[dict[str, Any]], Any]) -> None:
        params = params if isinstance(params, dict) else {}
        descriptor = getattr(route, "descriptor", None)
        descriptor = descriptor if isinstance(descriptor, dict) else {}
        self.session_id = str(getattr(route, "session_id", "") or "")
        self.profile = str(getattr(getattr(route, "authority", None), "profile_id", "") or "")
        self.tool = str(params.get("tool") or "")
        self.call = str(params.get("tool_call_id") or "")
        self.summary = _text(params.get("summary"), SUMMARY_MAX)
        self.computer = _text(descriptor.get("hostname"), COMPUTER_MAX)
        self.push = push
        self._state = threading.Lock()
        self._answered = False
        self._noticed = False
        # The timer runs in this call's context: the profile's home, so the push is sealed for its pairing.
        context = contextvars.copy_context()
        self._timer = threading.Timer(NOTICE_AFTER_S, context.run, args=(self._notice,))
        self._timer.daemon = True

    def start(self) -> None:
        self._timer.start()

    def end(self) -> None:
        self._timer.cancel()
        # Under the notice's own lock: a notice that began as the computer answered finishes first, so the
        # step put back here is the last word, never its "approval".
        with self._state:
            self._answered = True
            noticed = self._noticed
        if noticed and self.session_id:
            # Back to the tool that asked, which runs now or fails with the computer's no; the tool was
            # counted when it started, so this counts nothing.
            category = _tool_category(self.tool)
            for module in _loads("live_activity"):
                _quietly(lambda: module.reporter._update(self.session_id, phase="tool", tool=category))
            for module in _loads("live_steps"):
                _quietly(lambda: module.step(self.session_id, "tool", category))

    def _notice(self) -> None:
        with self._state:
            if self._answered or not self.session_id:
                return
            self._noticed = True
            # Every load's copy: in a gateway serving several profiles, this wrapper is the newest load's, and
            # the chat's turn was noted by its own profile's load. A copy without the turn ignores it.
            for module in _loads("live_activity"):
                _quietly(lambda: module.reporter.waiting(self.session_id, "approval"))
            for module in _loads("live_steps"):
                _quietly(lambda: module.step(self.session_id, "approval"))
            # Conduit for desktop kept its ask for the phone, which answers it there: that ask is the push.
            if not _phone_answers(self.call, self.session_id):
                self._push()

    def _push(self) -> None:
        try:
            profile = self.profile or session_titles.current_profile("default")
            self.push(push_event(
                "input.needed",
                identifier=event_id("device-ask", self.session_id, self.call or uuid.uuid4().hex),
                session_id=self.session_id,
                profile=profile,
                profile_name=session_titles.bot_name(),
                title=session_titles.titled("Input needed", self.session_id),
                title_label="input.needed",
                session_title=session_titles.title(self.session_id),
                body=notice_body(self.summary, self.computer),
                place=push_place.place(self.session_id),
            ))
        except Exception:  # noqa: BLE001 - the computer still asks
            logger.warning("conduit_push: couldn't tell the phone about an ask waiting on %s",
                           self.computer or "the user's computer", exc_info=True)


def _phone_answers(call: str, session_id: str = "") -> bool:
    """Whether the computer kept a copy of this ask the phone can answer (``POST /pc/asks``)."""
    if not call:
        return False
    try:
        return PresentStore(get_hermes_home()).run_ask_for(call, session_id)
    except Exception:  # noqa: BLE001 — unreadable: the notice goes, as before
        return False


def _tool_category(tool: str) -> Any:
    try:
        return live_activity.tool_category(tool)
    except Exception:  # noqa: BLE001
        return None


def _plugin_load(package: str) -> bool:
    """A load of the plugin itself: ``hermes_plugins.conduit_push`` and each profile's ``…__home_<digest>``,
    or ``conduit_push`` loaded as a package. Not the dashboard's API copy, whose modules of the same names
    are other modules."""
    return package == "conduit_push" or package == "hermes_plugins.conduit_push" \
        or package.startswith("hermes_plugins.conduit_push__")


def _loads(name: str) -> list[Any]:
    """This load's module *name* and every other load's copy of it, each one only if it has what the wait
    calls (``step``, ``reporter``)."""
    found = [globals()[name]]
    for key, module in list(sys.modules.items()):
        package, _, last = key.rpartition(".")
        if module is None or last != name or not _plugin_load(package) \
                or any(module is seen for seen in found):
            continue
        if callable(getattr(module, "step", None)) or getattr(module, "reporter", None) is not None:
            found.append(module)
    return found


def _quietly(call: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    try:
        call(*args, **kwargs)
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: a device ask's step didn't update", exc_info=True)


def _build(own: Callable[..., Any], push: Callable[[dict[str, Any]], Any] | None) -> Callable[..., Any]:
    def request(self: Any, method: Any, params: Any, *args: Any, **kwargs: Any) -> Any:
        if method != METHOD:
            return own(self, method, params, *args, **kwargs)
        try:
            wait = _Wait(self, params, push or client.enqueue)
            wait.start()
        except Exception:  # noqa: BLE001 - Hermes' request goes on as it was
            logger.debug("conduit_push: couldn't watch an ask on the user's computer", exc_info=True)
            return own(self, method, params, *args, **kwargs)
        try:
            return own(self, method, params, *args, **kwargs)
        finally:
            try:
                wait.end()
            except Exception:  # noqa: BLE001 - the computer's answer reaches Hermes whatever happens here
                logger.debug("conduit_push: an ask's step wasn't put back", exc_info=True)

    functools.update_wrapper(request, own)
    setattr(request, _GUARD_FLAG, True)
    return request


def install(push: Callable[[dict[str, Any]], Any] | None = None) -> bool:
    """Wraps the gateway's device route, once per load. False when this Hermes has none (before 1.0, or a route
    that asks another way)."""
    global _wrapped_owner, _wrapped
    with _lock:
        if _wrapped_owner is not None:
            return True
        try:
            from gateway.user_device_bridge import SessionDeviceRoute
        except Exception:  # noqa: BLE001 - a Hermes without Execution on this computer, or none (tests)
            logger.debug("conduit_push: no device route to watch", exc_info=True)
            return False
        own = vars(SessionDeviceRoute).get("request")
        # A wrapper an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.warning("conduit_push: this Hermes asks the user's computer another way, so an ask waiting "
                           "there doesn't reach the phone")
            return False
        wrapper = _build(own, push)
        on_duty.put_on(ON_DUTY, SessionDeviceRoute, "request", wrapper)
        _wrapped_owner, _wrapped = SessionDeviceRoute, (own, wrapper)
        return True


def uninstall() -> None:
    """Takes this load's wrapper off duty (the plugin unloads)."""
    global _wrapped_owner, _wrapped
    with _lock:
        owner, wrapped = _wrapped_owner, _wrapped
        _wrapped_owner, _wrapped = None, None
        if owner is not None and wrapped is not None:
            on_duty.hand_back(ON_DUTY, owner, "request", *wrapped)
