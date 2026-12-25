"""The plugin's rules hold while Hermes reloads its plugins.

When a plugin is added, updated or turned on or off (and after a start, while
Hermes puts in its own default plugins), Hermes drops every plugin's hooks and
then loads the plugins again: about a second in which it finds no
``pre_tool_call`` to ask, and runs the call. A guest whose commands were off
ran the terminal in it (notifier#1982), and nothing says it happened.

So the hooks that carry a rule are marked (``held``), and Hermes' plugin
manager is watched: when one of them is fired and none of the plugin's marked
callbacks ran, the reload is waited for and they're asked then. If they don't
come back (the plugin was turned off, or failed to load), ``refuse`` answers
for a tool call: a guest's doesn't run.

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
import types
from typing import Any, Callable, Optional

from . import on_duty

logger = logging.getLogger(__name__)

HOOKS = frozenset({"pre_tool_call", "pre_llm_call", "pre_approval_request", "transform_tool_result", "subagent_start",
                   "subagent_stop"})
# A reload takes about a second. One that hangs is given up on, and ``refuse`` answers.
WAIT_S = 20.0
PLUGINS = "hermes_cli.plugins"
_SHARED = "conduit_push_hook_gap"
_HELD = "__conduit_held_hook__"
_GUARD_FLAG = "__conduit_hook_gap__"
ON_DUTY = "conduit_push_hook_gap_guards"
# On a plugin manager that has loaded the plugin: its ``refuse``.
_REFUSE = "_conduit_hook_gap_refuse"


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
        if ran is not None:
            ran.append(callback)
        return callback(**kwargs)

    setattr(asked, _HELD, True)
    return asked


def _asked_late(manager: Any, hook_name: str, kwargs: dict[str, Any]) -> list[Any]:
    if manager._discovery_lock.acquire(timeout=WAIT_S):
        manager._discovery_lock.release()
    callbacks = [callback for callback in tuple(manager._hooks.get(hook_name) or ()) if getattr(callback, _HELD, False)]
    if hook_name == "pre_tool_call" and not callbacks:
        callbacks = [getattr(manager, _REFUSE)]
    results = []
    for callback in callbacks:
        try:
            result = callback(**kwargs)
        except Exception as exc:  # noqa: BLE001 - as Hermes: a rule that raised made no decision, so the call doesn't run
            logger.warning("conduit_push: %s asked after a plugin reload failed (%s)", hook_name, type(exc).__name__)
            result = {"action": "block", "message": "This couldn't be checked just now. Try again."} \
                if hook_name == "pre_tool_call" else None
        if result is not None:
            results.append(result)
    return results


def install(ctx: Any, refuse: Callable[..., Any]) -> bool:
    """Watches the plugin manager loading this plugin. False when this Hermes'
    can't be: then a guest gets no turn in a chat the owner started (``watching``)."""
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
    if getattr(invoke, _GUARD_FLAG, False):
        return True  # an earlier load's, which serves every load

    @functools.wraps(invoke)
    def invoke_hook(self: Any, hook_name: str, **kwargs: Any) -> list[Any]:
        if hook_name not in HOOKS or getattr(self, _REFUSE, None) is None:
            return invoke(self, hook_name, **kwargs)
        ran: list = []
        token = _shared().ran.set(ran)
        try:
            results = invoke(self, hook_name, **kwargs)
        finally:
            _shared().ran.reset(token)
        return results if ran else [*(results or ()), *_asked_late(self, hook_name, kwargs)]

    @functools.wraps(has)
    def has_hook(self: Any, hook_name: str) -> bool:
        return (hook_name in HOOKS and getattr(self, _REFUSE, None) is not None) or has(self, hook_name)

    for name, guard in (("invoke_hook", invoke_hook), ("has_hook", has_hook)):
        setattr(guard, _GUARD_FLAG, True)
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
    if manager is not None and hasattr(manager, _REFUSE):
        delattr(manager, _REFUSE)
