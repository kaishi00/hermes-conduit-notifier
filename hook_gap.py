"""The plugin's rules hold while Hermes reloads its plugins.

When a plugin is added, updated or turned on or off (and after a start, while
Hermes puts in its own default plugins), Hermes drops every plugin's hooks and
then loads the plugins again: about a second in which it finds no
``pre_tool_call`` to ask, and runs the call. A guest whose commands were off
ran the terminal in it (notifier#1982), and nothing says it happened. Since the
2026-12-30 canary Hermes asks the hooks it had until the reload ends; this stays
for older ones, and for a plugin that doesn't come back.

So the hooks that carry a rule are marked (``held``), and Hermes' plugin
manager is watched: when one of them is fired and none of the plugin's marked
callbacks ran, the reload is waited for and they're asked then. If they don't
come back (the plugin was turned off, or failed to load), ``refuse`` answers
for a tool call: a guest's doesn't run. What else a guest's turn needs then is in
``gone``, by hook: their approval is still theirs alone, and a search that was
already running shows them nobody's private chat (notifier#1992). Guests go on
writing until Hermes restarts, since the lane is in its dashboard.

Hermes also passes over a callback that is there: one that took too long is left
running, and for a minute it isn't asked again (``plugins.hook_callback_timeout``).
That is no reload, and asking then would run the slow callback on the call's own
thread, once more for every call (notifier#2005). A tool call Hermes blocked is
left at that, and a past-chat search whose check never ended is answered by
``unchecked``. A turn's start is still asked: it comes once a turn, and carries a
room's sharing rules and whether a guest may still write. Each is given ``LATE_S``.

Unlike the plugin's other guards this one isn't taken off when the plugin
unloads: that is when it's needed. One serves every load in the process.

``kept`` holds what a reload must not forget, for every load of the plugin in
this process: whose the running turns and helpers are.
"""

from __future__ import annotations

import contextvars
import functools
import importlib
import logging
import sys
import threading
import types
from typing import Any, Callable, Optional

from . import on_duty

logger = logging.getLogger(__name__)

HOOKS = frozenset({"pre_tool_call", "pre_llm_call", "pre_approval_request", "transform_tool_result", "subagent_start",
                   "subagent_stop"})
# A reload takes about a second. One that hangs is given up on, and ``refuse`` answers.
WAIT_S = 20.0
# How long a turn's start is waited for when it's asked here: Hermes' own default.
LATE_S = 30.0
PLUGINS = "hermes_cli.plugins"
_SHARED = "conduit_push_hook_gap"
_HELD = "__conduit_held_hook__"
_GUARD_FLAG = "__conduit_hook_gap__"
# Raised when the guard changes, so an update loaded without a restart puts the new one on.
_GUARD = 3
ON_DUTY = "conduit_push_hook_gap_guards"
# On a plugin manager that has loaded the plugin: its ``refuse``.
_REFUSE = "_conduit_hook_gap_refuse"
# And what answers for a tool result it had no time to check.
_UNCHECKED = "_conduit_hook_gap_unchecked"
# And, by hook, what is asked in place of the plugin's own rules while they're gone. Tool calls have ``refuse``.
_GONE = "_conduit_hook_gap_gone"


def _shared() -> Any:
    """One holder for the process, whichever load made it."""
    fresh = types.ModuleType(_SHARED)
    fresh.kept, fresh.ran = {}, contextvars.ContextVar("conduit_push_held_hooks_ran", default=None)
    return sys.modules.setdefault(_SHARED, fresh)


def kept(name: str, make: Callable[[], Any]) -> Any:
    """What every load of the plugin in this process shares under ``name``."""
    return _shared().kept.setdefault(name, make())


def held(callback: Callable[..., Any]) -> Callable[..., Any]:
    """``callback`` for a hook in ``HOOKS``, saying when it was asked."""
    @functools.wraps(callback)
    def asked(**kwargs: Any) -> Any:
        ran = _shared().ran.get()
        if ran is None:
            return callback(**kwargs)
        ask: dict[str, Any] = {}
        ran.append(ask)
        ask["answer"] = callback(**kwargs)
        return ask["answer"]

    setattr(asked, _HELD, True)
    return asked


def _held_by(manager: Any, hook_name: str) -> list[Callable[..., Any]]:
    return [callback for callback in tuple(manager._hooks.get(hook_name) or ()) if getattr(callback, _HELD, False)]


def _blocked(results: Any) -> bool:
    """Whether Hermes won't run this tool call whatever else is answered: a block wins over every other answer."""
    return any(isinstance(result, dict) and result.get("action") == "block" and isinstance(result.get("message"), str)
               and result["message"] for result in results or ())


def _unheard(ran: list, results: Any, unchecked: Callable[[], Any]) -> Any:
    """What a rule Hermes didn't wait for would have said: its answer when it came just too late, else
    ``unchecked``'s. None when each was heard. An older load's asks say only that they were made: they count as heard."""
    asks = [ask for ask in ran if isinstance(ask, dict)]
    if not ran or any("answer" not in ask for ask in asks):
        return unchecked()
    return next((ask["answer"] for ask in asks if ask["answer"] is not None
                 and not any(result is ask["answer"] for result in results or ())), None)


def _in_time(callback: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    """The callback's answer, on a thread with this call's context as Hermes runs it; None past LATE_S, when it's
    left running."""
    answers: list = []
    raised: list = []

    def run() -> None:
        try:
            answers.append(callback(**kwargs))
        except Exception as exc:  # noqa: BLE001 - raised again below, on the call's thread
            raised.append(exc)

    thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), name="conduit-late-hook", daemon=True)
    thread.start()
    thread.join(LATE_S)
    if raised:
        raise raised[0]
    if not answers:
        logger.warning("conduit_push: a turn's start wasn't checked within %.0f s", LATE_S)
    return answers[0] if answers else None


def _asked_late(manager: Any, hook_name: str, kwargs: dict[str, Any]) -> list[Any]:
    if manager._discovery_lock.acquire(timeout=WAIT_S):
        manager._discovery_lock.release()
    callbacks = _held_by(manager, hook_name)
    if not callbacks:
        # A profile whose copy of the plugin is older has only ``refuse``.
        gone = {**getattr(manager, _GONE, {}), "pre_tool_call": getattr(manager, _REFUSE)}
        callbacks = [gone[hook_name]] if hook_name in gone else []
    results = []
    for callback in callbacks:
        try:
            result = _in_time(callback, kwargs) if hook_name == "pre_llm_call" else callback(**kwargs)
        except Exception as exc:  # noqa: BLE001 - as Hermes: a rule that raised made no decision, so the call doesn't run
            logger.warning("conduit_push: %s asked after a plugin reload failed (%s)", hook_name, type(exc).__name__)
            result = {"action": "block", "message": "This couldn't be checked just now. Try again."} \
                if hook_name == "pre_tool_call" else None
        if result is not None:
            results.append(result)
    return results


def install(ctx: Any, refuse: Callable[..., Any], unchecked: Callable[..., Any],
            gone: dict[str, Callable[..., Any]]) -> bool:
    """Watches the plugin manager loading this plugin. False when this Hermes'
    can't be: then a guest gets no turn in a chat the owner started (``watching``).
    ``unchecked`` answers at once, on the call's own thread: nothing slow goes in it."""
    manager = getattr(ctx, "_manager", None)
    try:
        owner = importlib.import_module(PLUGINS).PluginManager
        invoke, has = owner.invoke_hook, owner.has_hook
        if (not isinstance(manager, owner) or not isinstance(manager._hooks, dict)
                or not callable(manager._discovery_lock.acquire)):
            raise TypeError("another shape of plugin manager")
    except Exception as exc:  # noqa: BLE001 - not in Hermes' process, or an older Hermes
        logger.info("conduit_push: plugin reloads aren't watched on this Hermes (%s)", type(exc).__name__)
        return False
    setattr(manager, _REFUSE, refuse)
    setattr(manager, _UNCHECKED, unchecked)
    setattr(manager, _GONE, gone)
    if getattr(invoke, _GUARD_FLAG, 0) >= _GUARD:
        return True  # an earlier load's, which serves every load
    if getattr(invoke, _GUARD_FLAG, False):
        # An older version's: this one takes its place, around Hermes' own.
        invoke, has = invoke.__wrapped__, has.__wrapped__

    @functools.wraps(invoke)
    def invoke_hook(self: Any, hook_name: str, **kwargs: Any) -> list[Any]:
        if hook_name not in HOOKS or getattr(self, _REFUSE, None) is None:
            return invoke(self, hook_name, **kwargs)
        ran: list = []
        there = _held_by(self, hook_name)
        token = _shared().ran.set(ran)
        try:
            results = invoke(self, hook_name, **kwargs)
        finally:
            _shared().ran.reset(token)
        if not ran and hook_name == "pre_tool_call" and _blocked(results):
            return results
        # A profile whose copy of the plugin is older has no ``unchecked``: its rules are asked, as before.
        unchecked = hook_name == "transform_tool_result" and hasattr(self, _UNCHECKED)
        # Every load holds its callbacks anew: the same ones before and after means none was loading in
        # between, so Hermes had them and passed them over.
        if not ran and not (unchecked and there and there == _held_by(self, hook_name)):
            late = _asked_late(self, hook_name, kwargs)
            # Hermes takes the first answer for a result: the rule's, not another plugin's.
            return [*late, *(results or ())] if hook_name == "transform_tool_result" else [*(results or ()), *late]
        if not unchecked:
            return results
        answer = _unheard(ran, results, lambda: getattr(self, _UNCHECKED)(**kwargs))
        if answer is None and results and getattr(self, _UNCHECKED)(**kwargs) is not None:
            # A past-chat search that was checked: what was taken out stays out when another plugin, loaded before
            # this one, answered too. Other results keep the order the plugins are in.
            answer = next((ask["answer"] for ask in ran if isinstance(ask, dict) and ask.get("answer") is not None
                           and ask["answer"] is not results[0]), None)
        return results if answer is None else [answer, *(results or ())]  # first: Hermes takes the first answer

    @functools.wraps(has)
    def has_hook(self: Any, hook_name: str) -> bool:
        return (hook_name in HOOKS and getattr(self, _REFUSE, None) is not None) or has(self, hook_name)

    for name, guard in (("invoke_hook", invoke_hook), ("has_hook", has_hook)):
        setattr(guard, _GUARD_FLAG, _GUARD)
        on_duty.put_on(ON_DUTY, owner, name, guard)
    return True


def watching() -> bool:
    """Whether this profile's plugin manager is watched, and has the plugin's
    rules to ask now (waiting out a reload): a plugin turned off has none."""
    try:
        plugins = importlib.import_module(PLUGINS)
        manager = plugins.get_plugin_manager()
        if getattr(manager, _REFUSE, None) is None \
                or not getattr(plugins.PluginManager.invoke_hook, _GUARD_FLAG, False):
            return False
        if manager._discovery_lock.acquire(timeout=WAIT_S):
            manager._discovery_lock.release()
        return all(any(getattr(callback, _HELD, False) for callback in tuple(manager._hooks.get(name) or ()))
                   for name in ("pre_tool_call", "pre_llm_call", "pre_approval_request"))
    except Exception:  # noqa: BLE001 - can't tell: not held
        return False


def uninstall(manager: Optional[Any] = None) -> None:
    """For tests: Hermes' own methods back, and ``manager`` no longer watched."""
    owner = getattr(sys.modules.get(PLUGINS), "PluginManager", None)
    for name in ("invoke_hook", "has_hook"):
        guard = getattr(owner, name, None)
        if getattr(guard, _GUARD_FLAG, False):
            on_duty.hand_back(ON_DUTY, owner, name, guard.__wrapped__, guard)
    for name in (_REFUSE, _UNCHECKED, _GONE):
        if manager is not None and hasattr(manager, name):
            delattr(manager, name)
