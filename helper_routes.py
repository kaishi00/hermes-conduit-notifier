"""The compaction helper's last fallback reaches the chat's own endpoint, and
Grok 4.7 takes a reasoning setting.

When every helper Hermes has for a summary fails, it falls back to the chat's
own model (agent/auxiliary_client.py, ``_try_main_agent_model_fallback``). For
a chat on a custom endpoint (a ``custom_providers`` entry, reported as plain
"custom") it asks ``resolve_provider_client("custom", model)`` with no base
URL and no runtime, so Hermes guesses: the default custom endpoint, then the
first provider with a key. On Eric's server that was Gemini, asked for
StepFun's step-3.7-flash: a 404 on every compaction, and lcm-x stopped
summarising for five minutes each time (2026-12-03). So that one call gets
the chat's own runtime (its base URL and key), as Hermes' other aux paths
already pass it (#45472); with no runtime bound, the base URL config.yaml
names. Any other call is left as Hermes makes it.

Hermes' list of Grok models that accept ``reasoning.effort``
(agent/model_metadata.py, ``_GROK_EFFORT_CAPABLE_PREFIXES``) stops at
grok-4.6, so a chat on grok-4.7 never sends the reasoning level its settings
ask for. grok-4.7 takes low, medium and high (checked against xAI on Eric's
server, 2026-12-03; it refuses "none", which the ladder Hermes uses for it
doesn't have), so it joins the list.
"""

from __future__ import annotations

import contextvars
import functools
import importlib
import logging
import sys
import threading
import types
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

CLIENT = "agent.auxiliary_client"
METADATA = "agent.model_metadata"
FALLBACK = "_try_main_agent_model_fallback"
RESOLVE = "resolve_provider_client"
GROK_PREFIXES = "_GROK_EFFORT_CAPABLE_PREFIXES"
GROK_47 = "grok-4.7"
_GUARD_FLAG = "__conduit_helper_routes__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_helper_routes_guards"
# Which loads still want grok-4.7 on Hermes' list, shared by every load in the
# process (each profile's load has its own module state): the list goes back
# as Hermes had it only when the last of them unloads.
GROK_HOLDER = "conduit_push_helper_routes_grok"

_in_fallback: contextvars.ContextVar[bool] = contextvars.ContextVar("conduit_main_fallback", default=False)
_lock = threading.Lock()
_installed: list[tuple[Any, str, Any, Any]] = []
_grok: list[Any] = []


def _main_route(client: Any) -> dict[str, Any]:
    """What a bare "custom" call needs to reach the chat's own endpoint:
    the live runtime when it names a base URL, else config.yaml's."""
    try:
        runtime = getattr(client, "_RUNTIME_MAIN_CONTEXT", None)
        runtime = runtime.get(None) if runtime is not None else None
        if isinstance(runtime, dict) and str(runtime.get("base_url") or "").strip():
            return {"main_runtime": runtime}
        read = getattr(client, "_read_main_base_url", None)
        base_url = read() if callable(read) else ""
    except Exception:  # noqa: BLE001 - an unreadable route leaves Hermes' own call alone
        logger.debug("conduit_push: couldn't read the chat's own route", exc_info=True)
        return {}
    return {"explicit_base_url": base_url} if str(base_url or "").strip() else {}


def _fallback_guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def fallback(*args: Any, **kwargs: Any) -> Any:
        token = _in_fallback.set(True)
        try:
            return own(*args, **kwargs)
        finally:
            _in_fallback.reset(token)

    functools.update_wrapper(fallback, own)
    setattr(fallback, _GUARD_FLAG, True)
    return fallback


def _resolve_guard(client: Any, own: Callable[..., Any]) -> Callable[..., Any]:
    def resolve(provider: Any = None, *args: Any, **kwargs: Any) -> Any:
        if (_in_fallback.get() and str(provider or "").strip().lower() == "custom" and not args
                and not kwargs.get("explicit_base_url") and not kwargs.get("main_runtime")):
            kwargs.update(_main_route(client))
        return own(provider, *args, **kwargs)

    functools.update_wrapper(resolve, own)
    setattr(resolve, _GUARD_FLAG, True)
    return resolve


def _wrap(module: Any, name: str, make: Callable[[Callable[..., Any]], Callable[..., Any]]) -> bool:
    own = getattr(module, name, None)
    # A guard an earlier load of the plugin left behind wraps Hermes' own.
    while callable(own) and getattr(own, _GUARD_FLAG, False):
        own = getattr(own, "__wrapped__", None)
    if not callable(own):
        logger.info("conduit_push: this Hermes has no %s.%s; left as Hermes has it", module.__name__, name)
        return False
    guard = make(own)
    on_duty.put_on(ON_DUTY, module, name, guard)
    _installed.append((module, name, own, guard))
    return True


def _grok_holder() -> Any:
    """The process's one record of which loads want grok-4.7 on Hermes'
    list, put up in one step (sys.modules.setdefault) so two loads arming at
    once share it, as on_duty's holders are."""
    fresh = types.ModuleType(GROK_HOLDER)
    fresh.lock, fresh.loads, fresh.metadata, fresh.before = threading.Lock(), set(), None, None
    held = sys.modules.setdefault(GROK_HOLDER, fresh)
    if held is not fresh and (getattr(held, "lock", None) is None or not isinstance(getattr(held, "loads", None), set)):
        # An older load's record (0.226.4's has no lock): keep who's counted and
        # Hermes' list as it was, add what's missing, under the process's lock.
        with on_duty._arming_lock():
            if not isinstance(getattr(held, "loads", None), set):
                held.loads, held.metadata, held.before = set(), None, None
            if getattr(held, "lock", None) is None:
                held.lock = fresh.lock
    return held


def _add_grok_47() -> bool:
    try:
        metadata = importlib.import_module(METADATA)
    except Exception:  # noqa: BLE001 - not in Hermes' process
        return False
    holder = _grok_holder()
    with holder.lock:
        if holder.loads and holder.metadata is metadata:
            holder.loads.add(id(_grok))  # another load put it on: this one wants it too
            _grok.append(holder)
            return True
        prefixes = getattr(metadata, GROK_PREFIXES, None)
        if not isinstance(prefixes, tuple) or any(GROK_47.startswith(prefix) for prefix in prefixes):
            return False  # not this Hermes' shape, or it knows grok-4.7 already
        holder.metadata, holder.before, holder.loads = metadata, prefixes, {id(_grok)}
        setattr(metadata, GROK_PREFIXES, prefixes + (GROK_47,))
        _grok.append(holder)
        return True


def install() -> bool:
    """Puts on what this Hermes needs, once per load (the grok-4.7 record is
    one for the process). False when it needs neither (or isn't here: the
    relay, tests, the CLI)."""
    with _lock:
        if _installed or _grok:
            return True
        grok = _add_grok_47()
        try:
            client = importlib.import_module(CLIENT)
        except Exception:  # noqa: BLE001 - not in Hermes' process
            logger.debug("conduit_push: no Hermes auxiliary client to route", exc_info=True)
            return grok
        if not callable(getattr(client, FALLBACK, None)):
            return grok
        if _wrap(client, FALLBACK, _fallback_guard):
            _wrap(client, RESOLVE, lambda own: _resolve_guard(client, own))
        return bool(_installed or _grok)


def uninstall() -> None:
    """Takes this load's guards off duty (the plugin unloads): another load's
    take over, else Hermes' own go back (on_duty); Grok's list as it was
    once no load wants grok-4.7 on it."""
    with _lock:
        while _installed:
            module, name, own, guard = _installed.pop()
            on_duty.hand_back(ON_DUTY, module, name, own, guard)
        while _grok:
            holder = _grok.pop()
            with holder.lock:
                holder.loads.discard(id(_grok))
                if not holder.loads and holder.metadata is not None:
                    setattr(holder.metadata, GROK_PREFIXES, holder.before)
                    holder.metadata = holder.before = None
