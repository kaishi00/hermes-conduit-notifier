"""An old Bot Chat on the gateway is a desktop chat, like every chat Conduit makes (hermes-conduit FEATURE_MAP "Shared browser").

On the gateway's own listener (the Webapp) Hermes fixes what a chat is when it
creates or adopts it: its policy's ``source`` and ``platform``. A chat on its
desktop surface (``gui``, platform ``desktop``) is offered the desktop's own
tools (the ``desktop_ui`` toolset: ``desktop_preview`` and ``drive_preview``,
which Conduit for desktop's shared browser answers, and ``catalog``); a
terminal chat (``tui``) is refused them by name: "needs a desktop-app session
with a GUI surface ... This session has none".

Every chat Conduit creates says ``gui``. A Bot Chat from before the gateway
owned sessions does not: its stored row says ``tui`` (the plugin and Hermes'
bot relay opened it natively), Hermes adopts a row under the label it carries
(``session_rules.legacy_local.legacy_creation_source``), and every later open
re-derives the chat's tools from that same label. So the one chat a bot's
owner talks to most was the one chat where the shared browser could not work,
and the bot told its owner a page had to be open first (Eric, 2026-11-29).

Hermes re-reads a local chat's settings each time a client opens it
(``gateway.session_policy_refresh._prepare``), and takes the Bot Chat's part of
that from ``gateway.session_local_migration.follow_bot_chat``, off the module
at each open. The plugin wraps that one function: for the profile's Bot Chat
whose policy is still a terminal chat's, with no toolsets picked at launch,
what it returns says ``gui`` and ``desktop``. Hermes then derives the tools for
that surface and commits the policy itself, as the chat's next generation,
under its own rules (only while the chat is idle; a busy chat is tried again
at the next open). Nothing is written by the plugin, and a chat made in a
terminal on purpose (any chat that is not the Bot Chat) stays a terminal chat.

On ``hermes dashboard`` nothing is frozen: the chat takes its surface from the
client that opens it, and Conduit and the plugin both say ``desktop``.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import logging
import sys
import threading
import types
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)
_lock = threading.Lock()

_GUARD_FLAG = "__conduit_bot_chat_desktop__"
TITLE = "Bot Chat"
# Hermes' labels: the policy source of a terminal chat and of a desktop chat.
TERMINAL, DESKTOP = "tui", "gui"

# The module this load wrapped, and (Hermes' own function, this load's wrapper)
_wrapped_module: Any = None
_wrapped: Optional[tuple[Callable[..., Any], Callable[..., Any]]] = None
# Every load's wrapper still on duty, oldest first, kept outside this module: a gateway that serves
# several profiles can load the plugin once for each, and the newest load's wrapper is the one on Hermes'
# module. When that load goes, the one before it takes over, so the repair lasts as long as any load does.
_SHARED = "conduit_push_bot_chat_desktop"


def _on_duty() -> tuple[Any, list]:
    """``(lock, wrappers)``, one pair for the process. ``wrappers`` holds ``(module, wrapper)``.

    The holder is published with both already on it, in one step, so two loads installing at once on the
    process's first use share one list (notifier#1175)."""
    fresh = types.ModuleType(_SHARED)
    fresh.lock, fresh.wrappers = threading.Lock(), []
    holder = sys.modules.setdefault(_SHARED, fresh)
    # An older load's holder may lack one of the pair: add what's missing, keeping wrappers already on duty.
    if not isinstance(getattr(holder, "wrappers", None), list):
        holder.wrappers = fresh.wrappers
    if getattr(holder, "lock", None) is None:
        holder.lock = fresh.lock
    return holder.lock, holder.wrappers


def _is_bot_chat(migration: Any, authority: Any, session_id: Any) -> bool:
    """Hermes' own rule (``follow_bot_chat``): the row is a Bot Chat's, or a later segment of the
    conversation that carries the title (compression moves it on)."""
    store = migration.authority_persistence(authority)
    if migration.bot_chat_row(store.sessions.get(session_id)):
        return True
    titled = store.sessions.get_by_title(TITLE)
    return titled is not None and titled.session_id in store.bindings.conversation_ids(session_id)


def as_desktop(policy: Any, platform: str, bot_chat: Callable[[], bool]) -> Any:
    """*policy* as a desktop chat's when it is a Bot Chat's terminal policy, else *policy* itself.

    A launch that picked its toolsets, an editor's chat and a launch that ignores the profile keep theirs:
    Hermes re-derives nothing for them, so the label alone would change no tool."""
    if getattr(policy, "source", None) != TERMINAL or getattr(policy, "platform", None) != TERMINAL:
        return policy
    if getattr(policy, "ignore_user_config", False) or getattr(policy, "editor_mcp_json", None) is not None:
        return policy
    request = json.loads(policy.request_json)
    if not isinstance(request, dict) or "toolsets" in request:
        return policy
    if not bot_chat():
        return policy
    return dataclasses.replace(policy, source=DESKTOP, platform=platform)


def _build(original: Callable[..., Any], migration: Any) -> Callable[..., Any]:
    def follow_bot_chat(authority: Any, session_id: Any, policy: Any, *args: Any, **kwargs: Any) -> Any:
        followed = original(authority, session_id, policy, *args, **kwargs)
        try:
            from gateway.session_policy import SURFACES
            relabelled = as_desktop(followed, SURFACES[DESKTOP], lambda: _is_bot_chat(migration, authority, session_id))
        except Exception:  # noqa: BLE001 - the chat opens as Hermes had it
            logger.warning("conduit_push: couldn't tell whether %s is a Bot Chat to give the desktop's tools; "
                           "it opens as Hermes had it", session_id, exc_info=True)
            return followed
        if relabelled is not followed:
            logger.info("conduit_push: Bot Chat %s was carried over as a terminal chat; it opens as a desktop "
                        "chat from now on, so it has the desktop's tools (the shared browser)", session_id)
        return relabelled

    functools.update_wrapper(follow_bot_chat, original)
    setattr(follow_bot_chat, _GUARD_FLAG, True)
    return follow_bot_chat


def install() -> bool:
    """Wraps Hermes' Bot Chat follow, once per process. False when this Hermes has none to wrap (before the
    Webapp, where nothing is frozen)."""
    global _wrapped_module, _wrapped
    with _lock:
        if _wrapped_module is not None:
            return True
        try:
            from gateway import session_local_migration as migration
        except Exception:  # noqa: BLE001 - a Hermes before the gateway owned sessions, or none (tests)
            logger.debug("conduit_push: no Hermes Bot Chat follow to wrap", exc_info=True)
            return False
        own = getattr(migration, "follow_bot_chat", None)
        # A wrapper an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own) or not all(callable(getattr(migration, name, None))
                                        for name in ("bot_chat_row", "authority_persistence")):
            logger.warning("conduit_push: this Hermes follows a Bot Chat another way, so one carried over as a "
                           "terminal chat keeps no desktop tools (the shared browser won't work in it)")
            return False
        wrapper = _build(own, migration)
        shared, wrappers = _on_duty()
        with shared:
            wrappers.append((migration, wrapper))
            migration.follow_bot_chat = wrapper
        _wrapped_module, _wrapped = migration, (own, wrapper)
        return True


def uninstall() -> None:
    """Takes this load's wrapper off duty (the plugin unloads). When it was the one on Hermes' module, the
    newest wrapper another load still has on duty takes its place, else Hermes' own function goes back."""
    global _wrapped_module, _wrapped
    with _lock:
        module, wrapped = _wrapped_module, _wrapped
        _wrapped_module, _wrapped = None, None
        if module is None or wrapped is None:
            return
        shared, wrappers = _on_duty()
        with shared:
            wrappers[:] = [entry for entry in wrappers if not (isinstance(entry, tuple) and entry[1] is wrapped[1])]
            if getattr(module, "follow_bot_chat", None) is wrapped[1]:
                # Only a wrapper built for this same module, around the same Hermes function, takes over: one
                # left from a module Hermes has since replaced would call the old function (notifier#1175).
                heirs = [wrapper for entry in wrappers if isinstance(entry, tuple)
                         for owner, wrapper in [entry]
                         if owner is module and getattr(wrapper, "__wrapped__", None) is wrapped[0]]
                module.follow_bot_chat = heirs[-1] if heirs else wrapped[0]
