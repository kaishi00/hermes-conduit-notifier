"""Self-improvement updates follow the setting as it is now.

Conduit's "Self-improvement updates" setting is Hermes' own
``display.memory_notifications``. The dashboard's chats read it once, when
they build a chat's agent, and keep that agent while the gateway runs, so a
chat already open went on showing (or hiding) the "💾 Self-improvement
review" notices after the setting changed, until the gateway restarted.
Before each background review of a dashboard chat (Conduit's chats, Bot
Chat and group rooms all are), the plugin reads the setting again from that
chat's profile and puts it on the agent. Chats on messaging platforms read it
every turn already and are left alone.

The same wrapper keeps Pulse's turns and guarded group rooms out of the
review (room_memory.review_snapshot, hermes-conduit#3515).
"""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import logging
import sys
import threading
import types
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

SETTING = "memory_notifications"
_GUARD_FLAG = "__conduit_review_notices__"

_lock = threading.Lock()
# The module this load wrapped, and (Hermes' own function, this load's wrapper)
_wrapped_module: Any = None
_wrapped: Optional[tuple[Callable[..., Any], Callable[..., Any]]] = None
_unread_count = 0
# Every load's wrapper still on duty, oldest first, kept outside this module, as bot_chat_desktop keeps
# its own: a gateway that serves several profiles can load the plugin once for each, and the newest load's
# wrapper is the one on Hermes' module. When that load goes, the one before it takes over, so the live setting
# lasts as long as any load does (notifier#1175).
_ON_DUTY = "conduit_push_review_notice_wrappers"


def _on_duty() -> tuple[Any, list]:
    """``(lock, wrappers)``, one pair for the process. ``wrappers`` holds ``(module, wrapper)``, and the
    holder goes up with both already on it, so two loads on the process's first use share one list."""
    fresh = types.ModuleType(_ON_DUTY)
    fresh.lock, fresh.wrappers = threading.Lock(), []
    holder = sys.modules.setdefault(_ON_DUTY, fresh)
    # An older load's holder may lack one of the pair: add what's missing, keeping wrappers already on duty.
    if not isinstance(getattr(holder, "wrappers", None), list):
        holder.wrappers = fresh.wrappers
    if getattr(holder, "lock", None) is None:
        holder.lock = fresh.lock
    return holder.lock, holder.wrappers


def _hand_back(module: Any, attribute: str, wrapped: tuple[Callable[..., Any], Callable[..., Any]]) -> None:
    """Takes this load's wrapper off duty. When it was the one on Hermes' module, the newest wrapper another
    load still has on duty for the same module, around the same Hermes function, takes its place, else
    Hermes' own function goes back."""
    shared, wrappers = _on_duty()
    with shared:
        wrappers[:] = [entry for entry in wrappers if not (isinstance(entry, tuple) and entry[1] is wrapped[1])]
        if getattr(module, attribute, None) is wrapped[1]:
            heirs = [wrapper for entry in wrappers if isinstance(entry, tuple)
                     for owner, wrapper in [entry]
                     if owner is module and getattr(wrapper, "__wrapped__", None) is wrapped[0]]
            setattr(module, attribute, heirs[-1] if heirs else wrapped[0])


def _mode(display: Any) -> str:
    """The same reading Hermes gives the setting: a YAML bool is on or off,
    nothing set is on."""
    raw = display.get(SETTING) if isinstance(display, dict) else None
    if isinstance(raw, bool):
        return "on" if raw else "off"
    return str(raw).lower() if raw else "on"


def _session_home(agent: Any) -> tuple[bool, Optional[str]]:
    """Whether ``agent`` is a dashboard chat's, and the profile home that
    chat runs under (None for the gateway's own)."""
    server = sys.modules.get("tui_gateway.server")
    sessions = getattr(server, "_sessions", None)
    if not isinstance(sessions, dict):
        return False, None
    # Hermes' lock is reentrant, and the review runs on a thread of its own.
    with getattr(server, "_sessions_lock", None) or contextlib.nullcontext():
        records = list(sessions.values())
    for record in records:
        if isinstance(record, dict) and record.get("agent") is agent:
            home = record.get("profile_home") or getattr(server, "_hermes_home", None)
            return True, str(home) if home else None
    return False, None


def live_mode(agent: Any) -> Optional[str]:
    """The setting as the chat's profile has it now, or None when ``agent``
    isn't a dashboard chat's. Raises when the config can't be read."""
    found, home = _session_home(agent)
    if not found or not home:
        return None
    from hermes_cli.config_effective import load_user_config_effective

    return _mode(load_user_config_effective(Path(home) / "config.yaml").get("display"))


def _setting_unread() -> None:
    """Warns on the first failure and every 100th after: the chat then keeps
    the setting it opened with, and an operator should see that."""
    global _unread_count
    _unread_count += 1
    if _unread_count % 100 == 1:
        logger.warning("conduit_push: couldn't read the self-improvement updates setting (%d times so far); "
                       "open chats keep the one they started with", _unread_count, exc_info=True)
    else:
        logger.debug("conduit_push: couldn't read the self-improvement updates setting", exc_info=True)


# room_memory.py, when this module is loaded on its own (the tests).
ROOM_MEMORY_MODULE = "conduit_push_room_memory"


def _room_memory() -> Any:
    """room_memory.py: the plugin's own, or loaded by path beside this file
    when this module was."""
    try:
        from . import room_memory

        return room_memory
    except ImportError:
        pass
    module = sys.modules.get(ROOM_MEMORY_MODULE)
    if module is None:
        spec = importlib.util.spec_from_file_location(ROOM_MEMORY_MODULE,
                                                      Path(__file__).resolve().with_name("room_memory.py"))
        if spec is None or spec.loader is None:
            raise ImportError("room_memory.py is missing")
        module = importlib.util.module_from_spec(spec)
        sys.modules[ROOM_MEMORY_MODULE] = module
        spec.loader.exec_module(module)
    return module


def _fenced(agent: Any, args: tuple, kwargs: dict) -> Optional[tuple[tuple, dict]]:
    """The review's arguments with Pulse's turns left out of what it reads,
    or None when it shouldn't run: a Pulse ask set it off, or it's in a
    guarded group room (room_memory.review_snapshot, hermes-conduit#3515).
    Anything unexpected runs the review as Hermes called it."""
    try:
        if args:
            messages, rest, in_kwargs = args[0], args[1:], False
        else:
            messages, rest, in_kwargs = kwargs.get("messages_snapshot"), (), True
        found, home = _session_home(agent)
        if not found or not home:
            home = _room_memory()._hermes_home()
        kept = _room_memory().review_snapshot(home, getattr(agent, "session_id", ""), messages,
                                           explicit=bool(kwargs.get("explicit")))
        if kept is None:
            return None
        if kept is messages:
            return args, kwargs
        return ((args, {**kwargs, "messages_snapshot": kept}) if in_kwargs else ((kept, *rest), kwargs))
    except Exception:  # noqa: BLE001 - never stop a review over the fence
        logger.debug("conduit_push: couldn't fence the background review", exc_info=True)
        return args, kwargs


def _finish(agent: Any, review_run: Any) -> None:
    """Releases a review Hermes prepared that the fence stopped, the way
    Hermes ends one cancelled before it starts."""
    if review_run is None:
        return
    try:
        from agent.background_review import finish_background_review_run

        finish_background_review_run(agent, review_run)
    except Exception:  # noqa: BLE001 - an older Hermes has no review run to finish
        logger.debug("conduit_push: couldn't finish a fenced background review", exc_info=True)


def _run_review(original: Callable[..., Any]) -> Callable[..., Any]:
    # Hands on whatever Hermes passes, so a change to the signature upstream
    # can't stop reviews.
    def run_review_in_thread(agent: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            mode = live_mode(agent)
            if mode is not None:
                agent.memory_notifications = mode
        except Exception:  # noqa: BLE001 - the review runs with what the agent has
            _setting_unread()
        fenced = _fenced(agent, args, kwargs)
        if fenced is None:
            _finish(agent, kwargs.get("review_run"))
            return None
        return original(agent, *fenced[0], **fenced[1])

    functools.update_wrapper(run_review_in_thread, original)
    setattr(run_review_in_thread, _GUARD_FLAG, True)
    return run_review_in_thread


def install() -> bool:
    """Wraps Hermes' background review, once per process. False when this
    Hermes has none to wrap."""
    global _wrapped_module, _wrapped
    with _lock:
        if _wrapped_module is not None:
            return True
        try:
            from agent import background_review
        except Exception:  # noqa: BLE001 - no Hermes agent here (tests)
            logger.debug("conduit_push: no Hermes background review to wrap", exc_info=True)
            return False
        own = getattr(background_review, "_run_review_in_thread", None)
        # A wrapper an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.warning("conduit_push: Hermes' background review has no _run_review_in_thread, so chats "
                           "already open keep the self-improvement updates setting they started with")
            return False
        wrapper = _run_review(own)
        shared, wrappers = _on_duty()
        with shared:
            wrappers.append((background_review, wrapper))
            background_review._run_review_in_thread = wrapper
        _wrapped_module, _wrapped = background_review, (own, wrapper)
        return True


def uninstall() -> None:
    """Takes this load's wrapper off duty (the plugin unloads): another load's
    takes over, else Hermes' own function goes back (`_hand_back`)."""
    global _wrapped_module, _wrapped
    with _lock:
        module, wrapped = _wrapped_module, _wrapped
        _wrapped_module, _wrapped = None, None
        if module is not None and wrapped is not None:
            _hand_back(module, "_run_review_in_thread", wrapped)
