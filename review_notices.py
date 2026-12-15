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

A second wrapper, around Hermes' summary of a review
(``summarize_background_review_actions``), keeps what the review changed
in memory and skills, file by file, for the chat it ran for
(review_changes, hermes-conduit-desktop#1757). Hermes' summary itself is
left as it was.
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

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

SETTING = "memory_notifications"
_GUARD_FLAG = "__conduit_review_notices__"

_lock = threading.Lock()
# The module this load wrapped, and (Hermes' own function, this load's wrapper)
_wrapped_module: Any = None
_wrapped: Optional[tuple[Callable[..., Any], Callable[..., Any]]] = None
_unread_count = 0
# The summary's wrapper, as (Hermes' own function, this load's wrapper).
_wrapped_summary: Optional[tuple[Callable[..., Any], Callable[..., Any]]] = None
# The agent whose review runs on this thread, for the summary's wrapper. One
# for every load of the plugin, kept in sys.modules as on_duty keeps its lists:
# a review that started under one load's wrapper may be summed up by another's.
REVIEWING = "conduit_push_reviewing_agent"


def _shared_reviewing() -> threading.local:
    # setdefault, as on_duty and forks publish theirs: two loads at once keep the one that won.
    fresh = types.ModuleType(REVIEWING)
    fresh.local = threading.local()
    held = sys.modules.setdefault(REVIEWING, fresh)
    # A 0.271.0 load published its holder before attaching the local: take that one's, or give it ours.
    if getattr(held, "local", None) is None:
        held.__dict__.setdefault("local", fresh.local)
    return held.local


_reviewing = _shared_reviewing()
# Every load's wrapper on duty, so the live setting lasts as long as any load does (on_duty, notifier#1175).
ON_DUTY = "conduit_push_review_notice_wrappers"
SUMMARY_ON_DUTY = "conduit_push_review_summary_wrappers"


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


# room_memory.py and review_changes.py, when this module is loaded on its own (the tests).
ROOM_MEMORY_MODULE = "conduit_push_room_memory"
REVIEW_CHANGES_MODULE = "conduit_push_review_changes"


def _sibling(name: str, module_name: str) -> Any:
    """A plugin module: the plugin's own, or loaded by path beside this file
    when this module was."""
    try:
        return importlib.import_module(f".{name}", __package__) if __package__ else _by_path(name, module_name)
    except ImportError:
        return _by_path(name, module_name)


def _by_path(name: str, module_name: str) -> Any:
    module = sys.modules.get(module_name)
    if module is None:
        spec = importlib.util.spec_from_file_location(module_name, Path(__file__).resolve().with_name(f"{name}.py"))
        if spec is None or spec.loader is None:
            raise ImportError(f"{name}.py is missing")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    return module


def _room_memory() -> Any:
    return _sibling("room_memory", ROOM_MEMORY_MODULE)


def _review_changes() -> Any:
    return _sibling("review_changes", REVIEW_CHANGES_MODULE)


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
        before = getattr(_reviewing, "agent", None)
        _reviewing.agent = agent
        try:
            return original(agent, *fenced[0], **fenced[1])
        finally:
            _reviewing.agent = before

    functools.update_wrapper(run_review_in_thread, original)
    setattr(run_review_in_thread, _GUARD_FLAG, True)
    return run_review_in_thread


def _keep_changes(agent: Any, review_messages: Any, prior_snapshot: Any, actions: list) -> None:
    """Keeps what the review changed, for the chat it ran for."""
    module = _review_changes()
    changes = module.changes_from(review_messages, prior_snapshot)
    if not changes:
        return
    from hermes_constants import get_hermes_home

    try:
        from tools.memory_tool import get_memory_dir

        memory_dir = get_memory_dir()
    except Exception:  # noqa: BLE001 - where Hermes keeps it by default
        memory_dir = Path(get_hermes_home()) / "memories"
    try:
        from tools.skill_manager_tool import _find_skill
    except Exception:  # noqa: BLE001 - an older Hermes: the skill's file isn't named
        _find_skill = None
    # The files are where the review's tools wrote them, in this thread's profile.
    changes = module.with_paths(changes, memory_dir, _find_skill)
    found, home = _session_home(agent)
    module.ReviewChanges(home if found and home else get_hermes_home()).record(
        getattr(agent, "session_id", ""), actions, changes)


def _summarize(original: Callable[..., Any]) -> Callable[..., Any]:
    def summarize_background_review_actions(*args: Any, **kwargs: Any) -> Any:
        # Hermes' call is passed on as made, so a renamed parameter never costs the summary.
        actions = original(*args, **kwargs)
        agent = getattr(_reviewing, "agent", None)
        # A review that shows nothing (the setting is off, or nothing changed) has no card to list them under.
        if agent is not None and actions:
            try:
                review_messages = args[0] if args else kwargs.get("review_messages")
                prior_snapshot = args[1] if len(args) > 1 else kwargs.get("prior_snapshot")
                _keep_changes(agent, review_messages, prior_snapshot, list(actions))
            except Exception:  # noqa: BLE001 - never lose Hermes' summary over the list
                logger.debug("conduit_push: couldn't keep what the review changed", exc_info=True)
        return actions

    functools.update_wrapper(summarize_background_review_actions, original)
    setattr(summarize_background_review_actions, _GUARD_FLAG, True)
    return summarize_background_review_actions


def _install_summary(background_review: Any) -> None:
    global _wrapped_summary
    own = getattr(background_review, "summarize_background_review_actions", None)
    while callable(own) and getattr(own, _GUARD_FLAG, False):
        own = getattr(own, "__wrapped__", None)
    if not callable(own):
        logger.info("conduit_push: Hermes' background review has no summarize_background_review_actions, so "
                    "Conduit can't list what a review changed")
        return
    wrapper = _summarize(own)
    on_duty.put_on(SUMMARY_ON_DUTY, background_review, "summarize_background_review_actions", wrapper)
    _wrapped_summary = (own, wrapper)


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
        on_duty.put_on(ON_DUTY, background_review, "_run_review_in_thread", wrapper)
        _wrapped_module, _wrapped = background_review, (own, wrapper)
        _install_summary(background_review)
        return True


def uninstall() -> None:
    """Takes this load's wrapper off duty (the plugin unloads): another load's
    takes over, else Hermes' own function goes back (on_duty)."""
    global _wrapped_module, _wrapped, _wrapped_summary
    with _lock:
        module, wrapped, summary = _wrapped_module, _wrapped, _wrapped_summary
        _wrapped_module, _wrapped, _wrapped_summary = None, None, None
        if module is not None and wrapped is not None:
            on_duty.hand_back(ON_DUTY, module, "_run_review_in_thread", *wrapped)
        if module is not None and summary is not None:
            on_duty.hand_back(SUMMARY_ON_DUTY, module, "summarize_background_review_actions", *summary)
