"""Hermes lifecycle observer for Conduit push notifications."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

from hermes_constants import get_hermes_home

from . import (pulse_asks, explicit_progress, bot_chat_adopt, bot_chat_desktop, browser_look, device_asks, call_tool, carried_display, carried_rows, call_watches, calls, chat_done_tool, chat_mute, chat_on_screen, clarify_loop, client, compacting_shown, compaction_skip, conduit_first, conduit_here, cron_bot_chat, cron_push_outcomes, cron_recovery_scope, cron_runs, goal_continuations,
               desktop_selected, dictation_vocabulary, event_routes, event_routes_tool, feed_manage_tool, feed_tool, forks, guest_admissions, guest_phone_tool, guest_reminders_tool, guest_rules, health_tool, helper_holds, helper_routes, hidden_silence, hook_gap, inbox_tool, leaked_calls, link_ask_tool, link_asks, live_activity, live_steps,
               location_tool, maps_tool, memory_scan, notifications_clear, notify_tool, page_tool, pc_control_tool, pet_say_tool, phone_tool, present_tool, profile_copies, project_pins, pulse, pulse_tag,
               quiet_turns, reactions, reply_sources, reply_speed, resume_trace, review_notices,
               room_asks, room_chats, room_cleanup, room_cutoff, room_free_busy, room_identity, room_invites, room_mute,
               room_memory, room_planner, room_posts, room_pushes, room_reach, room_rules, room_tool, standing_notes,
               push_place, room_wakeups, screen_lock, session_titles, settings_tool, show_tool, studio_tool, thread_turns, tool_dispatch, turn_surface, voice_archive,
               voice_recall_coord, work_tool)
from .session_titles import bot_name as _bot_name, title as _session_title, titled as _titled
from .client import enqueue
from .present_store import PresentStore
from .events import (approval_decision, clarification_text, clear_event, event_id, is_silent_response, plain_text, push_event,
                     without_closing_silence_marker)
from .events import chat_root as _chat_root, session_key as _event_session_key


logger = logging.getLogger(__name__)
# Whose the running turns and helpers are outlives a plugin reload, which runs in the middle of them (hook_gap.kept).
_child_sessions: set[str] = hook_gap.kept("child_sessions", set)
# Id a reported child moved to on compaction -> the id it was reported by.
_compacted_children: dict[str, str] = hook_gap.kept("compacted_children", dict)
_children_lock = hook_gap.kept("children_lock", threading.Lock)
_profile = "default"
_clarify_loop_active = False
# turn_id -> when its pre_llm_call ran (#87, time.monotonic()), oldest first.
_turn_started: dict[str, float] = {}
_turn_started_lock = threading.Lock()
# Turns that are a room lead's routing pick (_lead_routing), by turn id.
_routing_turns: dict[str, None] = {}
_MISSING = object()
MAX_TURN_STARTS = 256
# (session id, turn id) -> (its "response ready" event or None, whether it
# goes out, the grace timer, the Hermes home its turn ran in), held from
# post_llm_call until on_session_end says the turn finished.
_pending_ready: dict[tuple[str, str], tuple[Any, bool, Any, Any, Any]] = {}
_pending_lock = threading.Lock()
# on_session_end follows post_llm_call in the same finalizer, after only the
# memory sync; the grace is for a Hermes that never reports the end.
READY_GRACE_S = 120.0
# Session id -> (a token, the grace timer, its turn's Hermes home) for a turn Hermes named no id for:
# its reply can't wait for the end, but its Live Activity's end still does.
_unnamed_ends: dict[str, tuple[object, Any, Any]] = {}
# Parent session -> (its running turn's id, when it started by
# time.monotonic()): a subagent that finishes inside it is part of its reply.
_parent_turns: dict[str, tuple[str, float]] = {}
_parent_turns_lock = threading.Lock()
# Session id -> the Hermes home its last turn started in (_in_session_home).
_session_homes: dict[str, Any] = {}
# Sessions whose last turn's end was handled, until their next turn starts:
# a chat's close after that end is no stopped turn of its own (issue 820).
_ended_turns: dict[str, None] = {}
PARENT_TURN_MAX_S = 6 * 3600.0
# Predictive's fast model (dashboard/api/chats.py, PREDICT_TASK) as one of
# Hermes' helper model slots, so Conduit's Models & providers and Hermes'
# Models page can set it (hermes-conduit stage 2 of configuring Hermes).
PREDICT_TASK = "conduit_predict"
PREDICT_TASK_NAME = "Conduit predictions"
PREDICT_TASK_DESCRIPTION = ("Suggested replies and draft guesses in Conduit, when Predictive uses the fast "
                            "model. Unset, the chat's own model answers.")


def _register_predict_task(ctx: Any) -> None:
    """Lists Predictive's fast model among Hermes' helper models; an older
    Hermes without them keeps reading it from config as before."""
    try:
        ctx.register_auxiliary_task(PREDICT_TASK, display_name=PREDICT_TASK_NAME,
                                    description=PREDICT_TASK_DESCRIPTION)
    except Exception:  # noqa: BLE001 — no helper slot; config still works
        logger.debug("conduit_push: no auxiliary task for predictions", exc_info=True)


def _current_profile() -> str:
    """The profile this turn runs in (session_titles.current_profile), else
    the one this load registered for."""
    try:
        return session_titles.current_profile(_profile)
    except Exception:  # noqa: BLE001 — a push must never break the turn
        return _profile or "default"


def _tool_execution(**kwargs: Any) -> Any:
    from . import work_cells
    return work_cells.observe(kwargs, lambda: _existing_execution(**kwargs))


def _existing_execution(**kwargs: Any) -> Any:
    """The plugin's ``tool_execution`` middleware (the manifest declares one): a look at the shared
    browser's page has its picture handed to Hermes' vision and an upload into it the app's note
    (browser_look), and a clarify gets a card a backgrounded device can answer (clarify_loop)."""
    tool, args = kwargs.get("tool_name"), kwargs.get("args")
    if browser_look.is_look(tool, args) or browser_look.is_upload(tool, args):
        return browser_look.middleware(**kwargs)
    return clarify_loop.middleware(is_child_session=_is_child, **kwargs)


def register(ctx: Any) -> None:
    global _profile
    # Every tool the plugin registers is noted on its way to Hermes, so a guest's turn runs only the ones
    # guest_rules allows: a new tool is out until it's named there.
    ctx = guest_rules.naming(ctx)
    _profile = ctx.profile_name
    # Every profile that turns the plugin on runs this copy from its next
    # load (profile_copies, hermes-conduit#1538).
    _point_profiles_here()
    # What the apps wait on isn't held up behind a busy thread (thread_turns).
    thread_turns.shorten()
    # Background work belongs to this load: unloading the plugin (disable,
    # reload) stops it. A Hermes without on_unload keeps it until exit.
    client.start()
    calls.start()
    live_activity.reporter.start()
    # A chat's step follows its turn through a mid-turn compaction.
    live_steps.lineage = live_activity.compacted_from
    # Pulse (designs/proactivity.md): off unless turned on, and then only
    # the gateway process sends anything.
    pulse.register(ctx)
    _register_predict_task(ctx)
    if hasattr(ctx, "on_unload"):
        ctx.on_unload(_unload)
    # A group room's turns aren't saved into the memory provider as the
    # owner's own words (room_memory), a room with a long thread keeps
    # getting turns (room_planner), a member whose Hermes no longer accepts
    # the room fails its turn instead of holding the room up (room_cutoff),
    # a room's pass that ends doesn't keep every room's pass going
    # (room_wakeups), and disbanding a room ends its agents' hidden chats
    # here (room_cleanup).
    # A short voice memory recall gets the provider before a turn's own recall starts (issue 5032).
    # It wraps MemoryManager._prefetch_provider, inside room_memory's prefetch_all guard,
    # so a recall the room guard suppresses pays no voice wait and the guards never stack.
    voice_recall_coord.install()
    room_memory.install()
    room_planner.install()
    room_cutoff.install()
    room_wakeups.install()
    room_cleanup.install()
    # A stalled connection to a member's machine is tried again, and a failure
    # says where it stopped (room_reach).
    room_reach.install()
    # An open chat's self-improvement updates follow the setting as it is
    # now, not as it was when the chat opened (review_notices).
    review_notices.install()
    # A cron job delivered to a Bot Chat just shows its report there, no
    # turn, unless the user lets the bot act on it (cron_bot_chat).
    cron_bot_chat.install()
    # A hidden turn (Pulse's, a bot's wake) that Hermes' compaction catches
    # still goes on to the model, rather than ending on Hermes' status line
    # (compaction_skip).
    compaction_skip.install()
    # A slow session.resume says in the log where its time went (resume_trace).
    resume_trace.install()
    # A hidden turn (a bot's work update, a predictive nudge) answered with
    # only [SILENT] stays silent on Hermes' gateway, rather than becoming its
    # "needed a reply" warning (hidden_silence).
    hidden_silence.install()
    # A row a compaction keeps (a hidden work update, Pulse's turn) keeps its
    # display kind, which LCM-X dropped, and rows stored without it get it
    # back once (carried_display).
    carried_display.install()
    try:
        carried_display.start_repair([Path(get_hermes_home())])
    except Exception:  # noqa: BLE001 — new compactions are still put right
        logger.warning("conduit_push: carried rows' display repair didn't start", exc_info=True)
    # What a context engine keeps through a compaction is stored once: each
    # LCM-X compaction archived another copy of the whole chat, until a Bot
    # Chat took 20 seconds to open (carried_rows).
    carried_rows.install()
    # A reply that waits on a compaction shows it, also when the context
    # engine keeps quiet about it, as LCM-X does (compacting_shown).
    compacting_shown.install()
    # A summary that runs into compaction's deadline no longer puts the
    # chat's helper models on hold for ten minutes, and a helper on hold
    # isn't called missing (helper_holds).
    helper_holds.install()
    # The compaction helper's last fallback reaches the chat's own custom
    # endpoint instead of the first provider with a key, and grok-4.7 takes
    # its reasoning setting (helper_routes).
    helper_routes.install()
    # A cron run Hermes recovers after its process ended is delivered inside
    # its profile's secrets, as an ordinary run is, instead of failing on
    # every tick for good (cron_recovery_scope).
    cron_recovery_scope.install()
    # A standing goal's next turn waits in its chat's queue once: Hermes
    # queues a copy after every turn, even with one already waiting
    # (goal_continuations).
    goal_continuations.install()
    # A fork of a chat (the self-improvement review, /btw, Conduit's
    # predictions) shares the chat's session id: its turn is never the
    # chat's (forks).
    forks.install()
    # A Bot Chat the gateway carried over as a terminal chat opens as a
    # desktop chat, so it has the desktop's tools like every chat Conduit
    # makes: the shared browser works in it (bot_chat_desktop).
    bot_chat_desktop.install()
    # A bot's ask to act on the user's computer (Hermes' device.authorize,
    # answered only by the app there) that waits on a person tells the
    # phone where to answer it (device_asks, notifier issue 1748).
    device_asks.install()
    # Hermes' memory provider discovery never parses this plugin's code,
    # which made each dashboard plugins hub build take seconds, minutes on a
    # phone (memory_scan, hermes-conduit#1931).
    memory_scan.install()
    # The user's dictation words reach Hermes' own speech to text, every
    # recording and the live transcription socket alike (dictation_vocabulary,
    # hermes-conduit issue 4858). A Hermes without the hook only misses them.
    dictation_vocabulary.install()
    try:
        ctx.register_hook("pre_transcription", dictation_vocabulary.pre_transcription)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: pre_transcription hook unavailable; Hermes' speech to text doesn't get the "
                       "user's dictation words", exc_info=True)
    # The hooks that carry a rule are asked even while Hermes reloads its plugins (hook_gap).
    hook_gap.install(ctx, _refuse_guests, _search_unchecked, {
        "pre_llm_call": _start_without_rules, "pre_approval_request": _approval_without_rules,
        "transform_tool_result": _search_without_rules})
    ctx.register_hook("pre_tool_call", hook_gap.held(_pre_tool_call))
    ctx.register_hook("post_llm_call", _post_llm_call)
    ctx.register_hook("on_session_end", _on_session_end)
    # A chat's close also says it ended on_session_finalize, which Hermes runs
    # on its own thread, ungated: the one end a turn still running then gets
    # when Hermes skips its on_session_end (notifier issue 820).
    try:
        ctx.register_hook("on_session_finalize", _on_session_finalize)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: on_session_finalize hook unavailable; a chat closed mid-turn ends its turn "
                       "only through on_session_end", exc_info=True)
    ctx.register_hook("pre_approval_request", hook_gap.held(_pre_approval_request))
    # Pulse's outcome ledger: every tool call's outcome while Pulse is on.
    # Optional: a Hermes without the hook records nothing.
    try:
        ctx.register_hook("post_tool_call", _post_tool_call)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: post_tool_call hook unavailable; Pulse records no tool outcomes, and a quick "
                       "turn's time runs from each step's start, its hand-off without the steps' results", exc_info=True)
    ctx.register_hook("subagent_start", hook_gap.held(_subagent_start))
    ctx.register_hook("subagent_stop", hook_gap.held(_subagent_stop))
    # A call held over a restart goes out when its hold runs out (#449).
    calls.resume(_profile)
    # Hermes asks for calls itself (#449): the tool and its skill. An answered
    # approval stops its alert call; a Hermes without the hook leaves that to
    # the turn's end.
    call_tool.register(ctx, is_child=_is_child,
                       skill_path=Path(__file__).resolve().parent / "skills" / call_tool.SKILL_NAME / "SKILL.md")
    # Scheduled checks that call when something happens: the plugin keeps
    # the jobs and each one's incident, so the model only describes them.
    call_watches.register(ctx, is_child=_is_child)
    # Hermes configures Conduit: the settings Conduit shares, changed only
    # through requests Conduit checks and the user approves.
    settings_tool.register(ctx, is_child=_is_child)
    # Hermes asks the user to OK an action on their phone (tap, or voice in
    # a call) before it does it.
    present_tool.register(ctx, is_child=_is_child, profile=_current_profile)
    # Hermes puts a table, steps or links on the screen of the user's voice
    # call instead of reading them out.
    show_tool.register(ctx, is_child=_is_child, is_room=_is_room_turn, room_board=_save_room_board,
                       desktop_board=_save_desktop_board, line_board=_keep_line_board, keep_diff=_keep_diff,
                       reviews=_ReviewHost(),
                       skill_path=Path(__file__).resolve().parent / "skills" / show_tool.SKILL_NAME / "SKILL.md")
    # Hermes writes the title and body of the push its turn sends when it
    # ends, for a result the user asked to be told about (#1415).
    notify_tool.register(ctx, is_child=_is_child)
    # Health data Conduit shares from Apple Health, read-only, with its skill.
    health_tool.register(ctx, is_child=_is_child,
                         skill_path=Path(__file__).resolve().parent / "skills" / health_tool.SKILL_NAME / "SKILL.md")
    # What the user's Shortcuts automations logged through Conduit's Log to
    # Hermes action (notifications, messages, emails, payments...), read-only.
    inbox_tool.register(ctx, is_child=_is_child)
    # The user's Inbox feeds: reports their own scripts and services post to
    # the plugin's feed listener (backups, Home Assistant...), read-only.
    feed_tool.register(ctx, is_child=_is_child)
    # Making a feed, or renaming, moving or muting one, each confirmed by the
    # user on Hermes' own prompt, and filing Hermes' own reports in the feeds
    # they let it.
    feed_manage_tool.register(ctx, is_child=_is_child, profile=_current_profile)
    # Connector events in a Bot Chat: an email, a Slack message (any platform
    # Hermes serves) that matches one of the bot's rules also shows in its Bot
    # Chat, or wakes it (event_routes); the bot keeps the rules with its tool.
    event_routes.register(ctx)
    event_routes_tool.register(ctx, is_child=_is_child)
    # The agent marks its chat done in Conduit's Sessions list, when the user
    # or their own instructions ask (hermes-conduit: Done chats).
    chat_done_tool.register(ctx, is_child=_is_child)
    # The bot says a short line through its pet in Conduit (Hermes' pets),
    # offered only while it has one (hermes-conduit: Pets (petdex)).
    pet_say_tool.register(ctx, is_child=_is_child)
    # Pages: HTML documents Hermes publishes and keeps updating, which the
    # user opens in Conduit's Pages and in a chat (hermes-conduit: Pages).
    page_tool.register(ctx, is_child=_is_child)
    pulse_asks.register(ctx, is_child=_is_child)
    reactions.register(ctx, is_child=_is_child)
    # Where the user is, as Conduit shares it, with place rules and its skill.
    location_tool.register(ctx, is_child=_is_child, profile=_current_profile,
                           skill_path=Path(__file__).resolve().parent / "skills" / location_tool.SKILL_NAME / "SKILL.md")
    # The user's own computer, driven through Conduit for desktop (Control
    # from Hermes): computer_use's actions, run there after the user allows
    # the chat on that computer.
    pc_control_tool.register(ctx, is_child=_is_child, profile=_current_profile)
    # Conduit Studio on the user's computer: the bot joins a production there,
    # gets the user's changes on exact frames and puts its files on the shelf.
    studio_tool.register(ctx, profile=_current_profile)
    # Apple Maps lookups the user's iPhone answers (search, directions,
    # travel times), on top of location sharing.
    maps_tool.register(ctx, is_child=_is_child, profile=_current_profile)
    # Calendar, Reminders, Focus and phone status Conduit shares, with
    # changes the phone applies (the user approves them there), and the skill.
    phone_tool.register(ctx, is_child=_is_child, profile=_current_profile,
                        skill_path=Path(__file__).resolve().parent / "skills" / phone_tool.SKILL_NAME / "SKILL.md")
    # The user's rooms with other people (Linked Rooms), read for them in
    # their private chats; never in a room turn.
    room_tool.register(ctx, is_child=_is_child)
    # Ask me first: in a room with other people's agents, the agent asks its
    # owner's phone before it shares something personal; only room turns.
    room_asks.register(ctx, is_child=_is_child, profile=_current_profile)
    room_free_busy.register(ctx, is_child=_is_child)
    link_ask_tool.register(ctx, is_child=_is_child, profile=_current_profile)
    # A guest's own reminders (guest access, stage 5): only in that guest's turns.
    guest_reminders_tool.register(ctx, whose=_guest_sandbox)
    # A guest's own calendar, reminders and location, from the phone they wrote on (stage 6): only in their turns.
    guest_phone_tool.register(ctx, whose=_guest_sandbox)
    # Bot workstreams (designs/bot-mode-coordinator): a bot's Bot Chat
    # coordinates work sessions of its own; on for every bot unless turned off.
    work_tool.register(ctx, is_child=_is_child)
    # Run work in Linked Rooms: the room's own work tool, in the rooms toolset; only room turns.
    work_tool.register_room_work(ctx)
    try:
        ctx.register_hook("post_approval_response", _post_approval_response)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: post_approval_response hook unavailable", exc_info=True)
    # Sessions of rooms with other people's agents stay out of past-chat
    # search, in every chat (room_rules). Without the hook, search finds them.
    try:
        ctx.register_hook("transform_tool_result", hook_gap.held(_transform_tool_result))
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: transform_tool_result hook unavailable; past-chat search can find group "
                       "rooms with other people's agents", exc_info=True)
    # A reply in a room with other people's agents leaves this host: no
    # credential-shaped text goes with it (room_rules). A Hermes without the
    # hook sends replies as the model wrote them.
    try:
        ctx.register_hook("transform_llm_output", _transform_llm_output)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: transform_llm_output hook unavailable; group room replies aren't checked "
                       "for credentials", exc_info=True)
    # The voice hint and the note on calls the user declined or missed are
    # extras: a Hermes that refuses the hook must not take the
    # notifications down with it.
    try:
        ctx.register_hook("pre_llm_call", hook_gap.held(_pre_llm_call))
        pulse.turns_marked = True
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: pre_llm_call hook unavailable; voice replies get no persona hint, "
                       "Hermes doesn't hear about declined calls and Pulse doesn't run", exc_info=True)
    # Lock Screen progress (#605): each model request and its token use.
    # Optional like the hooks above: an older Hermes without them still
    # reports tools, approvals and the end of the turn.
    for name, hook in (("pre_api_request", _pre_api_request), ("post_api_request", _post_api_request)):
        try:
            ctx.register_hook(name, hook)
        except Exception:  # noqa: BLE001
            logger.warning("conduit_push: %s hook unavailable; the Lock Screen shows less detail and replies "
                           "have no speed", name, exc_info=True)
    # Wrap clarify execution so a backgrounded device gets an answerable card
    # (plugin-minted id, answered through the relay). Older gateways without
    # middleware support simply keep the original clarify path.
    if hasattr(ctx, "register_middleware"):
        ctx.register_middleware("tool_execution", _tool_execution)
        clarify_loop.set_profile(_profile)
        global _clarify_loop_active
        _clarify_loop_active = True
        # A look at the shared browser's page is offered only with the middleware that hands its picture
        # over: without it, the picture's letters would reach the model as text (browser_look).
        browser_look.install()
        turn_surface.looks_installed = browser_look.installed
    from .cli import dispatch, register_cli
    ctx.register_cli_command(
        name="conduit-push",
        help="Pair and test Hermes Conduit notifications",
        setup_fn=register_cli,
        handler_fn=dispatch,
        description="Manage the profile-scoped Conduit push notification pairing.",
    )


def _host_is_managed() -> bool:
    """Whether this host manages the plugin (CONDUIT_PUSH_MANAGED or hermes_cli.config.is_managed)."""
    raw = (os.environ.get("CONDUIT_PUSH_MANAGED") or "").strip()
    if raw and raw.lower() not in {"0", "false", "no", "off"}:
        return True
    try:
        from hermes_cli import config as hermes_config
        return bool(getattr(hermes_config, "is_managed", lambda: False)())
    except Exception:  # noqa: BLE001 — an older or partial Hermes has no is_managed
        return False


def _point_profiles_here() -> None:
    """profile_copies.sweep, when this is the main home's copy, and the
    sweep that moves old Bot Chats under their gateways (bot_chat_adopt)."""
    try:
        from hermes_constants import get_default_hermes_root

        root = Path(get_default_hermes_root())
        if Path(get_hermes_home()).resolve() != root.resolve():
            return
    except Exception:  # noqa: BLE001 — an older Hermes has one home, and no profiles to point
        return
    if not _host_is_managed():
        profile_copies.sweep_quietly(root, Path(__file__).parent)
    try:
        bot_chat_adopt.start(root)
    except Exception:  # noqa: BLE001 — Hermes' relay still moves a chat nothing holds
        logger.warning("conduit_push: Bot Chat move sweep didn't start", exc_info=True)


def _pre_tool_call(**kwargs: Any) -> dict[str, str] | None:
    if tool_dispatch.inner():
        # A Hermes tool the plugin runs inside one of its own calls, which
        # this hook already checked: other plugins' guards decide it.
        return None
    # Fence native parent attempts before any guard can return. Never use the
    # execute_code fallback below as authority for progress suppression.
    # A tool an execute_code script calls comes with no session id, only the
    # execute_code call's task: every rule below reads it as that call's chat
    # and turn (notifier#784).
    session_id, turn_id = work_tool.code_chat(kwargs.get("session_id"), kwargs.get("turn_id"), kwargs.get("task_id"))
    # Under the ids the call's handler gets.
    tool_dispatch.note_turn(kwargs.get("session_id"), kwargs.get("task_id"), turn_id)
    if not _is_child(kwargs.get("session_id")):
        # The chat such a call is from can only take a mark back (never set one).
        owner = session_id
        _quietly_progress(lambda: explicit_progress.readiness.tool_attempt(get_hermes_home(), kwargs.get("session_id"),
                 kwargs.get("turn_id"), kwargs.get("task_id"), kwargs.get("tool_call_id"), kwargs.get("tool_name"), owner))
    if session_id != kwargs.get("session_id") or turn_id != kwargs.get("turn_id"):
        kwargs = {**kwargs, "session_id": session_id, "turn_id": turn_id}
    # The owner's rules for a room with other people's agents come first: they
    # hold for every call a room turn makes, the background review's (it keeps
    # the room session's id) and a delegated child's (room_rules follows it to
    # the room it works for) included. Fails closed, so outside _quietly.
    block = _room_tool_block(kwargs)
    if block is not None:
        return block
    # A guest's turn (guest access) runs only the Conduit tools guest_rules allows, and a Private guest's
    # writes no memory or skills. Fails closed once there is a guest ledger, so outside _quietly too.
    block = _guest_tool_block(kwargs)
    if block is not None:
        return block
    child = _is_child(kwargs.get("session_id"))
    fork = forks.inside()
    if child and not fork:
        # Its step shows under its parent's running turn (live_steps' agents).
        _quietly(live_steps.agent_step, _child_root(kwargs.get("session_id")),
                 "input" if kwargs.get("tool_name") == "clarify" else "tool",
                 live_activity.tool_category(kwargs.get("tool_name")))
        # A delegated child drives the bot's screen as its parent does.
        return _screen_block(kwargs)
    # A Pulse turn may only look things up (pulse_tools). Fails closed:
    # Hermes blocks the call when this hook raises, so the check is outside
    # _quietly. A fork of the chat is held by it like any turn of the chat.
    block = pulse.pre_tool_call(_text(kwargs.get("session_id")), kwargs.get("turn_id"), kwargs.get("tool_name"),
                                kwargs.get("args"))
    if block is not None:
        return block
    # A coordinator Bot Chat, and a fork of it, runs only what its bot's
    # policy allows (work_tool). Fails closed once the bot has a registry.
    block = _work_tool_block(kwargs)
    if block is not None:
        return block
    # One of the bot's chats drives its screen at a time (screen_lock), taken
    # only by a call its other rules let run. Fails open.
    block = _screen_block(kwargs)
    if block is not None:
        _quietly(work_tool.give_back_steps)  # a call that didn't run takes no quick step
        return block
    if child:
        return None  # a fork: nothing on the Lock Screen, and no question of the chat's
    # A workstream's steps are journaled for restarts.
    _quietly(functools.partial(work_tool.step_started, _text(kwargs.get("session_id")), kwargs.get("tool_name"),
                               kwargs.get("args"), turn_id=kwargs.get("turn_id"),
                               tool_call_id=kwargs.get("tool_call_id")))
    _quietly(live_activity.reporter.tool_started, _text(kwargs.get("session_id")), kwargs.get("tool_name"))
    # The step the bots lists show for this chat: the tool's category only, as on the Lock Screen.
    _quietly(live_steps.step, _text(kwargs.get("session_id")),
             "input" if kwargs.get("tool_name") == "clarify" else "tool", live_activity.tool_category(kwargs.get("tool_name")))
    if kwargs.get("tool_name") != "clarify":
        return
    # A workstream's question waits on the user too.
    _quietly(functools.partial(work_tool.needs_you, question=True), _text(kwargs.get("session_id")), "a question")
    if _clarify_loop_active:
        # The middleware wraps the execution and pushes a richer, answerable
        # input.needed event itself; pushing here too would double-notify.
        return
    # A coordinated workstream's question is named by its ref (notifier issue 908).
    wait = work_tool.wait_title(_text(kwargs.get("session_id")))
    queued = enqueue(push_event(
        "input.needed",
        identifier=event_id("input", kwargs.get("turn_id"), kwargs.get("tool_call_id")),
        session_id=_text(kwargs.get("session_id")),
        profile=_current_profile(),
        profile_name=_bot_name(),
        title=f"Input needed · {wait}" if wait else _titled("Input needed", kwargs.get("session_id")),
        title_label="input.needed",
        session_title=wait or _session_title(kwargs.get("session_id")),
        body=clarification_text(kwargs.get("args")),
        place="" if wait else push_place.place(_text(kwargs.get("session_id")), turn_id=kwargs.get("turn_id")),
    ))
    if queued:
        # Its push went: the Bot Chat's answer to the wait needs none (notifier issue 908).
        _quietly(work_tool.wait_pushed, _text(kwargs.get("session_id")))


def _room_tool_block(kwargs: dict[str, Any]) -> dict[str, str] | None:
    """A block for a tool call the owner's room rules don't allow
    (room_rules.py), else None. A room whose roster or choices can't be read
    gets no tools, and so does a call whose session can't be read (it may be
    a room's)."""
    session_id = _text(kwargs.get("session_id"))
    if not session_id:
        return None
    try:
        home = get_hermes_home()
    except Exception:  # noqa: BLE001 — a remote room's session is still told apart by its id
        home = None
    try:
        turn = room_rules.room_turn(session_id, home)
    except room_rules.SessionStoreError:
        # Logged by room_rules; read again on the next call.
        return {"action": "block", "message": room_rules.SESSION_UNREAD_BLOCK}
    except room_rules.RoomStoreError:
        room_rules.warn_often("room store", "conduit_push: couldn't read the room session %s is in; its tools "
                              "are off this turn", session_id)
        return {"action": "block", "message": room_rules.UNKNOWN_ROOM_BLOCK}
    if turn is None or not turn.with_others:
        return None
    try:
        choices = room_rules.choices_for(turn, home)
    except Exception:  # noqa: BLE001
        room_rules.warn_often("room choices", "conduit_push: couldn't read the room choices for session %s; its "
                              "tools are off this turn", session_id)
        return {"action": "block", "message": room_rules.UNREADABLE_CHOICES_BLOCK}
    message = room_rules.tool_block(kwargs.get("tool_name"), choices, kwargs.get("args"), home)
    return {"action": "block", "message": message} if message else None


def _guest_tool_block(kwargs: dict[str, Any]) -> dict[str, str] | None:
    """A block for a Conduit tool off guest_rules' list in a guest's turn,
    and for a memory or skill write in a Private guest's turn or chat; in one
    in a chat the owner started, for every tool the owner didn't choose for
    guests; else None. Elsewhere only a call that could be refused looks the
    turn up, and with no guest ledger nothing is read. Fails closed: a turn
    that can't be told apart is held as a Private guest's would be
    (guest_rules.UNKNOWN)."""
    name, args = kwargs.get("tool_name"), kwargs.get("args")
    try:
        held = _in_owner_chat(kwargs)
    except Exception as exc:  # noqa: BLE001 — whose turn it is can't be read: nothing runs on a guess
        room_rules.warn_often("guest sender", "conduit_push: couldn't read whose turn a call is in (%s); it's held",
                              type(exc).__name__, exc_info=False)
        return {"action": "block", "message": guest_rules.UNKNOWN_BLOCK.format(tool=str(name))}
    if not held and not guest_rules.may_block(name, args):
        return None
    turn = _guest_sandbox(kwargs, private_chat=guest_rules.may_learn(name, args))
    if turn is None and not held:
        return None
    if isinstance(turn, guest_rules.GuestTurn):
        _note_guest_call(kwargs.get("turn_id"), turn.turn.id)
    message = ((guest_rules.owner_chat_block(name, turn, args) if held else None)
               or guest_rules.tool_block(name, turn, args) or guest_rules.learning_block(name, turn, args)
               or guest_rules.commands_block(name, turn, args, _hermes_home_or_none()))
    if message:
        return {"action": "block", "message": message}
    return _guest_standing_ask(name, args) if held and turn.owner_chat else None


def _refuse_guests(**kwargs: Any) -> dict[str, str] | None:
    """The answer for a tool call while the plugin is gone from Hermes (turned
    off, or it didn't load again): nothing in a guest's turn runs."""
    session_id, turn_id = work_tool.code_chat(kwargs.get("session_id"), kwargs.get("turn_id"), kwargs.get("task_id"))
    if _owner_sent(session_id, turn_id) and not guest_rules.may_learn(kwargs.get("tool_name"), kwargs.get("args")):
        # Known since it started: nothing to read, for as long as the plugin is off. A memory or skill write still
        # is, since a Private guest's chat allows none (_guest_tool_block).
        return None
    kwargs = {**kwargs, "session_id": session_id, "turn_id": turn_id}
    if not _in_owner_chat(kwargs) and _guest_sandbox(kwargs, private_chat=True) is None:
        return None
    return {"action": "block", "message": guest_rules.UNKNOWN_BLOCK.format(tool=str(kwargs.get("tool_name")))}


def _start_without_rules(**kwargs: Any) -> None:
    """A turn that starts while the plugin is gone: whose it is, noted while
    Hermes surely runs it, so its calls needn't each read that again."""
    session_id = _text(kwargs.get("session_id"))
    if not _is_child(session_id):
        _note_owner_turn(session_id, kwargs.get("turn_id"))


def _approval_without_rules(**kwargs: Any) -> None:
    """An approval asked while the plugin is gone: one in a guest's turn is
    still put to them alone. The owner's is Hermes' own to show, and a fork's
    nobody's to answer (_pre_approval_request)."""
    if kwargs.get("surface") == "smart" or forks.inside():
        return
    route = _approval_route(kwargs)[0]
    # Held: the run isn't bound to its guest yet, but its tool call was found to be theirs.
    if route == "guest" or (route == "hold" and _guest_call(kwargs)):
        _ask_the_guest(kwargs)


def _search_without_rules(**kwargs: Any) -> str | None:
    """The answer for a past-chat search that ended while the plugin is gone:
    a failed one in a guest's turn, since nothing took the chats out that
    aren't for them."""
    failed = _search_unchecked(**kwargs)
    if failed is None:
        return None
    try:
        return failed if _refuse_guests(**kwargs) is not None else None
    except Exception:  # noqa: BLE001 — whose search it is can't be read
        return failed


# Turns a tool call was found to be a guest's in: turn id -> the guest turn's id. An approval comes right after its
# call's check, so one whose own look fails still goes to them (notifier#1992).
_guest_calls: dict[str, str] = hook_gap.kept("guest_calls", dict)


def _note_guest_call(turn_id: Any, guest_turn: str) -> None:
    turn = _text(turn_id)
    if not turn:
        return
    with _owner_turns_lock:
        _guest_calls.pop(turn, None)
        _guest_calls[turn] = guest_turn
        while len(_guest_calls) > MAX_TURN_STARTS:
            del _guest_calls[next(iter(_guest_calls))]


def _guest_call(kwargs: dict[str, Any]) -> str | None:
    with _owner_turns_lock:
        return _guest_calls.get(_text(kwargs.get("turn_id")))


def _guest_standing_ask(name: Any, args: Any) -> dict[str, str] | None:
    """What the owner allowed for the whole chat isn't the guest's yes: the
    guest is asked (Hermes' own approval, answered by them, guest_desk)."""
    try:
        found = guest_rules.standing(name, args)
    except Exception as exc:  # noqa: BLE001 — unread: it could be the owner's yes
        room_rules.warn_often("guest standing", "conduit_push: a chat's standing approvals couldn't be read (%s)",
                              type(exc).__name__, exc_info=False)
        return {"action": "block", "message": guest_rules.UNKNOWN_BLOCK.format(tool=str(name))}
    if found is None:
        return None
    if found[0] == "off":
        return {"action": "block", "message": guest_rules.APPROVALS_OFF_BLOCK.format(tool=found[1])}
    return {"action": "approve", "message": found[1], "rule_key": guest_rules.ASK_RULE + uuid.uuid4().hex}


def _hermes_home_or_none() -> Any:
    try:
        return get_hermes_home()
    except Exception:  # noqa: BLE001 — no home: a file call is taken to reach the root
        return None


# Turns the owner sent (by Hermes' own queue, guest_admissions), and the delegated children they started:
# a guest's message waiting in the same chat never puts the guest's rules on these (notifier#1769).
_owner_turns: dict[str, None] = hook_gap.kept("owner_turns", dict)
_owner_children: set[str] = hook_gap.kept("owner_children", set)
# Turns for a guest's message in a chat the owner started: turn id -> (guest_admissions.sender's kind, the guest turn's
# id). And turns known to be neither, so each is looked up once.
_owner_chat_turns: dict[str, tuple[str, str]] = hook_gap.kept("owner_chat_turns", dict)
_other_turns: dict[str, None] = hook_gap.kept("other_turns", dict)
# Each chat's turn that started last: a chat's close names no turn, and ends this one.
_latest_turns: dict[str, str] = hook_gap.kept("latest_turns", dict)
_owner_turns_lock = hook_gap.kept("owner_turns_lock", threading.Lock)


def _note_owner_turn(session_id: str, turn_id: Any) -> tuple[str, str]:
    """Asked once, as a turn starts, while the row Hermes runs is surely this
    turn's: whose it is (guest_admissions.sender). What isn't certain stays
    unnoted, and its calls ask again."""
    if not session_id or not isinstance(turn_id, str) or not turn_id:
        return "", ""
    try:
        home = get_hermes_home()
        if not _guest_ledger_exists(home):
            return "", ""
        with _owner_turns_lock:
            _latest_turns.pop(session_id, None)
            _latest_turns[session_id] = turn_id
            while len(_latest_turns) > MAX_TURN_STARTS:
                del _latest_turns[next(iter(_latest_turns))]
        return _note_sender(turn_id, guest_admissions.sender(home, session_id))
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: whose turn started couldn't be read", exc_info=True)
        return "", ""


def _note_sender(turn_id: str, sender: tuple[str, str]) -> tuple[str, str]:
    if not sender[0]:
        return sender
    kept: dict[str, Any] = {"owner": _owner_turns, "other": _other_turns}.get(sender[0], _owner_chat_turns)
    with _owner_turns_lock:
        kept[turn_id] = sender if kept is _owner_chat_turns else None
        while len(kept) > MAX_TURN_STARTS:
            del kept[next(iter(kept))]
    return sender


def _owner_chat_turn(session_id: Any, turn_id: Any, home: Any = None) -> tuple[str, str] | None:
    """The guest's turn this call carries out in a chat the owner started, as
    ``("guest" or "after", its id)``; None for any other call. Raises when a
    turn that wasn't noted as it started can't be read."""
    if forks.inside():
        return None
    session, turn = _text(session_id), _text(turn_id)
    with _owner_turns_lock:
        if turn and (turn in _owner_turns or turn in _other_turns):
            return None
        if turn in _owner_chat_turns:
            return _owner_chat_turns[turn]
    if not session or _is_child(session):
        return None  # a delegated child's rules are its parent's turn's (_guest_child_turn)
    # Not noted as it started: by now the chat may run another turn, so this never makes a call the owner's.
    sender = guest_admissions.sender(get_hermes_home() if home is None else home, session)
    if sender[0] not in ("guest", "after"):
        return None
    return _note_sender(turn, sender) if turn else sender


def _in_owner_chat(kwargs: dict[str, Any]) -> bool:
    """Whether a call may be a guest's in a chat the owner started: then every
    tool is checked. With no guest ledger, one stat. With no Hermes home there
    is none (_guest_sandbox), and no guest's turn starts (_guest_may_start)."""
    try:
        home = get_hermes_home()
    except Exception:  # noqa: BLE001 — no home, no ledger to read
        return False
    if not _guest_ledger_exists(home):
        return False
    return (_guest_child_turn(_guest_ids(kwargs)) is not None
            or _owner_chat_turn(kwargs.get("session_id"), kwargs.get("turn_id")) is not None)


def _owner_sent(session_id: Any, turn_id: Any) -> bool:
    """Whether this call is in a turn noted as the owner's, or in a child one started."""
    if forks.inside():
        return False
    session, turn = _text(session_id), _text(turn_id)
    with _owner_turns_lock:
        if turn and turn in _owner_turns:
            return True
        if not _owner_children:
            return False
    return bool(session) and _child_root(session) in _owner_children


def _latest_turn(session_id: str) -> str:
    with _owner_turns_lock:
        return _latest_turns.get(session_id, "")


def _note_owner_child(child: str, parent: Any, parent_turn: Any) -> bool:
    if not _owner_sent(parent, parent_turn):
        return False
    with _owner_turns_lock:
        _owner_children.add(child)
    return True


def _guest_ids(kwargs: dict[str, Any]) -> list[str]:
    """The sessions a hook's call names, as the guest ledger may know them:
    its session (an execute_code script's chat, as _pre_tool_call reads it),
    the task's (an API server run's session) and Hermes' compression-stable
    conversation id (a delegated child's or a fork's is its parent's)."""
    values = (kwargs.get("session_id"), kwargs.get("task_id"), kwargs.get("conversation_id"))
    return [value for value in dict.fromkeys(_text(value) for value in values) if value]


def _guest_sandbox(kwargs: dict[str, Any], *, private_chat: bool = False, home: Any = None) -> Any:
    """What guest_rules holds this call to: None (the owner's, or no guest
    ledger: one stat), a guest_rules.GuestTurn, guest_rules.PRIVATE_CHAT (a
    Private guest's chat with no turn of theirs running, with
    ``private_chat``), or guest_rules.UNKNOWN when a read still fails after
    its retries or a guest turn's chat has no ledger row and its guest isn't
    an active Shared guest (only one reaches the owner's chats, which have
    none). One ledger read first: with no guest turn running or waiting (and
    no Private chat, with ``private_chat``) it is the owner's, and no session
    store is walked. Otherwise the turn is found as the push hooks find it
    (_find_guest_turn), fresh every call, and a delegated child's as its
    parent's: a guest's turn that ended never holds the owner's next one. A
    locked or busy read is tried again (room_memory's READ_RETRIES), so the
    owner's tools and memory aren't held by a moment's contention.
    ``home`` is this profile's when None."""
    import sqlite3

    from . import guest_ledger

    ids = _guest_ids(kwargs)
    if not ids:
        return None
    if home is None:
        try:
            home = get_hermes_home()
        except Exception:  # noqa: BLE001 — no home, no ledger to read
            return None
    for attempt in range(room_memory.READ_RETRIES + 1):
        started = time.monotonic()
        try:
            if not _guest_ledger_exists(home):
                return None
            return _guest_decide(home, ids, kwargs, private_chat)
        except (guest_ledger.LedgerReadError, sqlite3.OperationalError) as exc:
            # A locked ledger already waited HOOK_BUSY_MS in its read; retry only
            # while the whole check still fits that budget, so a locked store
            # doesn't stall the owner's hooks for seconds.
            if attempt < room_memory.READ_RETRIES \
                    and time.monotonic() - started < guest_ledger.HOOK_BUSY_MS / 1000.0 / 4:
                time.sleep(room_memory.READ_RETRY_PAUSE)
                continue
            failure: Exception = exc
        except Exception as exc:  # noqa: BLE001 — can't tell: held as strictly as a guest's turn
            failure = exc
        # A LedgerReadError's text is its sqlite error's code; nothing else of an error is logged.
        code = str(failure) if isinstance(failure, guest_ledger.LedgerReadError) else type(failure).__name__
        room_rules.warn_often("guest turn", "conduit_push: couldn't tell whether a call is in a guest's turn "
                              "(%s); it's held to the guest rules", code[:64], exc_info=False)
        return guest_rules.UNKNOWN
    return guest_rules.UNKNOWN


def _guest_decide(home: Any, ids: list[str], kwargs: dict[str, Any], private_chat: bool) -> Any:
    """_guest_sandbox's answer from one try at the reads; raises what they raise."""
    from . import guest_ledger

    spawned = _guest_child_turn(ids)
    marked = spawned is not None
    if spawned is None:
        asked = _owner_chat_turn(kwargs.get("session_id"), kwargs.get("turn_id"), home)
        if asked is not None:
            spawned, marked = guest_ledger.turn_for_hooks(home, asked[1]), True
            if spawned is None:
                return guest_rules.GONE  # its guest was removed, and their turns with them
    if spawned is guest_rules.UNKNOWN or spawned is guest_rules.GONE:
        return spawned
    live, private = guest_ledger.live_for_hooks(home)
    if spawned is None and not live and not (private_chat and private):
        return None
    session_id = _text(kwargs.get("session_id"))
    if spawned is None and live and _owner_sent(session_id, kwargs.get("turn_id")):
        live = False  # the owner's own turn: the guest's in this chat waits behind it
    turn, lineage = ((spawned, None) if spawned is not None
                     else _guest_lookup(home, ids, session_id, _text(kwargs.get("session_key")), strict=True)
                     if live else (None, None))
    if turn is not None:
        chat = guest_ledger.chat_for_hooks(home, turn.chat_id)
        # The guest's record, for their commands switch: one that can't be read raises (UNKNOWN).
        guest = guest_rules.guest_record(home, turn.guest_id)
        commands = guest is not None and guest.active and guest.commands
        if chat is None:
            # No row: the owner's chat, which only an active Shared guest of this bot reaches.
            if guest is None or not guest.active or guest.mode != "shared" or turn.profile not in guest.live_bots:
                return guest_rules.GONE if marked else guest_rules.UNKNOWN
            return guest_rules.GuestTurn(turn, private=False, commands=commands, owner_chat=True)
        return guest_rules.GuestTurn(turn, private=chat.mode == "private", commands=commands)
    if private_chat and private:
        hidden = guest_ledger.private_sessions_for_hooks(home)
        if hidden and any(value in hidden for value in ids):
            return guest_rules.PRIVATE_CHAT
        if hidden and session_id:
            if lineage is None:  # the lookup stopped at a run id before walking it, or never ran
                lineage = _compaction_ancestors(session_id, home=home, strict=True, delegated=True)
            if any(value in hidden for value in lineage):
                return guest_rules.PRIVATE_CHAT
    return None


def _private_guest_memory(home: Any, session_id: Any) -> bool:
    """Whether a memory provider must get nothing of this session
    (room_memory.private_guest): a Private guest's turn or chat, or one that
    can't be told apart from one once a guest ledger exists (_guest_sandbox's
    lookup, so it fails closed the same way). With no guest ever, one stat."""
    value = _text(session_id)
    if not value:
        return False
    turn = _guest_sandbox({"session_id": value}, private_chat=True, home=home)
    return (turn is guest_rules.UNKNOWN or turn is guest_rules.PRIVATE_CHAT
            or (isinstance(turn, guest_rules.GuestTurn) and turn.private))


# A Private guest's turns and chats reach no memory provider (room_memory guards Hermes' MemoryManager).
room_memory.private_guest = _private_guest_memory
room_memory.compaction_ancestors = lambda session_id, home=None: _compaction_ancestors(session_id, home=home)


_ledger_warned = False


def _screen_block(kwargs: dict[str, Any]) -> dict[str, str] | None:
    return work_tool.screen_block(_text(kwargs.get("session_id")), kwargs.get("tool_name"), kwargs.get("args"))


def _work_tool_block(kwargs: dict[str, Any]) -> dict[str, str] | None:
    try:
        return work_tool.tool_block(_text(kwargs.get("session_id")), kwargs.get("tool_name"), kwargs.get("args"),
                                    turn_id=kwargs.get("turn_id"), task_id=kwargs.get("task_id"),
                                    tool_call_id=kwargs.get("tool_call_id"))
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: couldn't check the coordinator's policy", exc_info=True)
        # Only a bot that has had work (on by default otherwise) is held when its check fails.
        return {"action": "block", "message": work_tool.CHECK_FAILED} if work_tool.has_registry() else None


def _post_tool_call(**kwargs: Any) -> None:
    if tool_dispatch.inner():
        return  # its own call's step, not one of the model's (_pre_tool_call)
    if not _is_child(kwargs.get("session_id")):
        _quietly_progress(lambda: explicit_progress.readiness.progress_result(get_hermes_home(), kwargs.get("session_id"),
                  kwargs.get("turn_id"), kwargs.get("task_id"), kwargs.get("tool_call_id"), kwargs.get("tool_name"),
                  kwargs.get("args"), kwargs.get("result"), kwargs.get("status")))
    session_id, turn_id = work_tool.code_chat(kwargs.get("session_id"), kwargs.get("turn_id"), kwargs.get("task_id"))
    if session_id != kwargs.get("session_id") or turn_id != kwargs.get("turn_id"):
        kwargs = {**kwargs, "session_id": session_id, "turn_id": turn_id}  # as _pre_tool_call reads it
    _quietly(work_tool.code_ended, kwargs.get("tool_name"), kwargs.get("task_id"), kwargs.get("args"))
    # A Bot Chat's quick step, a fork's too: its running time and what it returned (work_tool).
    _quietly(work_tool.step_ran, _text(kwargs.get("session_id")), kwargs.get("turn_id"), kwargs.get("tool_name"),
             kwargs.get("tool_call_id"), kwargs.get("result"))
    if not forks.inside():
        if kwargs.get("tool_name") == "clarify":
            _quietly(work_tool.answered, _text(kwargs.get("session_id")))
        # A Bot Chat turn that acted on its work (work_tool.check_reply).
        _quietly(work_tool.work_called, _text(kwargs.get("session_id")), kwargs.get("turn_id"), kwargs.get("tool_name"),
                 kwargs.get("args"), kwargs.get("result"), kwargs.get("status"))
        _quietly(work_tool.card_shown, _text(kwargs.get("session_id")), kwargs.get("tool_name"), kwargs.get("args"),
                 kwargs.get("result"))
        _quietly(functools.partial(work_tool.step_ended, _text(kwargs.get("session_id")), kwargs.get("tool_name"),
                                   tool_call_id=kwargs.get("tool_call_id"), status=kwargs.get("status"),
                                   error_type=kwargs.get("error_type"), result=kwargs.get("result")))
    # Every session counts, subagents and cron runs included (3.6).
    try:
        pulse.post_tool_call(**kwargs)
    except Exception:  # noqa: BLE001 — the ledger must never break a tool call
        global _ledger_warned
        # Once per process at warning level, so a broken ledger shows up in the log.
        logger.log(logging.DEBUG if _ledger_warned else logging.WARNING, "conduit_push: Pulse outcome not recorded",
                   exc_info=True)
        _ledger_warned = True


def _save_room_board(session_id: Any, board: dict) -> bool:
    """Keeps a board an agent showed in a room this host runs, for Conduit to
    draw under its message (room_boards); False where it can't: a room run
    elsewhere, or one whose id isn't known."""
    try:
        home = get_hermes_home()
        turn = room_rules.room_turn(session_id, home)
        if turn is None or turn.side != "home" or not turn.room_id:
            return False
        from . import room_boards, room_identity, room_setup
        room_boards.RoomBoards(room_identity.root_home(home)).add(turn.room_id, room_setup.profile_name(Path(home)),
                                                                   board)
        return True
    except Exception:  # noqa: BLE001 — the board goes in the reply as text instead
        room_rules.warn_often("room board", "conduit_push: couldn't keep a room's board; it goes in the reply as text")
        return False


def _save_desktop_board(board: dict) -> str | None:
    """Keeps a board shown in a Hermes Desktop chat for the plugin's Desktop
    half to draw (room_boards.DesktopBoards); its id, or None where no half
    said it was loaded lately."""
    try:
        from . import room_boards, room_identity
        store = room_boards.DesktopBoards(room_identity.root_home(get_hermes_home()))
        return store.add(board) if store.half_live() else None
    except Exception:  # noqa: BLE001 — the board goes in the reply as text instead
        room_rules.warn_often("desktop board", "conduit_push: couldn't keep a Desktop board; it goes in the reply as "
                              "text")
        return None


def _keep_diff(diff: dict) -> str | None:
    """Keeps a diff too long for conduit_show's answer to carry whole
    (room_boards.KeptDiffs); its id, or None when it can't be kept."""
    try:
        from . import room_boards, room_identity
        return room_boards.KeptDiffs(room_identity.root_home(get_hermes_home())).add(diff)
    except Exception:  # noqa: BLE001 — the card lists the diff's files alone
        room_rules.warn_often("kept diff", "conduit_push: couldn't keep a diff; its card lists the files alone")
        return None


class _ReviewHost(show_tool.ReviewHost):
    """Reviews kept in the root home, and the bot's Bot Chat and workstreams
    (work_tool), for conduit_show's review cards."""

    def store(self) -> Any:
        from . import review_store, room_identity
        return review_store.KeptReviews(room_identity.root_home(get_hermes_home()))

    def in_workstream(self, session: str) -> bool:
        # Its Bot Chat shows its reviews, unless the user is working with it in its own chat: they mark them there.
        from . import work_questions
        return work_tool.in_workstream(session) and not work_questions.with_user(get_hermes_home(), session)

    def is_bot_chat(self, session: str) -> bool:
        return work_tool.is_bot_chat(session)

    def workstream(self, ref: str) -> bool:
        return work_tool.owns_review(ref)


def _review_note(session_id: str) -> str | None:
    """The chat's reviews still open, with the ids to show their next rounds
    under, and the workstream each belongs to."""
    try:
        from . import review_store, room_identity
        home = get_hermes_home()
        if not (room_identity.root_home(home) / review_store.DIRECTORY).exists():
            return None
        return show_tool.open_reviews_note(review_store.KeptReviews(room_identity.root_home(home))
                                           .open_reviews(session_id))
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: open reviews note failed", exc_info=True)
        return None


def _desktop_half_live() -> bool:
    from . import room_boards, room_identity
    return room_boards.DesktopBoards(room_identity.root_home(get_hermes_home())).half_live()


def _is_room_turn(session_id: Any) -> bool:
    """Whether this session's turns are in a group room, whoever hosts it."""
    try:
        return room_rules.room_turn(session_id, get_hermes_home()) is not None
    except room_rules.RoomStoreError:
        return True
    except Exception:  # noqa: BLE001 — logged by room_rules; an unknown session draws as a chat does
        return False


# Hermes' sessions that aren't conversations: a script's `hermes chat
# --source tool`, a one-shot `chat -q`/`-z`, a Kanban worker. Conduit's chat
# lists and search hide them (SessionSource.hermesInternalSources), and
# nobody is in them to tap a push, so their turns send no reply, failure or
# background-task push and show no Lock Screen progress (notifier#660, Eric
# 2026-11-10). Approvals, questions, a call the user asked for and a push the
# turn wrote with conduit_notify still go.
AUTOMATION_SOURCES = frozenset({"tool", "oneshot", "kanban"})
_automation_sessions: dict[str, None] = {}
_automation_lock = threading.Lock()


def _automation_turn(platform: Any = None, session_id: Any = None) -> bool:
    """Whether this turn runs in one of AUTOMATION_SOURCES' sessions. A
    Hermes that can't say counts as a conversation, so the push goes."""
    # A Kanban worker's chat that something wakes later (a watch's update,
    # an inject) runs its turn in the dashboard's gateway, whose own source
    # isn't the session's: the stored source still says what it is.
    if _stored_automation_session(session_id):
        return True
    try:
        # A one-shot turn the gateway runs for `chat -q` carries the fact on
        # the turn, not in the session's source.
        from gateway.session_finite import finite_turn_required
        if finite_turn_required() is True:
            return True
    except Exception:  # noqa: BLE001 — an older Hermes: the source below decides
        pass
    try:
        from agent.session_source import session_source_for
        source = session_source_for(platform if isinstance(platform, str) and platform else None)
    except Exception:  # noqa: BLE001 — an older Hermes sets the variable itself
        source = os.environ.get("HERMES_SESSION_SOURCE", "")
    return isinstance(source, str) and source.strip().lower() in AUTOMATION_SOURCES


# What a session's stored source said, by session id: whether it's one of
# AUTOMATION_SOURCES. A session's source never changes once stored, so the
# answer is kept either way; a session not stored yet is read again next turn.
_stored_automation: dict[str, bool] = {}


def _stored_automation_session(session_id: Any) -> bool:
    """Whether Hermes stored this session with one of AUTOMATION_SOURCES as
    its source. A store that can't be read counts as a conversation."""
    session_id = session_id.strip() if isinstance(session_id, str) else ""
    if not session_id:
        return False
    with _automation_lock:
        known = _stored_automation.get(session_id)
    if known is not None:
        return known
    try:
        from . import hermes_store

        # A Hermes whose store can't look a session up by id leaves it to the
        # turn's own source, without opening the store every turn to find out.
        if not hermes_store.can("get_session"):
            return False
        db = hermes_store.open_store(get_hermes_home())
        try:
            row = db.get_session(session_id)
        finally:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                logger.debug("Couldn't close the session store", exc_info=True)
    except Exception:  # noqa: BLE001 — unreadable: the turn's own source decides
        logger.debug("conduit_push: couldn't read the source of %s", session_id, exc_info=True)
        return False
    if not isinstance(row, dict):
        return False
    source = row.get("source")
    quiet = isinstance(source, str) and source.strip().lower() in AUTOMATION_SOURCES
    with _automation_lock:
        _stored_automation[session_id] = quiet
        while len(_stored_automation) > MAX_TURN_STARTS:
            del _stored_automation[next(iter(_stored_automation))]
    return quiet


def _note_automation_session(session_id: str) -> None:
    """Remembers a session _automation_turn quieted, for a background task
    its turn started that finishes later (_subagent_stop), when the hook may
    run where Hermes describes the child."""
    if not session_id:
        return
    with _automation_lock:
        _automation_sessions.pop(session_id, None)
        _automation_sessions[session_id] = None
        while len(_automation_sessions) > MAX_TURN_STARTS:
            del _automation_sessions[next(iter(_automation_sessions))]


def _automation_session(session_id: str) -> bool:
    with _automation_lock:
        return session_id in _automation_sessions


def _member_room_turn(session_id: str) -> bool:
    """Whether this is a turn of one of this Hermes' agents in a room someone
    else hosts (room_rules.py): the room shows it on its home's side, and the
    hidden chat it runs in isn't one Conduit opens. A session that can't be
    told apart notifies as any other."""
    try:
        turn = room_rules.room_turn(session_id, get_hermes_home())
    except Exception:  # noqa: BLE001 — logged by room_rules; a reply too many beats one lost
        return False
    return turn is not None and turn.side == "member"


def _room_keeps_reply(session_id: str) -> bool:
    """Whether this turn's reply stays in its room with no push: the room pushes only its lead's replies and
    another agent leads it (room_pushes.py). Its approvals, questions and failures push as in any room."""
    try:
        turn = room_rules.room_turn(session_id, get_hermes_home())
        return (turn is not None and turn.side == "home" and bool(turn.room_id)
                and room_pushes.held_back(turn.room_id, _current_profile(), get_hermes_home()))
    except Exception:  # noqa: BLE001 — logged by room_rules; a reply too many beats one lost
        return False


def _home_room(session_id: str) -> tuple[str, str] | None:
    """``(room id, name)`` of the group room this Hermes hosts that this turn
    is in, or None for any other turn (hermes-conduit#2064): its reply and
    failure pushes open the room and are titled with its name. Each bot's
    stays its own notification, as its hidden chat's slot (each profile
    pairs, and so seals and threads, on its own). A session that can't be
    told apart pushes as its chat, as before."""
    try:
        turn = room_rules.room_turn(session_id, get_hermes_home())
        if turn is None or turn.side != "home" or not turn.room_id:
            return None
        return turn.room_id, room_rules.room_name(turn.room_id, get_hermes_home())
    except Exception:  # noqa: BLE001 — logged by room_rules; the push still goes, to the chat
        return None


def _room_muted(session_id: str) -> bool:
    """Whether the user muted this turn's hosted room in Conduit
    (room_mute.py). Only hosted rooms push under their name; a member turn
    shows on its home's side. Can't tell, so the push goes out."""
    room = _home_room(session_id)
    if not room:
        return False
    try:
        return room_mute.muted(get_hermes_home(), room[0])
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: muted rooms unreadable", exc_info=True)
        return False


def _post_llm_call(**kwargs: Any) -> None:
    if forks.inside():
        return
    session_id = _text(kwargs.get("session_id"))
    response = kwargs.get("assistant_response")
    if _is_child(session_id):
        return
    # Before any call this turn sends: a scheduled run's watch says it is one.
    calls.note_scheduled_run(session_id, kwargs.get("task_id"))
    # A room turn that replied read its owner's answers (room_asks), heard once on_session_end says it didn't fail.
    _quietly(room_asks.replied, session_id, isinstance(response, str) and bool(response.strip()))
    _quietly(work_tool.room_turn_replied, session_id, isinstance(response, str) and bool(response.strip()))
    _quietly(link_ask_tool.replied, session_id, isinstance(response, str) and bool(response.strip()))
    # The Lock Screen's end waits for on_session_end too: this hook also runs
    # for a failed turn, and the first end the phone gets is the one it keeps.
    started = _take_turn_start(kwargs.get("turn_id"))
    # A cron run says nothing when the user muted its job or it answered
    # [SILENT] by Hermes' cron rule ("[SILENT] No changes" too). A Pulse
    # probe, or a report that found nothing, is Pulse working on its own:
    # nothing to tell the phone. A follow-up, a brief or a report's items are
    # news for the user, so they go like any reply.
    pulse_turn = pulse.is_pulse_turn(session_id, kwargs.get("turn_id"))
    # A workstream's turn tells its coordinator (work_tool), whose reply is
    # the one push.
    workstream = _work_turn_ended(session_id, response)
    # A handoff wake this Bot Chat's turn carried is now acknowledged (W13).
    _quietly(work_tool.handoff_turn_ended, session_id)
    if not workstream and not pulse_turn:
        # A Bot Chat reply that shows work cards from a turn that started nothing (work_claims).
        _quietly(work_tool.check_reply, session_id, kwargs.get("turn_id"), response)
    # A script's, one-shot's or Kanban worker's turn is quiet, unless it
    # wrote its push with conduit_notify (taken whatever happens, so it never
    # rides a later turn's reply).
    automation = _automation_turn(kwargs.get("platform"), session_id)
    headline = notify_tool.take(session_id, kwargs.get("turn_id"))
    # Hermes' line for a turn its compaction ended before the model ran
    # (compaction_skip) is no news either.
    quiet = (workstream or is_silent_response(response) or compaction_skip.notice(response) == compaction_skip.SKIPPED_DETAIL
             or cron_runs.quiet(session_id, kwargs.get("task_id"), response, delivered=True)
             or (pulse_turn and not pulse.pushes(session_id, kwargs.get("turn_id"), response))
             or _member_room_turn(session_id) or _lead_routing(kwargs.get("turn_id"))
             or (not headline and _room_keeps_reply(session_id))
             or _waits_only_turn(kwargs.get("turn_id"))
             or (not headline and _peer_turn(kwargs.get("turn_id")))
             or (automation and not headline)
             or (not headline and _progress_quiet(session_id, kwargs.get("turn_id")))
             # A guest's turn (guest access): the guest hears its reply, not the owner.
             or _guest_turn(session_id, turn_id=kwargs.get("turn_id")))
    # Conduit for desktop notifies from the gateway's own events: it reads
    # this decision, so a reply the phone hears nothing about stays quiet
    # there too (quiet_turns.py).
    # A turn in a room this Hermes hosts opens the room, under its name.
    room = None if quiet or pulse_turn else _home_room(session_id)
    chat_title = "" if quiet or pulse_turn else (room and room[1]) or _session_title(session_id)
    # Where the chat lives (its job, the work a Bot Chat's answer is about, its
    # project): a room's name already says it.
    where = "" if quiet or pulse_turn or room else push_place.place(
        session_id, task_id=kwargs.get("task_id"), turn_id=kwargs.get("turn_id"))
    # A quick reply in a chat Hermes Desktop has selected: the user most
    # likely watched it arrive there (#87); so did one in a chat Conduit has
    # on screen, on any device (chat_on_screen.py). A reply to a message sent
    # from a source the user turned off (Desktop, a messaging app…) arrives
    # there (#115). A chat the user muted in Conduit stays quiet until the
    # mute ends (chat_mute.py). While Conduit for desktop is in use, a chat's
    # reply notifies there instead (chat_on_screen.computer_in_use); Pulse's
    # pushes and a scheduled job's run are the phone's own, so they still go.
    unsent = not quiet and (
        _desktop_watched(session_id, started) or _conduit_watched(session_id, started)
        or (not pulse_turn and not _cron_run(session_id, kwargs.get("task_id")) and _computer_in_use())
        or not _source_notifies(kwargs.get("platform"), session_id) or _chat_muted(session_id)
        or _room_muted(session_id))
    # The desktop reads the place with the decision, for its own notification.
    # A reply no phone is pushed is marked, so a phone catching up isn't
    # handed it later.
    _note_quiet_turn(session_id, quiet, where, kwargs.get("turn_id"), unsent=unsent)
    # Worked out whether or not a push goes: it learns which job a run's
    # chat belongs to, for a background task that reports later.
    slot = _slot(session_id, kwargs.get("task_id"), headline.key if headline and not pulse_turn else "",
                 turn_id=kwargs.get("turn_id"))
    # A Pulse push is titled by what it brings, not by Pulse's hidden chat.
    if pulse_turn and not quiet:
        copy = pulse.push_copy(session_id, kwargs.get("turn_id"), response)
    elif headline and not pulse_turn:
        copy = {"title": headline.title, "title_label": "response.ready", "body": headline.body,
                "headline": headline.title, **({"level": "passive"} if headline.quiet else {})}
    else:
        copy = {"title": chat_title, "title_label": "response.ready", "body": without_closing_silence_marker(response)}
    ready = None if quiet else push_event(
        "response.ready",
        identifier=event_id("response", kwargs.get("turn_id"), session_id),
        session_id=session_id,
        profile=_current_profile(),
        profile_name=_bot_name(),
        title=copy["title"],
        title_label=copy["title_label"],
        session_title=chat_title,
        body=plain_text(copy["body"]),
        headline=copy.get("headline", ""),
        count=copy.get("count"),
        level=copy.get("level"),
        private=copy.get("private") is True,
        pulse_due=copy.get("pulse_due"),
        room={"id": room[0]} if room else None,
        slot=slot,
        place=where,
    )
    send = ready is not None and not unsent
    # A scheduled run's own turn: what its push comes to is the run's outcome (issue 1490).
    if cron_runs.job_id(None, kwargs.get("task_id")) is not None:
        _note_run_push(session_id, kwargs.get("task_id"), ready if send else None,
                       _run_quiet_reason(session_id, kwargs.get("task_id"), response) if quiet
                       else "" if send else _run_unsent_reason(session_id, started, kwargs.get("platform")))
    # Hermes also runs this hook for a turn that failed with text (its error
    # explanation): on_session_end, right after, says which it was, so the
    # reply waits for it and a failed turn sends only its failure notice.
    turn_id = kwargs.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id:
        _finish_ready(session_id, ready, send, kwargs.get("task_id"), unnamed=True)
        if not pulse_turn and not workstream and not automation:
            _hold_unnamed_end(session_id)
        return
    key = (session_id, turn_id)
    # A Hermes that never reports the turn's end still gets its reply out,
    # and its Live Activity ended (a Pulse turn never started one).
    timer = _later(READY_GRACE_S, lambda: _turn_end_missed(session_id, turn_id,
                                                           live=not pulse_turn and not workstream and not automation))
    home = _turn_home()
    with _pending_lock:
        earlier = _pending_ready.pop(key, None)
        _pending_ready[key] = (ready, send, timer, home, kwargs.get("task_id"))
        overflow = []
        while len(_pending_ready) > MAX_TURN_STARTS:
            oldest = next(iter(_pending_ready))
            overflow.append((oldest[0], _pending_ready.pop(oldest)))
    if earlier is not None:
        _cancel(earlier[2])  # the same turn reported twice: the last reply wins
    # Far more turns than ever end at once: the oldest go out now, in the
    # home their turns ran in, not this turn's (notifier issue 1109; the
    # chat's recorded home may be gone by now, as old as the reply).
    for old_session, (old_ready, old_send, old_timer, old_home, old_task_id) in overflow:
        _cancel(old_timer)
        with _in_home(old_home):
            _finish_ready(old_session, old_ready, old_send, old_task_id)


def _note_run_push(session_id: str, task_id: Any, event: dict[str, Any] | None, reason: str) -> None:
    """A scheduled run's own turn (its ``cron:<job>:<execution>`` task id; a
    later turn in the run's chat is a chat's): the push it sends is the run's
    outcome from here on (cron_push_outcomes), else ``reason`` says why none
    goes. Handed to the Bot Chat, the outcome waits for the note's push
    there; when the bot's own turn notifies, the plugin can't tie that reply
    to the run, so it may or may not have arrived."""
    job = cron_runs.job_id(None, task_id)
    if job is None:
        return
    try:
        home, execution = get_hermes_home(), cron_runs.execution_id(task_id)
        if event is not None:
            cron_push_outcomes.watch(home, event, job=job, execution=execution, session_id=session_id)
        else:
            handed_on = reason in (cron_runs.BOT_CHAT, cron_runs.BOT_CHAT_TURN)
            cron_push_outcomes.note(home, "uncertain" if handed_on else "muted", reason or "held_back",
                                    job=job, execution=execution, session_id=session_id)
    except Exception:  # noqa: BLE001 — the record never costs the turn
        logger.debug("conduit_push: couldn't record a scheduled push's outcome", exc_info=True)


def _run_push_held(event: dict[str, Any], reason: str, outcome: str = "uncertain") -> None:
    """A scheduled run's push held before it was queued: a call rang in its
    place (uncertain), or its chat was muted or on screen (muted)."""
    try:
        cron_push_outcomes.held(event, outcome, reason)
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: couldn't record a scheduled push's outcome", exc_info=True)


def _run_quiet_reason(session_id: str, task_id: Any, response: Any = None, failure: bool = False) -> str:
    """Why a scheduled run's quiet turn sends nothing, as its outcome says it."""
    if cron_runs.job_id(None, task_id) is None:
        return ""
    try:
        reason = cron_runs.quiet_reason(session_id, task_id, response, delivered=True, failure=failure)
    except Exception:  # noqa: BLE001
        reason = None
    if reason:
        return reason
    if response is not None and (is_silent_response(response)
                                 or compaction_skip.notice(response) == compaction_skip.SKIPPED_DETAIL):
        return cron_runs.NOTHING_TO_REPORT
    return "chat_muted" if failure and _chat_muted(session_id) else "held_back"


def _run_unsent_reason(session_id: str, started: float | None, platform: Any) -> str:
    """Why a scheduled run's reply, not quiet, still sends no push."""
    if _desktop_watched(session_id, started) or _conduit_watched(session_id, started):
        return "on_screen"
    if _chat_muted(session_id):
        return "chat_muted"
    if not _source_notifies(platform, session_id):
        return "source_off"
    return "held_back"


def _progress_quiet(session_id: str, turn_id: Any) -> bool:
    try:
        home = get_hermes_home()
        return explicit_progress.readiness.quiet(home, session_id, turn_id)
    except Exception:  # unknown eligibility metadata keeps normal notifications
        explicit_progress.readiness.clear()
        logger.debug("conduit_push: readiness lookup failed", exc_info=True)
        return False


def _work_turn_ended(session_id: str, response: Any) -> bool:
    try:
        return work_tool.turn_ended(session_id, response)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.warning("conduit_push: couldn't record a workstream's turn", exc_info=True)
        return False


def _slot(session_id: str, task_id: Any = None, key: str = "", *, turn_id: Any = None, keep: bool = False) -> str:
    """Which notification on the phone a turn's end replaces (#1579), when
    it isn't the chat's own: a conduit_notify key's, shared by this
    profile's chats and jobs, else a scheduled job's, so each run replaces
    the last instead of piling up (every run is a chat of its own). Only a
    run's own turn takes the job's, by its ``cron:<job>:<run>`` task id: a
    follow-up asked in an older run's chat keeps that chat's. The turn's
    slot is kept for a background task it started, which reports later,
    with the job, whose mute the task follows. ``keep`` leaves a slot the
    turn already took (its reply's) in place."""
    job = cron_runs.job_id(None, task_id)
    seed = f"key:{_current_profile()}:{key}" if key else f"cron:{_current_profile()}:{job}" if job else ""
    if (seed or job) and isinstance(turn_id, str) and turn_id:
        with _turn_slots_lock:
            if keep and (session_id, turn_id) in _turn_slots:
                return _turn_slots[(session_id, turn_id)][0]
            _turn_slots.pop((session_id, turn_id), None)
            _turn_slots[(session_id, turn_id)] = (seed, job or "")
            if key:
                _key_writers.pop(seed, None)
                _key_writers[seed] = session_id
                while len(_key_writers) > MAX_TURN_STARTS:
                    del _key_writers[next(iter(_key_writers))]
            if job and isinstance(task_id, str):
                # Each run's own chat, by its task id (cron:<job>:<execution>):
                # a report that didn't land opens the chat of its run, not of
                # a newer one that ended meanwhile (cron_bot_chat._run_chat).
                _run_chats.pop(task_id, None)
                _run_chats[task_id] = session_id
                while len(_run_chats) > MAX_TURN_STARTS:
                    del _run_chats[next(iter(_run_chats))]
            if job and (job, session_id) not in _job_run_chats:
                # The job's newest run is the one whose turn ended first
                # most recently: a later turn in an older run doesn't take it
                # back. Runs that overlap are ordered by when they first end,
                # and the record lives only as long as this process (after a
                # restart, a run's task reports in its own chat's slot).
                _job_run_chats[(job, session_id)] = None
                _job_runs.pop(job, None)
                _job_runs[job] = session_id
                for kept in (_job_runs, _job_run_chats):
                    while len(kept) > MAX_TURN_STARTS:
                        del kept[next(iter(kept))]
            while len(_turn_slots) > MAX_TURN_STARTS:
                del _turn_slots[next(iter(_turn_slots))]
    return seed


def _started_slot(session_id: str, turn_id: Any) -> tuple[str, str]:
    """The slot, and the scheduled job if any, of the turn that started a
    background task."""
    with _turn_slots_lock:
        slot, job = _turn_slots.get((session_id, turn_id), ("", "")) if isinstance(turn_id, str) else ("", "")
        # A task from an older run reports in that run's chat: the job's
        # slot, or the key it wrote, holds the newest run's report, which it
        # mustn't replace.
        if (job and _job_runs.get(job) != session_id) or (
                slot.startswith("key:") and _key_writers.get(slot, session_id) != session_id):
            slot = ""
        return slot, job


# (chat, turn) -> its slot and job, for a background task the turn started.
_turn_slots: dict[tuple[str, str], tuple[str, str]] = {}
# job -> the chat of its newest run, and every (job, chat) seen so far.
_job_runs: dict[str, str] = {}
# A run's task id (cron:<job>:<execution>) -> its chat.
_run_chats: dict[str, str] = {}
_job_run_chats: dict[tuple[str, str], None] = {}
# key slot -> the chat that wrote it last, whose notification a task from
# another chat mustn't replace.
_key_writers: dict[str, str] = {}
_turn_slots_lock = threading.Lock()


def _turn_end_missed(session_id: str, turn_id: str, live: bool = True) -> None:
    # The grace timer runs in the turn's own context (_later).
    if _settle_ready(session_id, turn_id, "done") and live:
        _quietly(live_activity.reporter.turn_ended, session_id, "done")


def _hold_unnamed_end(session_id: str) -> None:
    """A Hermes that names no turn and never reports its end still gets
    the Live Activity ended, after the grace; on_session_end or the chat's
    next turn takes the timer's place."""
    token = object()

    def missed() -> None:
        with _pending_lock:
            if _unnamed_ends.get(session_id, (None,))[0] is not token:
                return
            del _unnamed_ends[session_id]
        _quietly(live_activity.reporter.turn_ended, session_id, "done")

    # Registered before its timer starts, so a drop in between isn't lost.
    home = _turn_home()
    with _pending_lock:
        earlier = _unnamed_ends.pop(session_id, None)
        _unnamed_ends[session_id] = (token, None, home)
        overflow = []
        while len(_unnamed_ends) > MAX_TURN_STARTS:
            oldest = next(iter(_unnamed_ends))
            overflow.append((oldest, _unnamed_ends.pop(oldest)))
    if earlier is not None:
        _cancel(earlier[1])
    timer = _later(READY_GRACE_S, missed)
    with _pending_lock:
        if _unnamed_ends.get(session_id, (None,))[0] is token:
            _unnamed_ends[session_id] = (token, timer, home)
            timer = None
    _cancel(timer)  # dropped meanwhile
    # Far more chats than ever end at once: the oldest end now, in their own
    # homes, not the home of the turn that made room (notifier issue 1109).
    for old_session, (_, old_timer, old_home) in overflow:
        _cancel(old_timer)
        with _in_home(old_home):
            _quietly(live_activity.reporter.turn_ended, old_session, "done")


def _drop_unnamed_end(session_id: str) -> None:
    with _pending_lock:
        pending = _unnamed_ends.pop(session_id, None)
    if pending is not None:
        _cancel(pending[1])


def _settle_ready(session_id: str, turn_id: Any, outcome: str) -> bool:
    """Sends (``done``) or drops the reply held for this turn; False when
    none was held (already settled, or never held)."""
    with _pending_lock:
        if isinstance(turn_id, str) and turn_id:
            found = [_pending_ready.pop((session_id, turn_id), None)]
        else:
            # An end without its turn's id: a chat's turns run one at a
            # time, so whatever it holds is that turn's.
            found = [_pending_ready.pop(key) for key in [key for key in _pending_ready if key[0] == session_id]]
    found = [pending for pending in found if pending is not None]
    for ready, send, timer, _home, task_id in found:
        _cancel(timer)
        if outcome == "done":
            _finish_ready(session_id, ready, send, task_id)
    return bool(found)


def _finish_ready(session_id: str, ready: dict[str, Any] | None, send: bool, task_id: Any = None,
                  unnamed: bool = False) -> None:
    # In the chat's home: another chat's turn sends the oldest held replies
    # when too many are held (notifier issue 1109), and Hermes' close of a
    # chat runs on its own thread.
    if ready is not None and send and push_place.origin_session(session_id, task_id=task_id):
        if unnamed:
            # A turn Hermes names no id for ends after this hook: its end settles
            # the waiting push, as a named turn's end settles its held reply. A
            # report again after its end is the same turn's.
            with _continuable_lock:
                settled = _continuable_settled.get(session_id)
                if settled is not None and time.monotonic() - settled < CONTINUABLE_AGAIN_S:
                    return  # the run's push already went: this is the same report again
                # A turn already answered or dropped keeps its mark for the wait
                # that takes over.
                if _continuable_ends.get(session_id) not in ("answered", "dropped"):
                    _continuable_ends[session_id] = "waiting"
        _defer_continuable_cron_ready(session_id, ready, task_id)
        return
    with _in_session_home(session_id):
        # A job the user asked to be called about (#449) ends here: the call
        # request takes the place of the ready notification.
        if calls.turn_ended(session_id, "done", profile=_current_profile(), fallback=ready):
            # A call rang in its place; its fallback push, if it goes, decides again.
            if ready is not None and send:
                _run_push_held(ready, "call")
                _hold_catch_up(session_id)
            return
        if ready is not None and send:
            enqueue(ready)


# A continuable cron push's waits for its delivery (notifier #1576), so an
# unload stops them; a wait from an earlier load finds the count moved on.
_continuable_waits: set[Any] = set()
# Unnamed turns whose push is waiting ("waiting"), whose turn then answered
# ("answered") or failed or stopped ("dropped"): an answered end leaves the
# job's call to the push, and so does a chat's close after it; a dropped one's
# push never goes, as a named turn's dropped reply doesn't.
_continuable_ends: dict[str, str] = {}
# Each run's one waiting push: a report Hermes makes again for the same turn
# starts its own wait, which takes over from the earlier one, so one push goes.
_continuable_turns: dict[str, object] = {}
# When each run's push went, so the same unnamed report a moment later (Hermes
# names no turn to tell them apart) doesn't push or call again.
_continuable_settled: dict[str, float] = {}
CONTINUABLE_AGAIN_S = 60.0
_continuable_load = [0]
_continuable_lock = threading.Lock()


def _defer_continuable_cron_ready(session_id: str, ready: dict[str, Any], task_id: Any,
                                  deadline: float | None = None, load: int | None = None,
                                  turn: object | None = None) -> None:
    """Wait until cron delivery is admitted before retargeting its push.

    The turn-end hook runs before ``deliver=origin`` writes the report. Sending the
    push immediately can open a chat that does not contain the report.
    """
    load = _continuable_load[0] if load is None else load
    with _continuable_lock:
        if load != _continuable_load[0]:
            return
        if turn is None:
            turn = _continuable_turns[session_id] = object()
        elif _continuable_turns.get(session_id) is not turn:
            return  # a later report of this run waits in its place
    deadline = deadline if deadline is not None else time.monotonic() + 30.0
    state = cron_runs.delivery_confirmed(task_id)
    if state is None and time.monotonic() < deadline:
        # The wait's timer is kept in a cell its callback reads, so a callback
        # that runs before `_later` returns finds the cell empty, not unbound,
        # and marks it run, so its finished timer isn't kept until the unload.
        held: list[Any] = []
        ran = [False]

        def again() -> None:
            with _continuable_lock:
                ran[0] = True
                for timer in held:
                    _continuable_waits.discard(timer)
            _defer_continuable_cron_ready(session_id, ready, task_id, deadline, load, turn)
        timer = _later(0.25, again)
        if timer is not None:
            with _continuable_lock:
                if not ran[0]:
                    held.append(timer)
                    _continuable_waits.add(timer)
        return
    routed = dict(ready)
    destination_allowed, held_reason = True, ""
    if state is True:
        origin = push_place.origin_session(session_id, task_id=task_id)
        if origin:
            title = _session_title(origin)
            # A reply's own words title it by its chat: that chat is the origin now.
            # A conduit_notify headline keeps its title.
            if not ready.get("headline"):
                routed["title"] = title
            routed["session_id"] = origin
            routed["session_title"] = title
            routed["room"] = None
            # The chat a compression continues is the origin's, not the run's.
            root = _chat_root(origin)
            if root and root != origin and _event_session_key(root):
                routed["chat"] = root
            else:
                routed.pop("chat", None)
            # The origin chat's mute and screen apply: the run is only where the turn ran.
            # Nobody started this turn, so the chat counts as watched while it's on screen.
            on_screen = _origin_on_screen(origin)
            destination_allowed = not (on_screen or _chat_muted(origin))
            held_reason = "on_screen" if on_screen else "chat_muted"
    with _continuable_lock:
        if _continuable_turns.get(session_id) is not turn:
            return
        del _continuable_turns[session_id]
        dropped = _continuable_ends.pop(session_id, None) == "dropped"
        now = time.monotonic()
        for done in [sid for sid, at in _continuable_settled.items() if now - at >= CONTINUABLE_AGAIN_S]:
            del _continuable_settled[done]
        _continuable_settled[session_id] = now
    if dropped:
        # Its turn, which Hermes named no id for, failed or stopped: ended()
        # had nothing to mark it by.
        with _in_session_home(session_id):
            _hold_catch_up(session_id)
        return
    with _in_session_home(session_id):
        if calls.turn_ended(session_id, "done", profile=_current_profile(), fallback=routed):
            _run_push_held(routed, "call")
            _hold_catch_up(session_id)
            return
        if destination_allowed:
            enqueue(routed)
        else:
            _hold_catch_up(session_id)
            _run_push_held(routed, held_reason, outcome="muted")


def _continuable_end(session_id: str, answered: bool, *, turn_id: Any = None, interrupted: bool = False) -> bool:
    """An unnamed turn's end while its push waits for the report: answered, the
    push answers the job's call watch, not this end (True); failed or stopped, the
    push is dropped and the end goes on as usual (False). Hermes' close of the
    chat after the answered end (stopped, naming no turn) is the answered
    turn's too: True, and the push still goes. A later turn's failure (one
    that names its turn, or failed) is its own and goes on as usual."""
    with _continuable_lock:
        state = _continuable_ends.get(session_id)
        if state == "answered":
            unnamed = not isinstance(turn_id, str) or not turn_id  # Hermes passes "" for none too
            return answered or (unnamed and interrupted)
        if state != "waiting":
            return False
        _continuable_ends[session_id] = "answered" if answered else "dropped"
    return answered


def _unload() -> None:
    """Hermes unloads the plugin: replies held for a turn's end are
    dropped with their timers, held calls stay stored for the next load, the
    group room guards (memory, planner, cut-off, wakeups and disband
    cleanup, with a sweep that hasn't run yet) and the self-improvement
    setting's live read come off, the room turns it remembers are forgotten,
    batched work updates are dropped (the Bot Chat's digest carries them), and the delivery and Live Activity threads end (waiting about a second
    for a send in progress). Nothing more goes to the relay from this load."""
    with _approval_holds_lock:
        _approval_holds.clear()
    with _pending_lock:
        held = list(_pending_ready.values())
        _pending_ready.clear()
        unnamed = list(_unnamed_ends.values())
        _unnamed_ends.clear()
    for _ready, _send, timer, _home, _task_id in held:
        _cancel(timer)
    with _muted_approvals_lock:
        muted = list(_muted_approvals.values())
        _muted_approvals.clear()
    for _token, timer, _request in muted:
        _cancel(timer)
    with _continuable_lock:
        waits = list(_continuable_waits)
        _continuable_waits.clear()
        _continuable_ends.clear()
        _continuable_turns.clear()
        _continuable_settled.clear()
        _continuable_load[0] += 1
    for timer in waits:
        _cancel(timer)
    for _token, timer, _home in unnamed:
        _cancel(timer)
    explicit_progress.readiness.clear()
    calls.stop()
    pulse.stop()
    work_tool.stop()
    bot_chat_adopt.stop()
    room_memory.uninstall()
    voice_recall_coord.uninstall()
    room_planner.uninstall()
    room_cutoff.uninstall()
    room_wakeups.uninstall()
    room_cleanup.uninstall()
    room_reach.uninstall()
    cron_bot_chat.uninstall()
    compaction_skip.uninstall()
    resume_trace.uninstall()
    hidden_silence.uninstall()
    dictation_vocabulary.uninstall()
    carried_display.uninstall()
    carried_rows.uninstall()
    compacting_shown.uninstall()
    helper_holds.uninstall()
    helper_routes.uninstall()
    cron_recovery_scope.uninstall()
    goal_continuations.uninstall()
    room_rules.forget()
    review_notices.uninstall()
    forks.uninstall()
    bot_chat_desktop.uninstall()
    device_asks.uninstall()
    browser_look.uninstall()
    memory_scan.uninstall()
    deadline = time.monotonic() + 1.0
    live_activity.reporter.stop(timeout=max(0.0, deadline - time.monotonic()))
    _quietly(live_steps.forget)
    client.stop(timeout=max(0.0, deadline - time.monotonic()))


def _later(delay: float, work: Any) -> Any:
    # Under the profile that set the timer (see client.enqueue).
    timer = threading.Timer(delay, contextvars.copy_context().run, args=(work,))
    timer.daemon = True
    timer.start()
    return timer


def _cancel(timer: Any) -> None:
    cancel = getattr(timer, "cancel", None)
    if callable(cancel):
        cancel()


def _take_turn_start(turn_id: Any) -> float | None:
    """When this turn's pre_llm_call ran, if noted; the entry goes either way."""
    if not isinstance(turn_id, str) or not turn_id:  # Hermes passes a str
        return None
    with _turn_started_lock:
        return _turn_started.pop(turn_id, None)


def _desktop_watched(session_id: str, started: float | None) -> bool:
    try:
        return desktop_selected.quick(started) and desktop_selected.selected(get_hermes_home(), session_id)
    except Exception:  # noqa: BLE001 — can't tell, so the push goes out
        logger.debug("conduit_push: Desktop selection unreadable", exc_info=True)
        return False


def _conduit_watched(session_id: str, started: float | None) -> bool:
    try:
        return chat_on_screen.attended(started) and chat_on_screen.on_screen(get_hermes_home(), session_id)
    except Exception:  # noqa: BLE001 — can't tell, so the push goes out
        logger.debug("conduit_push: Conduit's on-screen chats unreadable", exc_info=True)
        return False


def _origin_on_screen(session_id: str) -> bool:
    """Whether a chat is open on screen now, on the desktop or in Conduit:
    for a continuable cron report landing in it, which nobody started."""
    try:
        home = get_hermes_home()
        return desktop_selected.selected(home, session_id) or chat_on_screen.on_screen(home, session_id)
    except Exception:  # noqa: BLE001 — can't tell, so the push goes out
        logger.debug("conduit_push: on-screen chats unreadable", exc_info=True)
        return False


def _cron_run(session_id: str, task_id: Any) -> bool:
    try:
        return cron_runs.job_id(session_id, task_id) is not None
    except Exception:  # noqa: BLE001 — can't tell, so it counts as a run and pushes
        logger.debug("conduit_push: couldn't tell whether this is a cron run", exc_info=True)
        return True


def _computer_in_use() -> bool:
    try:
        return chat_on_screen.computer_in_use(get_hermes_home())
    except Exception:  # noqa: BLE001 — can't tell, so the push goes out
        logger.debug("conduit_push: Conduit for desktop's in-use report unreadable", exc_info=True)
        return False


def _note_quiet_turn(session_id: str, quiet: bool, place: str = "", turn_id: Any = "", *,
                     unsent: bool = False) -> None:
    """Keeps this reply's push decision for Conduit for desktop
    (quiet_turns.py), with the chat's place (push_place) for its title and
    the turn, so its end can mark it unanswered; a store that can't be
    written lets its notification through."""
    if not session_id:
        return
    try:
        quiet_turns.QuietTurnStore(get_hermes_home()).note(session_id, quiet, place, turn_id, unsent=unsent)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't keep the reply's push decision", exc_info=True)


def _hold_catch_up(session_id: str) -> None:
    """The reply's push was settled without one going out, after its decision
    was kept: a phone catching up isn't handed it (quiet_turns.held)."""
    try:
        quiet_turns.QuietTurnStore(get_hermes_home()).held(session_id)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't mark the reply as not pushed", exc_info=True)


def _note_unanswered_turn(session_id: str, turn_id: Any) -> None:
    """A turn that ended failed or stopped sent no reply: the /waiting
    replies feed leaves its decision out (quiet_turns.ended)."""
    try:
        quiet_turns.QuietTurnStore(get_hermes_home()).ended(session_id, turn_id)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't mark the turn unanswered", exc_info=True)


def _note_failure_push(session_id: str, turn_id: Any, place: str) -> None:
    """A failed turn's push goes out, so Conduit for desktop notifies of it too, even when its reply would have
    stayed quiet (quiet_turns.failure_pushed)."""
    try:
        quiet_turns.QuietTurnStore(get_hermes_home()).failure_pushed(session_id, turn_id, place)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't mark the failed turn as pushed", exc_info=True)


def _chat_muted(session_id: str) -> bool:
    """Whether the user muted this chat in Conduit (chat_mute.py), or a chat
    it continues through compaction: Hermes compresses a long chat into a new
    session, which the mute set on the old one still covers."""
    if not session_id:
        return False
    try:
        store = chat_mute.ChatMuteStore(get_hermes_home())
        if not store.chats():
            return False  # nothing muted: no need to read the session store
        return store.muted([session_id]) or store.muted(_compaction_ancestors(session_id))
    except Exception:  # noqa: BLE001 — can't tell, so the push goes out
        logger.debug("conduit_push: muted chats unreadable", exc_info=True)
        return False


# A Hermes run's id (``run_<hex>``): the session key the approval hooks get in a session-stream run.
_RUN_ID = re.compile(r"run_[A-Za-z0-9_-]{1,128}")


def _guest_turn(session_id: str, session_key: str = "", *, turn_id: Any = None) -> bool:
    """Whether this is a guest's turn (guest access): the guest lane's turn
    ledger has a running or waiting turn under the session, the approval's
    session key (a guest run's id), or a session the chat continues through
    compaction (Hermes can move a turn to a new session mid-turn, before the
    stream reports it). A ledger that can't be read counts as the owner's
    turn, so the owner still hears it: the safe direction for a push. Only
    the error's code is logged. (The tool rules, guest_rules, fail the other
    way: _guest_sandbox.)

    For ordinary replies only. Approval hooks use _approval_route instead:
    missing run bindings and read failures must not produce owner prompts."""
    ids = [value for value in dict.fromkeys((session_id, session_key)) if value]
    if not ids or _owner_sent(session_id, turn_id):
        return False
    from . import guest_ledger

    try:
        home = get_hermes_home()
        if not _guest_ledger_exists(home):
            return False
        asked = _owner_chat_turn(session_id, turn_id, home) if turn_id else None
        if asked is not None:
            return asked[0] == "guest"  # what goes on after it is heard as any background result is
        return _find_guest_turn(home, ids, session_id, session_key) is not None
    except guest_ledger.LedgerReadError as exc:
        logger.warning("conduit_push: guest ledger unreadable (%s): the turn counts as the owner's", exc)
        return False
    except Exception as exc:  # noqa: BLE001 — a hook must never break the turn
        logger.warning("conduit_push: guest turn check failed (%s): the turn counts as the owner's",
                       type(exc).__name__)
        return False


def _guest_ledger_exists(home: Any) -> bool:
    """Whether the guest lane's turn ledger exists (one stat): with no guest
    ever, no hook reads anything more. Raises OSError when it can't be told."""
    from . import guest_lane, guest_ledger

    return (guest_ledger.ledger_root(home) / guest_lane.DIRECTORY / guest_ledger.FILE_NAME).exists()


def _find_guest_turn(home: Any, ids: list[str], session_id: str, session_key: str = "", *,
                     strict: bool = False) -> Any:
    """The running or waiting guest turn these ids name, read fresh: a run id
    as the session key decides alone, else any of ``ids``, else a session
    ``session_id`` continues through compaction (and with ``strict``, one
    that delegated it: a subagent's turn is its parent's). Raises
    guest_ledger.LedgerReadError when the ledger can't be read, and with
    ``strict`` sqlite3.Error when the session store can't be (without it,
    an unreadable store has no ancestors)."""
    return _guest_lookup(home, ids, session_id, session_key, strict=strict)[0]


def _guest_lookup(home: Any, ids: list[str], session_id: str, session_key: str = "", *,
                  strict: bool = False) -> tuple[Any, list[str] | None]:
    """_find_guest_turn's turn, and the sessions it walked back through from
    ``session_id`` (None when it never walked them), so a caller needs no
    second walk."""
    from . import guest_ledger

    if _RUN_ID.fullmatch(session_key or ""):
        return guest_ledger.guest_turn_for_session(home, session_key, by_run=True), None
    for value in ids:
        turn = guest_ledger.guest_turn_for_session(home, value)
        if turn is not None:
            return turn, None
    if not session_id:
        return None, []
    ancestors = (_compaction_ancestors(session_id, home=home, strict=True, delegated=True) if strict
                 else _compaction_ancestors(session_id))
    for value in ancestors:
        turn = guest_ledger.guest_turn_for_session(home, value)
        if turn is not None:
            return turn, ancestors
    return None, ancestors


def _compaction_ancestors(session_id: str, *, home: Any = None, strict: bool = False,
                          delegated: bool = False) -> list[str]:
    """The sessions ``session_id`` continues through compaction, nearest
    first, read from Hermes' session store (``home``'s, this profile's when
    None). Only a compression's continuation counts, by the rule chat usage
    keeps (dashboard/api/session_usage.py _continues, after hermes_state's
    _COMPRESSION_CHILD_SQL): a branch, a reset, a subagent's run or a tool's
    session is a chat of its own, so the walk stops there. With
    ``delegated`` (the guest rules) a delegated child's hop to the session
    that delegated it counts too, by its row's marks or by what
    subagent_start reported (a child Hermes hasn't written a row for yet).
    Empty when the store can't be read, or with ``strict`` the sqlite3.Error
    (the guest rules fail closed on it). No store at all has no ancestors
    (but those subagent_start reported)."""
    import sqlite3

    path = Path(get_hermes_home() if home is None else home) / "state.db"
    if not path.exists() and not delegated:
        return []
    columns = "id, source, parent_session_id, started_at, ended_at, end_reason, model_config"
    db = None
    if path.exists():
        try:
            db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
        except sqlite3.Error:
            if strict:
                raise
            return []
        db.row_factory = sqlite3.Row

    def row_of(value: str) -> dict | None:
        if db is None:
            return None
        found_row = db.execute(f"SELECT {columns} FROM sessions WHERE id = ?", (value,)).fetchone()
        return dict(found_row) if found_row else None

    try:
        found: list[str] = []
        current = session_id
        child = row_of(session_id)
        for _ in range(_LINEAGE_HOPS):
            spawned = _spawned_by(current) if delegated else ""
            parent_id = (child and child.get("parent_session_id")) or spawned
            if not parent_id or parent_id in found or parent_id == session_id:
                break
            parent = row_of(parent_id)
            if not (parent_id == spawned or (delegated and child is not None and _delegated_by(child, parent_id))):
                if parent is None or not _continues_compaction(child, parent):
                    break
            found.append(parent_id)
            current, child = parent_id, parent
        return found
    except sqlite3.Error:
        if strict:
            raise
        return []
    finally:
        if db is not None:
            db.close()


# Each running delegated child's parent session, as subagent_start reported it (the guest rules).
_child_parents: dict[str, str] = hook_gap.kept("child_parents", dict)
# Each running delegated child a guest's turn started: the ledger turn it was started in, or
# guest_rules.UNKNOWN when that couldn't be read. A background child outlives its parent's turn,
# so it is held to that guest's rules until it stops, never to the owner's next turn.
_child_guest_turns: dict[str, Any] = hook_gap.kept("child_guest_turns", dict)
_CHILD_PARENTS_MAX = 1024


def _spawned_by(session_id: str) -> str:
    with _children_lock:
        return _child_parents.get(session_id, "")


def _delegated_by(child: dict, parent_id: str) -> bool:
    """Whether ``child``'s row is a delegated child of ``parent_id``: Hermes
    marks one in its model_config (_delegate_from) or gives it its subagent
    source; a branch is a chat of its own."""
    try:
        config = json.loads(child.get("model_config") or "{}")
    except (TypeError, ValueError, RecursionError):
        config = {}
    config = config if isinstance(config, dict) else {}
    if config.get("_branched_from"):
        return False
    return config.get("_delegate_from") == parent_id or (child.get("source") or "").strip().lower() == "subagent"


# One rule for what continues a chat through compaction, shared with the guest lane's queue reads.
_continues_compaction = guest_admissions.continues_compaction


def _turn_source(platform: Any, session_id: str = "") -> str | None:
    """Where this turn's message was sent (reply_sources.turn_source), with
    the plugin's own answers first: its own work update was sent by no
    client (None), a turn Conduit reported sending on the gateway's
    authority is Conduit's, and a chat open on Conduit and another client counts
    as Conduit's while a Conduit has it on screen, since that Conduit is
    where the user is (Eric, 2026-11-09: Desktop open beside the phone kept
    the board rule and cards from the phone)."""
    if turn_surface.woken(session_id):
        return None
    transport = reply_sources.current_transport()
    source = reply_sources.turn_source(platform, transport)
    if transport is None and turn_surface.sent_from_conduit_on_authority(session_id):
        # The gateway's session authority binds no client to a turn; the
        # report Conduit sent ahead of it is what says it came from Conduit.
        # It outranks the platform's name: a local chat made without a source
        # is labelled cli, which turn_source reads as the terminal.
        return "conduit"
    if source is None and transport is None:
        # Any other client typing into a chat the authority runs says which
        # it is when it connects: Hermes Desktop, the web dashboard, the TUI
        # (notifier#1254).
        source = reply_sources.turn_client_source()
    if source is None and reply_sources.conduit_among(transport):
        try:
            if chat_on_screen.on_screen(get_hermes_home(), session_id):
                return "conduit"
        except Exception:  # noqa: BLE001 — unknown stays unknown
            logger.debug("conduit_push: Conduit's on-screen chats unreadable", exc_info=True)
    return source


def _source_notifies(platform: Any, session_id: str = "") -> bool:
    try:
        # The plugin's own work update was sent from no source the user
        # turned off, whichever client has the chat open.
        source = _turn_source(platform, session_id)
        return source is None or reply_sources.ReplySourcesStore(get_hermes_home()).notifies(source)
    except Exception:  # noqa: BLE001 — can't tell, so the push goes out
        logger.debug("conduit_push: reply source unreadable", exc_info=True)
        return True


def _on_session_end(**kwargs: Any) -> None:
    # Fires at the end of every turn, whatever happened (post_llm_call after
    # any turn with text, a failed one too): the one place a watched job's
    # failure or stop shows up, and where a held reply goes out.
    session_id = _text(kwargs.get("session_id"))
    if forks.inside():
        # Only when it started is forgotten, as for any turn's end (pre_llm_call).
        _quietly(pulse.turn_ended, session_id, kwargs.get("turn_id"))
        _quietly(work_tool.fork_ended, session_id)
        return
    if _is_child(session_id):
        return
    if _session_closed_after_turn(session_id, kwargs):
        return
    calls.note_scheduled_run(session_id, kwargs.get("task_id"), ended=True)
    _note_turn_ended(session_id)
    _quietly(live_steps.ended, session_id)
    # Its turn is over: the screen is free for the bot's other chats.
    _quietly(work_tool.screen_turn_ended, session_id)
    _end_parent_turn(session_id)
    _drop_unnamed_end(session_id)
    routing = _lead_routing(kwargs.get("turn_id"), end=True)
    _waits_only_turn(kwargs.get("turn_id"), end=True)
    # The work a failed answer to a work update was about, read before its note is dropped.
    work = _work_place(session_id, kwargs.get("turn_id"))
    _quietly(work_tool.forget_update_turn, kwargs.get("turn_id"))
    # A workstream's turn is settled with its reply, or as failed, and its
    # coordinator told (work_tool); a failed one sends no push of its own.
    workstream = _work_turn_finished(session_id, kwargs)
    # The key the turn wrote with conduit_notify: a failure replaces that
    # notification too, so a "Report in progress" doesn't outlive it.
    pulse_turn = pulse.is_pulse_turn(session_id, kwargs.get("turn_id"))
    # A Pulse turn keeps its chat's slot: a key is ignored there.
    written_key = notify_tool.drop(session_id)
    if pulse_turn:
        written_key = ""
    _quietly(pulse.turn_ended, session_id, kwargs.get("turn_id"))
    # A turn Hermes doesn't call failed but that didn't complete (it hit the
    # step limit) still answered: its reply goes out, not a failure. A Hermes
    # that doesn't say counts it failed, as before.
    answered = (not kwargs.get("interrupted") and kwargs.get("failed") is not True
                and (kwargs.get("completed") or kwargs.get("failed") is False))
    _quietly_progress(lambda: explicit_progress.readiness.ended(get_hermes_home(), session_id, kwargs.get("turn_id")))
    # A room turn's owner's answers are heard when it answered; a failed or stopped one, or one Hermes doesn't say
    # (its held reply is dropped too), is framed with them again.
    _quietly(room_asks.ended, lambda: PresentStore(get_hermes_home()), session_id, answered)
    _quietly(_room_work_ended, session_id, answered)
    _quietly(_link_asks_ended, session_id, answered)
    automation = _automation_turn(kwargs.get("platform"), session_id)
    if not pulse_turn and ((not workstream and not automation) or _has_live_turn(session_id)):
        # A Pulse turn, a workstream's or a script's never started a Live Activity, so there is none to end,
        # unless its start couldn't tell it was one (the work registry unreadable, or its id not yet recorded).
        _quietly(live_activity.reporter.turn_ended, session_id,
                 "done" if answered else "stopped" if kwargs.get("interrupted") else "failed")
    if answered:
        # A turn with no reply text skipped post_llm_call: its job and slot
        # are taken here for a background task it started.
        _slot(session_id, kwargs.get("task_id"), written_key, turn_id=kwargs.get("turn_id"), keep=True)
        if not _settle_ready(session_id, kwargs.get("turn_id"), "done") and not _continuable_end(session_id, True):
            calls.turn_ended(session_id, "done", profile=_current_profile(), fallback=None)
        # A voice job's chat leaves Desktop's list once Hermes has answered
        # what voice asked there (hermes-conduit#1124).
        try:
            voice_archive.archive_answered_job(get_hermes_home(), session_id)
        except Exception:  # noqa: BLE001 — a hook must never break the turn
            logger.debug("conduit_push: voice job archive check failed", exc_info=True)
        return
    # An end after the run's answered one (its chat's close) changes nothing: its
    # waiting push still goes and holds the job's call.
    if _continuable_end(session_id, False, turn_id=kwargs.get("turn_id"), interrupted=bool(kwargs.get("interrupted"))):
        return
    _settle_ready(session_id, kwargs.get("turn_id"), "dropped")
    # Its reply, if it wrote one, never goes out: the replies feed skips it.
    _note_unanswered_turn(session_id, kwargs.get("turn_id"))
    # Taken before any return: a background task this turn started follows
    # its job's mute and slot, even when the turn itself sends nothing.
    slot = _slot(session_id, kwargs.get("task_id"), written_key, turn_id=kwargs.get("turn_id"))
    if kwargs.get("interrupted"):
        calls.turn_ended(session_id, "stopped", profile=_current_profile(), fallback=None)
        return
    if pulse_turn:
        # Pulse records its own failures (``pulse status``).
        return
    if workstream:
        # The Bot Chat's reply to the work update is the one push, and a
        # call the user asked for on it still rings.
        calls.turn_ended(session_id, "failed", profile=_current_profile(), fallback=None)
        return
    if (cron_runs.quiet(session_id, kwargs.get("task_id"), delivered=True, failure=True)
            or _member_room_turn(session_id) or routing or automation or _chat_muted(session_id)
            or _room_muted(session_id)
            or _guest_turn(session_id, turn_id=kwargs.get("turn_id") or _latest_turn(session_id))):
        _note_run_push(session_id, kwargs.get("task_id"), None,
                       _run_quiet_reason(session_id, kwargs.get("task_id"), failure=True))
        # A muted cron job's failed run or a muted chat's, an agent's in a room someone else
        # hosts (where it shows), a room lead's routing pick (the lead
        # then takes the message itself), a script's or Kanban worker's
        # run (_automation_turn), or a run delivered to a Bot Chat (its
        # failure notice went there, with its push): no push and no
        # automatic alert call. A call the user asked for on this job (a
        # watch) still rings.
        calls.turn_ended(session_id, "failed", profile=_current_profile(), fallback=None)
        return
    # A failure in a room this Hermes hosts opens the room, as its reply does.
    room = _home_room(session_id)
    room_title = room[1] if room else ""
    where = "" if room else push_place.place(session_id, task_id=kwargs.get("task_id"), work=work)
    _note_failure_push(session_id, kwargs.get("turn_id"), where)
    failed = push_event(
        "turn.failed",
        identifier=event_id("failure", kwargs.get("turn_id"), session_id),
        session_id=session_id,
        profile=_current_profile(),
        profile_name=_bot_name(),
        title=f"Turn failed · {room_title}" if room_title else _titled("Turn failed", session_id),
        title_label="turn.failed",
        session_title=room_title or _session_title(session_id),
        room={"id": room[0]} if room else None,
        slot=slot,
        place=where,
    )
    # A scheduled run's failure notice is its push now (issue 1490).
    _note_run_push(session_id, kwargs.get("task_id"), failed, "")
    if calls.turn_ended(session_id, "failed", profile=_current_profile(), fallback=failed):
        _run_push_held(failed, "call")
        return
    # With alert calls on, a failed turn calls instead.
    if calls.failed_turn(session_id, profile=_current_profile(), fallback=failed, turn_id=kwargs.get("turn_id"),
                         task_id=kwargs.get("task_id")):
        _run_push_held(failed, "call")
        return
    enqueue(failed)


def _session_closed_after_turn(session_id: str, kwargs: dict[str, Any]) -> bool:
    """Whether this end is a chat's close (Hermes' session finalize: stopped,
    no turn named) after its last turn's own end was handled, with no turn
    started since: that end already settled everything, so the close is no
    stopped turn of its own (notifier issue 820). Only a handled end counts,
    never a start that is old or forgotten: a turn running for hours still
    ends on its close. A Hermes without pre_llm_call never says when a turn
    starts, so its ends count as before."""
    if not pulse.turns_marked or not kwargs.get("interrupted"):
        return False
    turn_id = kwargs.get("turn_id")
    if isinstance(turn_id, str) and turn_id:
        return False
    return _turn_end_handled(session_id)


def _on_session_finalize(**kwargs: Any) -> None:
    """A chat closed (Desktop let it go, /new, Hermes exiting). Hermes said
    so on_session_end just before, but skips that call when another chat's
    close is still in it: both name no turn, so its gate takes them for one
    call (NousResearch/hermes-agent#104865). A turn whose end wasn't handled
    then ends stopped, as on_session_end would have ended it; one whose end
    that call (or the turn's own) handled is left alone, so nothing happens
    twice. A Hermes without pre_llm_call can't say a new turn started, so
    there on_session_end stays the only close."""
    session_id = _text(kwargs.get("session_id"))
    if (not session_id or not pulse.turns_marked or _is_child(session_id)
            or _turn_end_handled(session_id)):
        return None
    with _in_session_home(session_id):
        _on_session_end(session_id=session_id, completed=False, interrupted=True, platform=kwargs.get("platform"))
    return None


# A pre-approval observer runs *before* Hermes sends the approval to the stream.
# Never wait for the stream in the observer. Only owner notification is deferred;
# these callbacks never answer an approval or authorize a tool.
_approval_holds: dict[tuple[str, str], object] = {}
_approval_holds_lock = threading.Lock()
_APPROVAL_RECHECKS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.0)


def _approval_route(kwargs: dict[str, Any], held: tuple[str, ...] = ()) -> tuple[str, tuple[str, ...]]:
    from . import guest_ledger

    key = _text(kwargs.get("session_key"))
    session = _text(kwargs.get("session_id"))
    if _owner_sent(session, kwargs.get("turn_id")):
        return "owner", ()  # a guest's message only waits behind it
    try:
        home = get_hermes_home()
        try:
            (guest_ledger.ledger_root(home) / guest_ledger.guest_lane.DIRECTORY / guest_ledger.FILE_NAME).stat()
        except FileNotFoundError:
            return ("unknown" if held else "owner"), ()
        if _owner_chat_turn(session, kwargs.get("turn_id"), home) is not None or _guest_child_turn([session]) is not None:
            return "guest", ()
        if _RUN_ID.fullmatch(key):
            return guest_ledger.approval_route(
                home, key, session, held, lambda: _compaction_ancestors(session, home=home, strict=True))
        ids = [value for value in (session, key) if value]
        if not ids:
            return "unknown", ()
        turn = _find_guest_turn(home, ids, session, strict=True)
        return ("guest" if turn else "owner"), ()
    except Exception as exc:  # noqa: BLE001 — uncertainty cannot become an owner card
        logger.warning("conduit_push: approval attribution unavailable (%s)", type(exc).__name__)
        return ("guest" if _guest_call(kwargs) else "unknown"), ()


def _pending_approval_id(kwargs: dict[str, Any]) -> str:
    """Hermes omits the request id on some hook versions. Pin the pending queue
    entry only when its command and description agree; never follow its successor."""
    try:
        from approval.gate import get_pending_gateway_approval
    except ImportError:
        return ""  # No checkable request on older Hermes: never release a held card.
    entry = get_pending_gateway_approval(kwargs["session_key"])
    if kwargs.get("request_id") and (not entry or entry.get("request_id") != kwargs["request_id"]):
        return ""
    if not entry or any(entry.get(k, "") != kwargs.get(k, "") for k in ("command", "description", "pattern_key")):
        return ""
    return _text(entry.get("request_id"))


def _hold_owner_approval(kwargs: dict[str, Any], candidates: tuple[str, ...]) -> None:
    try:
        request = _pending_approval_id(kwargs)
    except Exception:  # noqa: BLE001 — recheck only with an independent request identity
        request = ""
    # A hook-supplied id can be verified later even if the queue isn't readable yet.
    # Without either id, a retry could mistake a subsequent identical command for this one.
    request = request or _text(kwargs.get("request_id"))
    if not request:
        return
    key = (kwargs["session_key"], request)
    token = object()
    with _approval_holds_lock:
        if key in _approval_holds or len(_approval_holds) >= 64:
            return
        _approval_holds[key] = token

    def check(index: int, held: tuple[str, ...]) -> None:
        again = False
        try:
            with _approval_holds_lock:
                if _approval_holds.get(key) is not token:
                    return
            route, pending = _approval_route(kwargs, held)
            if route not in ("owner", "hold"):
                return
            if route == "hold" or _pending_approval_id(kwargs) != request:
                if index + 1 < len(_APPROVAL_RECHECKS):
                    schedule(index + 1, pending)
                    again = True
                return
            with _approval_holds_lock:
                if _approval_holds.get(key) is not token:
                    return
            _owner_approval(kwargs)
        except Exception as exc:  # noqa: BLE001 — no fallback to owner
            logger.warning("conduit_push: approval recheck stopped (%s)", type(exc).__name__)
        finally:
            if not again:
                with _approval_holds_lock:
                    if _approval_holds.get(key) is token:
                        del _approval_holds[key]

    def schedule(index: int, held: tuple[str, ...]) -> None:
        _later(_APPROVAL_RECHECKS[index], lambda: check(index, held))

    try:
        schedule(0, candidates)
    except Exception:  # noqa: BLE001 — couldn't start a timer
        with _approval_holds_lock:
            _approval_holds.pop(key, None)


def _ask_the_guest(kwargs: dict[str, Any]) -> None:
    """An approval in a guest's turn is answered by its guest before Hermes
    shows it, so nobody else with the chat open can (guest_desk). A Hermes that
    keeps no message queue sends it to the guest's own stream, as before."""
    from . import guest_desk

    turn_id: str | None = None
    try:
        home = get_hermes_home()
        if not guest_admissions.keeps_queue(home):
            return
        session = _text(kwargs.get("session_id"))
        found = _guest_child_turn([session])
        asked = _owner_chat_turn(session, kwargs.get("turn_id"), home) if found is None else None
        if asked is not None:
            turn_id = asked[1] if asked[0] == "guest" else None
        else:
            if found is None:
                ids = [value for value in (session, _text(kwargs.get("session_key"))) if value]
                found = _find_guest_turn(home, ids, session, _text(kwargs.get("session_key")), strict=True)
            turn_id = getattr(found, "id", None) or _guest_call(kwargs)
    except Exception as exc:  # noqa: BLE001 — as its tool call was found; when that isn't known, nobody says yes
        turn_id = _guest_call(kwargs)
        if turn_id is None:
            logger.warning("conduit_push: a guest's approval couldn't be put to them (%s): denied", type(exc).__name__)
    guest_desk.settle_with_guest(kwargs, turn_id)


def _pre_approval_request(**kwargs: Any) -> None:
    # A fork's approval isn't the chat's to ask: Hermes denies it for the
    # review, and the predict route refuses every tool.
    if kwargs.get("surface") == "smart" or forks.inside():
        return
    route, candidates = _approval_route(kwargs)
    if route == "guest":
        _ask_the_guest(kwargs)
    elif route == "hold":
        _hold_owner_approval(kwargs, candidates)
    elif route == "owner":
        _owner_approval(kwargs)


# An approval asked in a turn whose source the user muted (Settings >
# Notifications) is most likely answered right there, at the terminal or in the
# chat it came from: its push waits this long for that answer, then goes
# (notifier issue 1777, Eric 2026-12-23). Under the minute an alert call waits.
MUTED_APPROVAL_HOLD_S = 45.0
# (session key, _approval_named) -> the held push's token, timer and _queued_approval.
_muted_approvals: dict[tuple[str, str], tuple[object, Any, str | None]] = {}
_muted_approvals_lock = threading.Lock()


def _approval_source_muted(kwargs: dict[str, Any], session_id: str) -> bool:
    try:
        platform = "cli" if kwargs.get("surface") == "cli" else reply_sources.current_platform()
        return not _source_notifies(platform, session_id)
    except Exception:  # noqa: BLE001 — whose turn it is can't be told: it notifies
        return False


def _queued_approval(kwargs: dict[str, Any]) -> str | None:
    """The id Hermes' queue holds this very request under. "" when it isn't
    there: one asked at the terminal itself never is, and always reports how
    its prompt ended. None when the queue can't be read (an older Hermes)."""
    try:
        from approval.gate import list_gateway_approvals
        waiting = list_gateway_approvals(_text(kwargs.get("session_key")))
        asked = _text(kwargs.get("request_id"))
        same = ("command", "description", "pattern_key")
        return next((_text(entry.get("request_id")) for entry in reversed(waiting)
                     if (entry.get("request_id") == asked if asked
                         else all(entry.get(k, "") == kwargs.get(k, "") for k in same))), "")
    except Exception:  # noqa: BLE001 — go by what Hermes reports
        return None


def _hold_muted_approval(kwargs: dict[str, Any], named: str, send: Callable[[], None]) -> bool:
    """Sends an approval's push once nobody has answered it for
    MUTED_APPROVAL_HOLD_S. False when it can't be held, so it goes now."""
    session_key = _text(kwargs.get("session_key"))
    key, token, request = (session_key, named), object(), _queued_approval(kwargs)

    def due() -> None:
        with _muted_approvals_lock:
            held = _muted_approvals.get(key)
            if held is None or held[0] is not token:
                return
            del _muted_approvals[key]
        # One that was interrupted may never report an answer, and another
        # approval waiting in the chat by then isn't this one.
        if request:
            asked = _queued_approval({**kwargs, "request_id": request}) != ""
        else:
            asked = request == "" or _still_asked(session_key)
        if asked:
            _quietly(send)

    with _muted_approvals_lock:
        held = _muted_approvals.get(key)
        if held is not None and held[2] == request:
            return True  # the same one asked again (Hermes joins the two): its push is on its way
        if held is not None:
            _cancel(held[1])  # stopped, then asked anew: the new one waits its own time
            del _muted_approvals[key]
        if len(_muted_approvals) >= MAX_TURN_STARTS:
            return False
        try:
            _muted_approvals[key] = (token, _later(MUTED_APPROVAL_HOLD_S, due), request)
        except Exception:  # noqa: BLE001 — couldn't start a timer
            return False
    return True


def _drop_muted_approval(session_key: str, named: str) -> None:
    with _muted_approvals_lock:
        held = _muted_approvals.pop((session_key, named), None)
    if held is not None:
        _cancel(held[1])


def _approval_turn(kwargs: dict[str, Any]) -> str:
    """The session whose turn an approval holds up, "" when Hermes names none:
    a workstream's own for one its delegate agent asks (notifier issue 1897)."""
    session_id = _text(kwargs.get("session_id"))
    return (work_tool.agent_chat(session_id, _child_root(session_id)) if session_id else "") or session_id


# A chat's own route on this host, which names the session it was made for.
_LOCAL_ROUTE = re.compile(r"agent:[^:]+:local:dm:([^:\s]+)")


def _approval_chat(kwargs: dict[str, Any]) -> str:
    """The session whose chat shows an approval's card, which its push, call
    and Needs you row open. Hermes asks under ``session_key``, which on 1.x is
    the chat's route and no session it can resume (notifier issue 2076). A
    delegate agent's approval shows in the chat that started the agent."""
    session = _approval_turn(kwargs)
    parent = _spawned_by(_child_root(session)) if session else ""
    if session and not parent:
        return session
    # An agent's: the route names the chat itself, whichever agents between
    # them have ended since.
    key = _text(kwargs.get("session_key"))
    route = _LOCAL_ROUTE.fullmatch(key)
    if route:
        return route.group(1)
    seen = {session}
    while parent and parent not in seen:
        seen.add(parent)
        session, parent = parent, _spawned_by(_child_root(parent))
    return session or key


def _owner_approval(kwargs: dict[str, Any]) -> None:
    session_id = _text(kwargs.get("session_key"))
    description = _text(kwargs.get("description"))
    _quietly(live_activity.reporter.waiting,
             _text(kwargs.get("session_id")) or session_id, "approval")
    _quietly(live_steps.step, _text(kwargs.get("session_id")) or session_id, "approval")
    turn_session = _approval_turn(kwargs)
    wait_session = turn_session or session_id
    chat = _approval_chat(kwargs)
    _quietly(work_tool.needs_you, wait_session, description)
    _quietly(work_tool.steps_wait, wait_session, _approval_named(kwargs))
    # The event id deliberately excludes `id(kwargs)`: CPython recycles ids, so
    # a later, distinct approval with the same session/pattern/command could
    # collide and be silently deduped by the relay for 24h. `turn_id` (forwarded
    # by the approval hook) is stable across replays of one turn and distinct
    # across turns. When the hook carries no turn id, fall back to a unique id
    # per raise: two identical commands approved in sequence must both notify,
    # and the plugin's delivery queue never retries, so a stable id has no
    # at-least-once role to play there.
    turn_id = kwargs.get("turn_id") or uuid.uuid4().hex
    _command = kwargs.get("command") if isinstance(kwargs.get("command"), str) else ""
    # One in a room this Hermes hosts opens the room, whose card answers it.
    room = _home_room(_text(kwargs.get("session_id")) or session_id)
    room_title = room[1] if room else ""
    # The alert threads by session_key's chat root (push_event below); keep
    # that routing for the clear its answer sends, even without session_id.
    _root = _chat_root(session_id)
    queued: Any = False
    _remember_approval_routing(
        session_id, _root if _root and _root != session_id and _event_session_key(_root) else "",
        room[0] if room else "", _approval_named(kwargs), lambda: list_waiting())
    # A coordinated workstream's is named by its ref, as the Bot Chat's work
    # (notifier issue 908): this push is how the user hears of it.
    wait = "" if room_title else work_tool.wait_title(wait_session)
    named = room_title or wait
    event = push_event(
        "approval.needed",
        identifier=event_id("approval", session_id, turn_id, kwargs.get("pattern_key"), kwargs.get("command")),
        session_id=session_id,
        stored_session_id=chat,
        profile=_current_profile(),
        profile_name=_bot_name(),
        title=f"Approval needed · {named}" if named else _titled("Approval needed", session_id),
        title_label="approval.needed",
        session_title=named or _session_title(session_id),
        room={"id": room[0]} if room else None,
        # A workstream's ref already says where it is.
        place="" if named else push_place.place(wait_session, turn_id=turn_id),
        # No description: the phone writes the generic line in its language.
        body=description,
        # Attach the structured card so Conduit can render an answerable
        # approval from the push payload while backgrounded. Requires both a
        # session_key (to route the choice back via approval.respond) and a
        # description (the card's display text); without either, the
        # sanitizer would reject it anyway, so skip the dead build.
        # The command rides only sealed end to end (approval_decision,
        # client._sealed), so its notification shows what Approve runs
        # (hermes-conduit issue 3548).
        decision=(
            approval_decision(session_key=session_id, description=description, command=_command)
            if session_id and description
            else None
        ),
    )
    named_as = _approval_named(kwargs)

    def push() -> None:
        nonlocal queued
        queued = enqueue(event)
        if queued:
            # Its push went: the Bot Chat's answer to the wait needs none (notifier issue 908).
            _quietly(work_tool.wait_pushed, wait_session)

    def push_late() -> None:
        push()
        with _approval_routings_lock:
            routing = _approval_routings.get(session_id)
            newest = routing is None or not routing[2] or list(routing[2])[-1] == named_as
        if queued and newest:
            # Its notification may answer it from now on; its alert call keeps its minute.
            keep_waiting()

    held = _approval_source_muted(kwargs, _text(kwargs.get("session_id")) or session_id) \
        and _hold_muted_approval(kwargs, named_as, push_late)
    if not held:
        push()

    raised = time.monotonic()
    # Any approval the chat still waits on: its one held call is for them all. One the queue
    # doesn't hold (asked at a terminal, or an older Hermes) can't be looked up.
    still_asked = (lambda: _still_asked(session_id)) if _queued_approval(kwargs) else None

    def list_waiting() -> None:
        # Again when an approval delivered after this one is answered first: the
        # chat's one call and Needs you entry were that one's.
        # With alert calls on, an approval left unanswered for a minute calls the
        # user too (#449), beside the answerable notification.
        calls.alert(session_id, "approval", description, profile=_current_profile(),
                    turn_session_id=turn_session, opens=chat, age_s=time.monotonic() - raised, still_asked=still_asked)
        keep_waiting()

    def keep_waiting() -> None:
        # The command and description, for Conduit's "Needs you" list, and for a
        # call answered with no chat open (the Watch) to read out; its spoken
        # answer reaches Hermes from here (followed only with alert calls on).
        # Its notification's Approve or Deny (issue 3548) is passed on the same
        # way, whatever the alert calls, once its push went (Approve only for a
        # command the push could show: calls_store.answer_pushed_approval).
        if session_id and description and calls.note_waiting(
                session_id, "approval", turn_session_id=turn_session, opens=chat,
                description=description, command=_command, title=room_title or _session_title(session_id),
                room=room[0] if room else "",
                pushed=bool(queued)):
            calls.follow_approval(session_id, _command)

    list_waiting()


def _approval_named(kwargs: dict) -> str:
    """Which approval a pre_approval_request or post_approval_response is
    about, as Hermes passes both the same pattern and command ('' when it
    names neither): a quick turn's steps wait on each until it's answered."""
    pattern = kwargs.get("pattern_key") if isinstance(kwargs.get("pattern_key"), str) else ""
    command = kwargs.get("command") if isinstance(kwargs.get("command"), str) else ""
    return f"{pattern}\n{command}" if pattern or command else ""


def _still_asked(session_key: str) -> bool:
    """Whether Hermes still waits on an approval under ``session_key``: an
    interrupted one may never report its end, so its own queue has the last
    word where it can be read."""
    try:
        from approval.gate import get_pending_gateway_approval
        return get_pending_gateway_approval(session_key) is not None
    except Exception:  # noqa: BLE001 — an older Hermes: go by what was delivered
        return True


def _post_approval_response(**kwargs: Any) -> None:
    if forks.inside():
        return  # a fork's answer is no answer to the chat's approval (_pre_approval_request)
    session_key = _text(kwargs.get("session_key"))
    session_id = _text(kwargs.get("session_id"))
    # A later unbound guest turn or temporary ledger failure cannot undo
    # attribution already established when this run's owner card was sent.
    # Never treat an ambiguous *new* request as the owner's to get a clear.
    named = _approval_named(kwargs)
    if kwargs.get("surface") != "smart":  # a smart verdict's was never asked of the user
        _drop_muted_approval(session_key, named)
    others: tuple[str, ...] = ()
    newest = False
    with _approval_routings_lock:
        routing = _approval_routings.get(session_key)
        if routing is not None and named and "" not in routing[2]:
            delivered = routing[2]
            if named not in delivered:
                # Another request in this chat, whose card never went (held, or a smart
                # verdict): the delivered one still waits, so its card and call stay.
                return
            others = tuple(name for name in delivered if name != named)
            if kwargs.get("surface") == "smart":  # never delivered: it settles none of these
                if others:
                    return
            else:
                # Taken out here, under the lock: of two answered at once, the second finds
                # nothing left and clears the chat.
                newest = list(delivered)[-1] == named
                _approval_routings[session_key] = (
                    *routing[:2], {name: again for name, again in delivered.items() if name != named})
    notified = routing is not None
    if others and _still_asked(session_key):
        # One of several delivered here: the chat's notification stays for the others. Its one
        # call and Needs you entry (calls_store) were the newest's, so they go to the next newest.
        if newest:
            calls.cancel_alerts(session_key, "approval")
            with _approval_routings_lock:
                current = _approval_routings.get(session_key)
                again = current[2].get(others[-1]) if current is not None else None
            if again is not None:
                _quietly(again)
        _quietly(work_tool.steps_resume, _approval_turn(kwargs) or session_key, named)
        return
    if not notified and _approval_route(kwargs)[0] != "owner":
        return
    calls.cancel_alerts(session_key or session_id, "approval")
    if kwargs.get("surface") != "smart":  # a smart verdict sent no push to clear
        _quietly(_emit_approval_clear, session_key, session_id)
    _quietly(live_activity.reporter.thinking, session_id or session_key)
    _quietly(live_steps.step, _text(kwargs.get("session_id")) or session_key, "thinking")
    wait_session = _approval_turn(kwargs) or session_key
    _quietly(work_tool.answered, wait_session)
    if kwargs.get("surface") != "smart":  # nor did the chat wait on a smart verdict's (_pre_approval_request)
        _quietly(work_tool.steps_resume, wait_session, _approval_named(kwargs))


def _child_root(session_id: Any) -> str:
    """The id ``subagent_start`` reported for a delegated child that a compaction moved to a new one:
    its live step is kept under that."""
    value = _text(session_id)
    with _children_lock:
        learned = value in _child_sessions or value in _compacted_children
    if not learned:
        # On a Hermes that says it's inside a delegated child, _is_child never read this id's lineage:
        # read it now, so a compacted child's new id is learned once and found directly from then on.
        _is_child_session(value)
    with _children_lock:
        return _compacted_children.get(value, value)


def _pre_api_request(**kwargs: Any) -> None:
    session_id = _text(kwargs.get("session_id"))
    if not _is_child(session_id):
        _quietly(live_activity.reporter.thinking, session_id)
        _quietly(live_steps.step, session_id, "thinking")
    elif not forks.inside():
        _quietly(live_steps.agent_step, _child_root(session_id), "thinking")


def _post_api_request(**kwargs: Any) -> None:
    session_id = _text(kwargs.get("session_id"))
    if _is_child(session_id):
        return
    usage = kwargs.get("usage")
    if isinstance(usage, dict):
        from . import work_routes
        _quietly(work_routes.api, Path(get_hermes_home()), session_id, kwargs)
        _quietly(live_activity.reporter.context_used, session_id, usage.get("prompt_tokens"),
                 kwargs.get("context_length"))
    # The reply's speed (reply_speed.py): this call's tokens and writing time
    # added to its turn's, with the provider an aggregator such as OpenRouter
    # says served it.
    response = kwargs.get("response")
    upstream = response.get("upstream_provider") if isinstance(response, dict) else None
    try:
        reply_speed.ReplySpeedStore(get_hermes_home()).add_call(
            session_id, kwargs.get("turn_id"), kwargs.get("started_at"), kwargs.get("ended_at"),
            kwargs.get("first_chunk_at"), usage, upstream)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't keep the reply's speed", exc_info=True)


def _pulse_note(session_id: str, turn_id: Any, user_message: Any) -> str | None:
    try:
        return pulse.pre_llm_call(session_id, turn_id, user_message)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.warning("conduit_push: Pulse couldn't check this turn", exc_info=True)
        return None


def _work_turn_started(session_id: str) -> bool:
    try:
        return work_tool.turn_started(session_id)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't record a workstream's turn start", exc_info=True)
        return False


def _work_turn_finished(session_id: str, kwargs: dict[str, Any]) -> bool:
    try:
        return work_tool.turn_finished(session_id, failed=kwargs.get("failed") is True,
                                       interrupted=bool(kwargs.get("interrupted")),
                                       progress_turn=kwargs.get("turn_id") if kwargs.get("completed") is True
                                       and kwargs.get("failed") is False else None)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't settle the workstream's turn", exc_info=True)
        return False


def _has_live_turn(session_id: Any) -> bool:
    try:
        return isinstance(session_id, str) and live_activity.reporter.has_running_turn(session_id)
    except Exception:  # noqa: BLE001
        return False


def _work_place(session_id: Any, turn_id: Any) -> str:
    """The work a turn's answer to a work update was about, "" when it can't be
    read: a push is named without it (notifier#1170), never dropped."""
    try:
        return work_tool.update_place(session_id, turn_id)
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: couldn't read the work a turn reported on", exc_info=True)
        return ""


def _quietly_progress(function: Any) -> None:
    """Optional metadata must not break hooks or leave stale model opt-outs."""
    try:
        function()
    except Exception:
        explicit_progress.readiness.clear()
        logger.debug("conduit_push: readiness bookkeeping failed open", exc_info=True)


def _quietly(function: Any, *args: Any) -> None:
    """Lock Screen progress is an extra: it must never break a hook."""
    try:
        function(*args)
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: Live Activity update failed", exc_info=True)


def _note_guest_child(child: str, parent: str, parent_turn: Any = None) -> None:
    """Remember the guest turn a delegated child starts in (its parent's, or
    the one its parent was started in), so its calls keep that guest's
    rules after the parent's turn ends. A lookup that fails is UNKNOWN. With
    no guest ledger nothing is read."""
    if not parent or parent == child:
        return
    try:
        root = _child_root(parent)  # a compacted child's new id: learned here if it wasn't yet
    except Exception:  # noqa: BLE001 — unread: the id as reported
        root = parent
    inherited = _guest_child_turn([parent, root])
    if inherited is None:
        try:
            home = get_hermes_home()
            if not _guest_ledger_exists(home):
                return
            asked = _owner_chat_turn(parent, parent_turn, home)
            if asked is not None:
                from . import guest_ledger
                inherited = guest_ledger.turn_for_hooks(home, asked[1]) or guest_rules.GONE
            else:
                inherited = _find_guest_turn(home, [parent], parent, strict=True)
        except Exception:  # noqa: BLE001 — can't tell whose: held as strictly as a guest's
            inherited = guest_rules.UNKNOWN
        if inherited is None:
            return
    with _children_lock:
        # Marked running in the same hold its turn is kept in. No cap: an entry lives exactly as long as
        # its child's id in _child_sessions and goes with it at subagent_stop, so a running child never
        # loses the guest's rules however many there are.
        _child_sessions.add(child)
        _child_guest_turns[child] = inherited


def _guest_child_turn(ids: list[str]) -> Any:
    """The guest turn one of ``ids`` (a running delegated child, or its
    compacted continuation) was started in, as _note_guest_child kept it;
    None when none was."""
    with _children_lock:
        if not _child_guest_turns:
            return None
        for value in ids:
            found = _child_guest_turns.get(_compacted_children.get(value, value))
            if found is not None:
                # One an earlier load couldn't tell carries that load's mark, not this one's.
                return found if getattr(found, "id", None) else guest_rules.UNKNOWN
    return None


def _subagent_start(**kwargs: Any) -> None:
    child = _text(kwargs.get("child_session_id"))
    # A child's computer_use is its parent's turn on the screen.
    _quietly(screen_lock.child_started, child, _text(kwargs.get("parent_session_id")))
    if child:
        if not _note_owner_child(child, kwargs.get("parent_session_id"), kwargs.get("parent_turn_id")):
            _note_guest_child(child, _text(kwargs.get("parent_session_id")), kwargs.get("parent_turn_id"))
        with _children_lock:
            _child_sessions.add(child)
            parent = _text(kwargs.get("parent_session_id"))
            if parent and parent != child:
                if len(_child_parents) >= _CHILD_PARENTS_MAX and child not in _child_parents:
                    stale = next((key for key in _child_parents if key not in _child_sessions), None)
                    _child_parents.pop(stale if stale is not None else next(iter(_child_parents)), None)
                _child_parents[child] = parent
    # It shows under its parent's running turn, for a chat opened in another app (live_steps).
    _quietly(live_steps.agent_started, _text(kwargs.get("parent_session_id")), child, kwargs.get("child_goal"))
    # One a workstream started keeps it working past its own turn's end. An agent that started
    # it goes by the id it started with, which a compaction moved.
    _quietly(work_tool.agent_started, child, _child_root(kwargs.get("parent_session_id")),
             _text(kwargs.get("child_subagent_id")))


def _subagent_stop(**kwargs: Any) -> None:
    child = _text(kwargs.get("child_session_id"))
    owner = screen_lock.owner_of(child) if child else ""
    _quietly(screen_lock.child_stopped, child)
    if owner and owner != child and not _turn_running(owner):
        # A background child that outlived its parent's turn took the screen
        # for it: nothing else would let it go.
        _quietly(work_tool.screen_turn_ended, owner)
    if child:
        # Hermes reports the id the child ends under, which a compaction may
        # have moved from the one subagent_start reported.
        with _children_lock:
            reported = _compacted_children.get(child, child)
            unknown = reported not in _child_sessions and bool(_child_sessions)
            known = set(_child_sessions)
        if unknown:
            found = _continues_a_child(child, known)
            if isinstance(found, str):
                reported = found
        with _children_lock:
            _child_sessions.discard(reported)
            _child_parents.pop(reported, None)
            _child_parents.pop(child, None)
            _child_guest_turns.pop(reported, None)
            _child_guest_turns.pop(child, None)
            for learned in [key for key, root in _compacted_children.items() if root == reported]:
                del _compacted_children[learned]
        with _owner_turns_lock:
            _owner_children.difference_update((reported, child))
    parent = _text(kwargs.get("parent_session_id"))
    _quietly(work_tool.agent_stopped, reported if child else "", parent)
    if child:
        _quietly(live_steps.agent_ended, reported)
    # A subagent that ends inside the turn that started it (delegate_task
    # waits for it) is part of that turn's reply: only one that outlives it,
    # a background task, notifies. Nor does a nested one, or a muted cron job's.
    # The parent is asked about by id: this hook can run in the child's own
    # run, where Hermes' delegation flag describes the child.
    # A gateway-owned run's chat (local-…) names its job only through the
    # turn that started the task.
    # Its parent's home, not the launch profile's: this hook can run outside
    # the turn's context, and whether it notifies (the chat's or its job's
    # mute, its room) is read there too (notifier issues 1088, 1109).
    with _in_session_home(parent):
        _notify_background_task(parent, child, kwargs)


def _notify_background_task(parent: str, child: str, kwargs: dict[str, Any]) -> None:
    slot, job = _started_slot(parent, kwargs.get("parent_turn_id"))
    if (_inside_parent_turn(parent, kwargs.get("parent_turn_id")) or _is_child_session(parent)
            or cron_runs.quiet(parent, None) or (job and cron_runs.muted(job)) or _automation_session(parent)
            or _chat_muted(parent)):
        return
    status = _text(kwargs.get("child_status")) or "finished"
    # Hermes reports "completed" (else "failed", "timeout", "error"). Only a
    # finish gets the phone's own title and generic line, in its language; any
    # other ending keeps the host's words, which say how it ended.
    finished = status in ("finished", "completed")
    summary = plain_text(kwargs.get("child_summary"))
    # One a turn in a room this Hermes hosts started opens the room.
    room = _home_room(parent)
    room_title = room[1] if room else ""
    enqueue(push_event(
        "background_task.finished",
        identifier=event_id("subagent", kwargs.get("parent_turn_id"), child, status),
        session_id=parent,
        profile=_current_profile(),
        profile_name=_bot_name(),
        title=f"Task finished · {room_title}" if room_title else _titled("Task finished", parent),
        title_label="background_task.finished" if finished else "",
        session_title=room_title or _session_title(parent),
        body=summary or ("" if finished else f"A delegated task {status}."),
        room={"id": room[0]} if room else None,
        slot=slot,
        place="" if room else push_place.place(parent, job=job or None),
    ))


# Hermes' voice-live delegation note starts with this; used when the running
# Hermes has no voice-live module to import it from.
_VOICE_LIVE_NOTE_PREFIX = "[Note: this message is a delegation from a live spoken conversation"
_voice_live_prefix: str | None = None

PERSONA_VOICE_NOTE = (
    "[Spoken reply: keep your usual personality through word choice and tone, but everything you "
    "write will be read aloud, so write only words meant to be spoken. No stage directions or "
    "narrated actions (for example *sets down the gavel*), no sound effects, no emoji, no markdown.]"
)
# Added while a Conduit that shows cards is connected: what isn't spoken
# can still be seen.
SHOW_VOICE_NOTE = (
    "[The user's phone shows a screen during this call: put anything better seen than heard (a table, steps, "
    "a chart, code, images, links, and places as map cards) on it with conduit_show, then say in a sentence "
    "that it's there.]"
)


def _voice_note_prefix() -> str:
    global _voice_live_prefix
    if _voice_live_prefix is None:
        try:  # speech/voice/live_policy.py since Hermes 1.0.3, speech/voice/live.py since 0.23.6, tools/voice_live.py before
            try:
                from speech.voice.live_policy import VOICE_LIVE_TURN_NOTE
            except ImportError:
                try:
                    from speech.voice.live import VOICE_LIVE_TURN_NOTE
                except ImportError:
                    from tools.voice_live import VOICE_LIVE_TURN_NOTE

            prefix = VOICE_LIVE_TURN_NOTE if isinstance(VOICE_LIVE_TURN_NOTE, str) and VOICE_LIVE_TURN_NOTE else ""
        except Exception:  # noqa: BLE001 — an older Hermes, or none (tests)
            prefix = ""
        _voice_live_prefix = prefix or _VOICE_LIVE_NOTE_PREFIX
    return _voice_live_prefix


def _text_parts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [part["text"] for part in content
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)]
    return []


# How long _pre_llm_call goes on starting context steps. The session store's
# reads can each wait on a busy writer (room_rules.READ_TIMEOUT), and Hermes
# skips the whole hook at 30 s.
HOOK_BUDGET_S = 10.0


def _has_user_message(value: Any) -> bool:
    """Whether a turn's ``user_message`` carries words (not empty or blank)."""
    if isinstance(value, str):
        return bool(value.strip())
    return any(part.strip() for part in _text_parts(value))


def _emit_notifications_clear(*, kind: str, session_ids: Any = (), chat: str = "", slot: str = "",
                              request_id: str = "", room: str = "") -> None:
    """Records a content-free clear for this profile and queues it for every
    paired device. Never raises: a clear is cleanup, never a hook failure."""
    try:
        clear = notifications_clear.validate({
            "kind": kind, "session_ids": list(session_ids), "chat": chat,
            "slot": slot, "request_id": request_id, "room": room,
        })
    except Exception:  # noqa: BLE001 — malformed metadata clears nothing
        return
    try:
        notifications_clear.ClearStore(get_hermes_home()).record(clear)
    except Exception:  # noqa: BLE001 — a store fault never breaks a turn
        logger.debug("conduit_push: couldn't record a notification clear", exc_info=True)
    try:
        event = clear_event(profile=_current_profile(), **clear)
        if event:
            client.enqueue(event)
    except Exception:  # noqa: BLE001 — an older relay refuses it; cleanup is best effort
        logger.debug("conduit_push: couldn't queue a notification clear", exc_info=True)


def _emit_turn_start_clear(session_id: str, turn_id: Any = None) -> None:
    try:
        if _guest_turn(session_id, turn_id=turn_id):
            return
        root = _chat_root(session_id)
        chat = root if root and root != session_id else ""
        room = _home_room(session_id)
        _emit_notifications_clear(kind="completion", session_ids=[session_id], chat=chat,
                                  room=room[0] if room else "")
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't emit the turn's notification clear", exc_info=True)


# The last alert routing (chat, room id) each approval push used, by the
# session_key it named first, with the approvals (_approval_named) alerted
# under that key since its last clear, newest last, each with what lists it as
# waiting again (_owner_approval). The response hook gets that key even when it
# isn't given the wait session id again, so its clear matches the push.
_approval_routings: dict[str, tuple[str, str, dict[str, Callable[[], None]]]] = {}
_approval_routings_lock = threading.Lock()


def _remember_approval_routing(session_key: str, chat: str, room: str, named: str,
                               again: Callable[[], None]) -> None:
    key = _text(session_key)
    if not key:
        return
    with _approval_routings_lock:
        earlier = _approval_routings.pop(key, None)
        others = {name: kept for name, kept in earlier[2].items() if name != named} if earlier else {}
        _approval_routings[key] = (chat, room, {**others, named: again})
        while len(_approval_routings) > MAX_TURN_STARTS:
            del _approval_routings[next(iter(_approval_routings))]


def _take_approval_routing(session_key: str) -> tuple[str, str] | None:
    key = _text(session_key)
    if not key:
        return None
    with _approval_routings_lock:
        stored = _approval_routings.pop(key, None)
        return stored[:2] if stored is not None else None


def _approval_clear_routing(session_key: str, session_id: str = "") -> tuple[str, str, str, str]:
    """The approval alert push's own thread routing, seeded from session_key.

    ``_pre_approval_request`` pushes with ``session_id=session_key`` (its
    ``chat`` is the root of that id) and remembers the room its alert routed
    to. The clear seeds from the same key/chat and room, with ``session_id``
    kept as an extra id after the key. If that in-memory routing was lost
    (plugin restart/eviction), the room fallback reads the raw session id as
    the alert did, not the run key.
    """
    key = _text(session_key) or _text(session_id)
    wait = key
    root = _chat_root(key) if key else ""
    chat = root if root and root != key and _event_session_key(root) else ""
    room = _home_room(_text(session_id) or key) if key else None
    return key, wait, chat, room[0] if room else ""


def _emit_approval_clear(session_key: str, session_id: str = "") -> None:
    try:
        key, _wait, chat, room = _approval_clear_routing(session_key, session_id)
        stored = _take_approval_routing(key)
        if stored is not None:
            chat, room = stored
        ids: list[str] = []
        for value in (key, session_id):
            if _event_session_key(value) and value not in ids:
                ids.append(value)
        if not ids:
            return
        _emit_notifications_clear(kind="waiting", session_ids=ids, chat=chat, room=room)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't emit the approval's notification clear", exc_info=True)


def _turn_start_hidden(platform: Any, session_id: str, turn_id: Any, user_message: Any,
                       history: Any = None, pulse_note: Any = None) -> bool:
    """Whether this turn is hidden/automation/Pulse and must not clear a
    chat's unread completion notification: the same conditions that keep its
    reply push quiet in ``_post_llm_call``, plus a queued hidden wake (its
    history row is marked hidden or its message is a work update) and a
    member-room agent's hidden chat. Fails closed: if the check can't tell,
    the clear is skipped rather than risk clearing a real unread notification.
    """
    try:
        if pulse_note or pulse.is_pulse_turn(session_id, turn_id):
            return True
        if _automation_turn(platform, session_id):
            return True
        if work_tool.is_workstream(session_id):
            return True
        if turn_surface.woken(session_id):
            return True
        if _member_room_turn(session_id):
            return True
        if isinstance(user_message, str) and user_message.startswith("Work update from "):
            return True
        if compaction_skip._own_hidden_ask(history, user_message):
            return True
        return False
    except Exception:  # noqa: BLE001 — an uncertain hidden check keeps the notification
        logger.debug("conduit_push: couldn't tell whether this turn is hidden", exc_info=True)
        return True


def _guest_may_start(sender: tuple[str, str]) -> bool:
    """A guest's message in a chat the owner started runs only while their
    turn is still theirs: one revoked as it waited ends here, before the model
    reads it. Tells the turn's desk its rules hold (guest_desk.run_host)."""
    if sender[0] != "guest":
        return True
    from . import guest_desk, guest_ledger

    try:
        turn = guest_ledger.turn_for_hooks(get_hermes_home(), sender[1])
        guest = guest_rules.guest_record(get_hermes_home(), turn.guest_id) if turn is not None else None
        allowed = (guest is not None and guest.active and guest.mode == "shared" and turn.profile in guest.live_bots
                   and turn.state in ("running", "waiting"))
    except Exception as exc:  # noqa: BLE001 — can't tell: it doesn't run
        logger.warning("conduit_push: a guest's turn couldn't be checked (%s): not run", type(exc).__name__)
        allowed = False
    desk = guest_desk.find(sender[1])
    if allowed and desk is not None:
        desk.held.set()
    return allowed and desk is not None


def _pre_llm_call(**kwargs: Any) -> dict[str, str] | None:
    """Context for this turn: calls from Hermes the user declined or missed
    since the last turn of this chat (#449), where in Conduit the message
    was sent from (with the phone's state, when the user lets it go with
    each message), the voice persona hint, and which of the user's data
    Conduit shares here, to use before other routes."""
    started = _monotonic()
    session_id = _text(kwargs.get("session_id"))
    child = _is_child(session_id)
    if not child and not forks.inside() \
            and not _guest_may_start(_note_owner_turn(session_id, kwargs.get("turn_id"))):
        return {"action": "block", "message": "[SILENT]"}
    if not forks.inside():
        # A fork takes its chat's id but isn't a turn of it: the running
        # turn's entry stays for its tools.
        turn_surface.start_turn(session_id, kwargs.get("user_message"))
        # A scheduled run's turn is known by its task id from the start, for
        # an end that comes without it (hermes-conduit issue 4376).
        calls.note_scheduled_run(session_id, kwargs.get("task_id"), mark=False)
    if forks.inside():
        # Pulse holds a fork of its home chat as it holds the chat's turns:
        # only one that started after its attempt (pulse._held_home_turn).
        _quietly(pulse.note_started, session_id, kwargs.get("turn_id"))
    from . import work_prereqs
    if not child and not forks.inside() and work_prereqs.defer(work_tool._home(),kwargs):
        return {'action':'block','message':'[SILENT]'}
    if not child and not forks.inside() and work_tool.work_runtime.routine_ack(
            work_tool._home(),session_id,kwargs.get('user_message')):
        return {'action':'block','message':'[SILENT]'}
    if not child and not forks.inside() and work_tool.work_runtime.peer_receipt(
            work_tool._home(),session_id,kwargs.get('user_message')):
        return {'action':'block','message':'[SILENT]'}
    pulse_note = None if child else _pulse_note(session_id, kwargs.get("turn_id"), kwargs.get("user_message"))
    if (session_id and not child and not forks.inside()
            and _has_user_message(kwargs.get("user_message"))
            and not _turn_start_hidden(kwargs.get("platform"), session_id, kwargs.get("turn_id"),
                                       kwargs.get("user_message"), history=kwargs.get("conversation_history"),
                                       pulse_note=pulse_note)):
        _quietly(_emit_turn_start_clear, session_id, kwargs.get("turn_id"))
    if not child and not forks.inside():
        _quietly_progress(lambda: explicit_progress.readiness.started(get_hermes_home(), session_id, kwargs.get("turn_id")))
        _note_turn_starting(session_id)
    if pulse_note:
        # Pulse's own turn: no Lock Screen progress, and only its note.
        _note_turn_start(kwargs.get("turn_id"))
        return {"context": pulse_note}
    if not child:
        _note_turn_start(kwargs.get("turn_id"))
        _note_lead_routing(session_id, kwargs.get("turn_id"), kwargs.get("user_message"))
        # The ask a Bot Chat's quick steps hand on to a workstream (work_tool).
        _quietly(work_tool.note_turn_ask, session_id, kwargs.get("turn_id"), kwargs.get("user_message"))
        # A work update of waits only, whose answer sends no push (notifier issue 908).
        _quietly(work_tool.note_wait_wake, session_id, kwargs.get("turn_id"), kwargs.get("user_message"))
        # Which work a work update is about, for its answer's push to say (push_place).
        _quietly(work_tool.note_update_turn, session_id, kwargs.get("turn_id"), kwargs.get("user_message"))
        _start_parent_turn(session_id, kwargs.get("turn_id"))
        _drop_unnamed_end(session_id)
        if not forks.inside():
            # Every chat's turn, a workstream's too, has a step the bots lists can show (live_steps).
            # The home lookup inside _quietly too: a hook never breaks the turn (issue 1104).
            _quietly(lambda: live_steps.started(get_hermes_home(), session_id))
        # A workstream's hidden turn shows no Lock Screen progress, as Pulse's
        # doesn't; one that starts after its row settled (a follow-up queued
        # behind the last turn) puts it back to running.
        if _automation_turn(kwargs.get("platform"), session_id):
            _note_automation_session(session_id)
        elif not _work_turn_started(session_id):
            _quietly(live_activity.reporter.turn_started, session_id)
        # A voice chat archived when its call ended is in use again (#1124).
        try:
            voice_archive.bring_back(get_hermes_home(), session_id)
        except Exception:  # noqa: BLE001 — a hook must never break the turn
            logger.debug("conduit_push: voice chat un-archive check failed", exc_info=True)
    # A room with other people's agents gets its owner's rules and nothing
    # else: the notes below carry the owner's own data and calls.
    room_framing = _room_framing(session_id, kwargs.get("platform"), kwargs.get("user_message"))
    if room_framing:
        return {"context": room_framing}
    # Standing guidance an earlier turn's replayed context still holds is
    # left out (standing_notes, notifier#1476).
    told = _told(kwargs.get("conversation_history"))
    steps = [
        ("prerequisites", None if child or forks.inside() else (lambda: work_prereqs.context(work_tool._home(),session_id))),
        ("lost_jobs", None if child or forks.inside() else (lambda: work_tool.work_runtime.lost_note(work_tool._home(), session_id))),
        ("outcome", None if child else (lambda: calls.outcome_note(session_id))),
        ("turn_surface", None if child else (lambda: _turn_surface_note(kwargs.get("platform"), kwargs.get("user_message"), session_id, told))),
        ("voice", lambda: _voice_persona_note(kwargs.get("conversation_history"))),
        # Subagents can't use the shared data (each tool refuses them).
        ("conduit_first", None if child else (lambda: standing_notes.unless_told(conduit_first.note(), told))),
        # The user's computers this profile may drive (pc_control_tool), while one is on.
        ("computer", None if child else (lambda: standing_notes.unless_told(_computer_note(), told))),
        # A film's chat in Conduit Studio: what goes on its Plan's pages, and a nudge every few messages (studio_plan_note).
        ("studio_plan", None if child else (lambda: _studio_plan_note(session_id, kwargs.get("conversation_history"), told,
                                                                     kwargs.get("user_message")))),
        # What the user pinned to the chat's project: the whole board once, then a line per change (project_pins).
        ("project_pins", None if child else (lambda: _project_pins_note(session_id, kwargs.get("conversation_history")))),
        # A room's private chat is told which room it's about (room_chats).
        ("room_chat", None if child else (lambda: _room_chat_note(session_id))),
        # A room of only the owner's own Hermes runs as at home, which its turn is told (room_rules.OWN_FRAMING).
        ("own_room", lambda: _own_room_note(session_id, kwargs.get("user_message"))),
        # What linked people answered this chat's asks since (link_ask_tool), once.
        ("link_answers", None if child else (lambda: _link_answers_note(session_id))),
        # Same-session direction before the work board, including on automatic worker turns.
        ("direction", None if child or forks.inside() else (lambda: work_tool.work_intent.note(
            work_tool._home(),session_id,kwargs.get('conversation_history')))),
        # A coordinator Bot Chat's open work (work_tool).
        ("work_digest", None if child else (lambda: _work_digest(session_id, told, kwargs.get("conversation_history")))),
        # Another chat's own questions that still wait on the user (work_tool).
        ("asked", None if child else (lambda: _asked_note(session_id, turn_surface.turn_entry(session_id) == "spoken"))),
        # Reactions the user added to messages since (reactions), once.
        ("reactions", None if child else (lambda: reactions.note(session_id))),
        # Checklist cards the user ticked in Conduit since (checklist_store), once.
        ("checklist", None if child else (lambda: _checklist_note(session_id))),
        # Interactive cards the user changed in Conduit since (card_state_store), once.
        ("card_state", None if child else (lambda: _card_state_note(session_id))),
        # What wasn't drawn of the card the last reply wrote (card_markup), once.
        ("ui_card", None if child else (lambda: _ui_card_note(kwargs.get("conversation_history"), kwargs.get("platform"), session_id))),
        # A card's tap button the user tapped, with their message about it (card_actions), once.
        ("tap", None if child else (lambda: _tap_note(session_id, kwargs.get("user_message")))),
        # "@pulse" typed in this message: its turn adds it to Pulse, or the plugin does (pulse_tag).
        ("pulse_tag", None if child or forks.inside() else (
            lambda: _pulse_tag_note(session_id, kwargs.get("turn_id"), kwargs.get("user_message"), kwargs.get("platform")))),
        # Reviews this chat showed that still wait on a round or the user's marks (show_tool), by id.
        ("review", None if child else (lambda: _review_note(session_id))),
        # When to draw a board instead of writing it out (show_tool).
        ("board", None if child else (lambda: _untold_board_rule(kwargs.get("platform"), session_id, told))),
        # A call watch's run on an older prompt: how to reach the report (call_watches).
        ("watch_run", None if child else (lambda: _watch_run_note(session_id, kwargs.get("task_id"), kwargs.get("turn_id")))),
        ("progress", None if child or forks.inside() else (lambda: standing_notes.unless_told(notify_tool.progress_note(), told))),
    ]
    context = "\n\n".join(note for note in _run_notes(steps, started) if note)
    return {"context": context} if context else None


# Notes that are only told on the turn they belong to, run before every step
# that can wait on a store: a slow turn must not be the one to drop them (a
# tap's note is heard only on the turn of its message, a call watch's run has
# no later turn, the surface line is taken by the hash of this turn's message
# and the voice hint is read from this turn's own history row). They still sit
# where they did in the context. They read memory and small files; the surface
# line's phone state is one read of the phone store (as it was before, it waits
# on that store's own busy timeout at most).
UNREPEATABLE_STEPS = ("turn_surface", "voice", "tap", "pulse_tag", "watch_run")


_monotonic = time.monotonic  # the clock _run_notes reads; tests patch this, not the process-wide time module


def _run_notes(steps: list[Any], started: float) -> list[str | None]:
    """The notes of the steps, in their order. Those of UNREPEATABLE_STEPS run
    first and always; the others start only while the hook is inside
    HOOK_BUDGET_S from ``started``, since Hermes drops a hook that runs to 30 s.
    A step left out ran nothing, and what it tells is still there next turn,
    because none of them is tied to this turn's message."""
    live = [step for step in steps if step[1] is not None]
    notes: dict[str, str | None] = {}
    skipped: list[str] = []
    for name, step in sorted(live, key=lambda named: named[0] not in UNREPEATABLE_STEPS):
        if name not in UNREPEATABLE_STEPS and _monotonic() - started > HOOK_BUDGET_S:
            skipped.append(name)
            continue
        notes[name] = step()
    if skipped:
        logger.warning("conduit_push: pre_llm_call took %.1f s, over %g s; skipped %s this turn",
                       _monotonic() - started, HOOK_BUDGET_S, ", ".join(skipped))
    return [notes.get(name) for name, _ in live]


def _project_pins_note(session_id: str, history: Any) -> str | None:
    """The chat's project pinboard, as project_pins.note tells it: the folder
    is the chat's own (Hermes' session row), mapped to this host for a Docker
    profile, and the board the nearest one above it."""
    try:
        home = get_hermes_home()
        cwd = str(push_place._session_row(home, session_id).get("cwd") or "").strip()
        if not cwd:
            return None
        seen = cwd
        try:
            from hermes_cli.web_server_files import _agent_fs_path

            cwd = str(_agent_fs_path(cwd, profile_home=home))
        except Exception:  # noqa: BLE001 — an older Hermes: the chat's paths are this host's
            pass
        folder = project_pins.find_board(cwd)
        if not folder:
            return None
        # Read on this host, named as the chat sees it (a Docker profile's
        # container path), so the paths it's told open in its terminal.
        shown = None
        if seen != cwd:
            shown = os.path.normpath(os.path.join(seen, os.path.relpath(folder, os.path.realpath(cwd))))
            # A board above what the container mounts isn't the chat's to open.
            if os.path.realpath(str(_agent_fs_path(shown, profile_home=home))) != folder:
                return None
        return project_pins.note(folder, standing_notes.replayed(history), shown=shown)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: project pinboard note failed", exc_info=True)
        return None


def _computer_note() -> str | None:
    try:
        from . import pc_control_tool

        return pc_control_tool.note()
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: computer note failed", exc_info=True)
        return None


def _watch_run_note(session_id: str, task_id: Any, turn_id: Any = None) -> str | None:
    try:
        return call_watches.run_note(session_id, task_id, turn_id)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: call watch prompt refresh failed", exc_info=True)
        return None


def _checklist_note(session_id: str) -> str | None:
    try:
        from . import checklist_store

        return checklist_store.ChecklistStore(get_hermes_home()).note(session_id)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: checklist note failed", exc_info=True)
        return None


def _card_state_note(session_id: str) -> str | None:
    try:
        from . import card_state_store

        return card_state_store.CardStateStore(get_hermes_home()).note(session_id)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: card state note failed", exc_info=True)
        return None


def _ui_card_note(history: Any, platform: Any, session_id: str) -> str | None:
    try:
        from . import card_markup

        # Only Conduit draws the block: elsewhere it's code, and whole.
        if not turn_surface.woken(session_id) and _turn_source(platform, session_id) != "conduit":
            return None
        return card_markup.problems_note(history)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: reply card note failed", exc_info=True)
        return None


def _tap_note(session_id: str, user_message: Any) -> str | None:
    try:
        from . import card_actions

        return card_actions.TapStore(get_hermes_home()).note(
            session_id, user_message, forward=lambda ref, text: work_tool.forward_review(session_id, ref, text))
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: card tap note failed", exc_info=True)
        return None


def _board_rule(platform: Any, session_id: str = "") -> str | None:
    try:
        # The plugin's own work update into a Bot Chat, Conduit's chat, gets
        # Conduit's rule whichever client has it open (show_tool draws its
        # cards there too).
        woken = turn_surface.woken(session_id)
        source = "conduit" if woken else _turn_source(platform, session_id)
        # A call is the whole profile's: a message typed in a chat meanwhile, or
        # a work update, isn't spoken.
        entry = turn_surface.turn_entry(session_id)
        spoken = entry == "spoken" or (entry is None and not woken and calls.in_call())
        return show_tool.board_rule(source, desktop_half=_desktop_half_live, spoken=spoken)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: board rule failed", exc_info=True)
        return None


def _untold_board_rule(platform: Any, session_id: str, told: standing_notes.Told) -> str | None:
    return standing_notes.unless_told(_board_rule(platform, session_id), told, slot=show_tool.BOARD_RULE_SLOT)


def _told(history: Any) -> standing_notes.Told:
    """Whether this chat's replayed context already holds a note (standing_notes)."""
    try:
        return standing_notes.told_by(standing_notes.replayed(history))
    except Exception:  # noqa: BLE001 — a hook must never break the turn; every note is told
        logger.debug("conduit_push: couldn't read the replayed context", exc_info=True)
        return standing_notes.never_told


def _work_digest(session_id: str, told: standing_notes.Told = standing_notes.never_told,
                 history: Any = None) -> str | None:
    try:
        return work_tool.digest(session_id, told=told, history=history)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: work digest failed", exc_info=True)
        return None


def _asked_note(session_id: str, spoken: bool) -> str | None:
    try:
        return work_tool.asked_note(session_id, spoken)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: asked note failed", exc_info=True)
        return None


def _link_asks_ended(session_id: str, answered: bool) -> None:
    """A private turn's answers from linked people are heard when it answered (link_ask_tool)."""
    link_ask_tool.ended(_LazyAsks(), session_id, answered)


class _LazyAsks:
    """The installation's asks, read only when a turn has answers to mark heard."""

    def mark_heard(self, ask_ids: Any) -> None:
        link_asks.Asks(room_identity.root_home(get_hermes_home())).mark_heard(ask_ids)


def _link_answers_note(session_id: str) -> str | None:
    try:
        home = get_hermes_home()
        if not (room_identity.root_home(home) / room_identity.DIRECTORY / link_asks.FILE_NAME).exists():
            return None
        lines = link_ask_tool.frame(link_asks.Asks(room_identity.root_home(home)), _current_profile(), session_id)
    except Exception:  # noqa: BLE001 — a hook must never break the turn; the answers wait for the next one
        logger.debug("conduit_push: couldn't read the answers to this chat's asks", exc_info=True)
        return None
    if not lines:
        return None
    return "Answers to your asks to linked people (conduit_ask_linked):" + "".join(f"\n- {line}" for line in lines)


def _own_room_note(session_id: str, prompt: Any = None) -> str | None:
    """OWN_FRAMING for a turn in a room of only the owner's own Hermes, with
    the pictures its messages name (Hermes' peer route carries none to the
    far Hermes, so the agent sees one only by looking); None for any other."""
    if not session_id:
        return None
    try:
        turn = room_rules.room_turn(session_id, get_hermes_home())
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: own room note failed", exc_info=True)
        return None
    if turn is None or not turn.own:
        return None
    try:
        pictures = room_rules.turn_pictures_line(prompt)
    except Exception:  # noqa: BLE001 — the note goes without it
        pictures = None
    return room_rules.OWN_FRAMING + (f"\n- {pictures}" if pictures else "")


def _studio_plan_note(session_id: str, history: Any, told: standing_notes.Told, user_message: Any = None) -> str | None:
    try:
        from . import studio_plan_note

        return studio_plan_note.note(get_hermes_home(), session_id, _current_profile(), history,
                                     session_titles.title, told=told, user_message=user_message)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: studio plan note failed", exc_info=True)
        return None


def _room_chat_note(session_id: str) -> str | None:
    try:
        return room_chats.note(session_id, get_hermes_home())
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: room chat note failed", exc_info=True)
        return None


def _transform_tool_result(**kwargs: Any) -> str | None:
    """session_search's result without the sessions of rooms with other
    people's agents (room_rules), a cron job's with what Conduit does
    with its Bot Chat reports (cron_bot_chat), and a shared-browser tool's
    that nothing answered with why that is in Conduit, its refusal of a
    key with nothing named to press with how a key is pressed on the page
    itself, or its close of a tab with what Conduit for desktop did with it
    (turn_surface); None leaves any other result as it is."""
    if kwargs.get("tool_name") == cron_bot_chat.CRON_TOOL:
        try:
            return cron_bot_chat.annotate(kwargs.get("tool_name"), kwargs.get("result"))
        except Exception:  # noqa: BLE001 — a hook must never break the turn
            logger.debug("conduit_push: cron result note failed", exc_info=True)
            return None
    if kwargs.get("tool_name") in turn_surface.BROWSER_TOOLS:
        try:
            # A tool an execute_code script calls comes with no session id, only the script's task
            # (_pre_tool_call): it is that script's chat, whose browser it uses.
            try:
                session_id = work_tool.code_chat(kwargs.get("session_id"), kwargs.get("turn_id"),
                                                 kwargs.get("task_id"))[0]
            except Exception:  # noqa: BLE001 — as the hook named it
                session_id = kwargs.get("session_id")
            try:
                at_work = work_tool.in_workstream(session_id)
            except Exception:  # noqa: BLE001 — told as a chat's, which holds for a workstream too
                at_work = False
            return (turn_surface.browser_unanswered(kwargs.get("tool_name"), kwargs.get("result"), at_work)
                    or turn_surface.press_on_page(kwargs.get("tool_name"), kwargs.get("result"))
                    or turn_surface.close_outcome(kwargs.get("tool_name"), kwargs.get("result"), session_id))
        except Exception:  # noqa: BLE001 — a hook must never break the turn
            logger.debug("conduit_push: shared browser note failed", exc_info=True)
            return None
    if kwargs.get("tool_name") != room_rules.SEARCH_TOOL:
        return None
    result = kwargs.get("result")
    args = kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {}
    profile = args.get("profile")
    session_arg = args.get("session_id")
    if not str(profile or "").strip() and isinstance(session_arg, str) and "/" in session_arg:
        # A <profile>/<id> link: Hermes takes what's before the slash as the
        # profile, as here (tools/session_search_tool). With an "@session:"
        # prefix left on, that profile fails Hermes' own check, and the search
        # answers with an error before anything is read.
        profile = session_arg.partition("/")[0]
    try:
        home = get_hermes_home()
    except Exception:  # noqa: BLE001
        home = None
    try:
        filtered = room_rules.filter_search(result, home, profile)
    except Exception:  # noqa: BLE001 — never let a room's session through unchecked
        room_rules.warn_often("search check", "conduit_push: couldn't check a past-chat search for group rooms")
        if room_rules.mentions_rooms(result):
            return json.dumps({"success": False, "error": room_rules.SEARCH_FAILED})
        filtered = None
    # Then a Private guest's chats (guest_rules), on what the room rules kept.
    guest = _guest_search(kwargs, filtered if filtered is not None else result, home, profile)
    return guest if guest is not None else filtered


def _guest_search(kwargs: dict[str, Any], result: Any, home: Any, profile: Any) -> str | None:
    """guest_rules.filter_search for this search's turn; None with no guest
    ledger (one stat). Fails closed: a turn that can't be told apart keeps
    nothing."""
    try:
        # An execute_code script's search is its chat's (_pre_tool_call).
        session_id, turn_id = work_tool.code_chat(kwargs.get("session_id"), kwargs.get("turn_id"),
                                                  kwargs.get("task_id"))
        kwargs = {**kwargs, "session_id": session_id, "turn_id": turn_id}
    except Exception:  # noqa: BLE001 — as the hook named it; the task id is still one of its ids
        pass
    turn = _guest_sandbox(kwargs)
    if turn is None:
        try:
            if home is None or not _guest_ledger_exists(home):
                return None
        except Exception:  # noqa: BLE001 — it may exist: checked as an unknown turn's
            turn = guest_rules.UNKNOWN
    args = kwargs.get("args")
    return guest_rules.filter_search(result, home, turn, profile=profile, roles=(args if isinstance(args, dict) else {}).get("role_filter"), lineage=lambda session_id, searched:
                                     _compaction_ancestors(session_id, home=searched, strict=True))


def _search_unchecked(**kwargs: Any) -> str | None:
    """The answer for a past-chat search Hermes didn't wait to have checked
    (hook_gap): a failed one. Whose chats are in it takes the stores to tell,
    and they may be what was slow. None for any other result."""
    if kwargs.get("tool_name") != room_rules.SEARCH_TOOL:
        return None
    return json.dumps({"success": False, "error": room_rules.SEARCH_FAILED})


def _transform_llm_output(**kwargs: Any) -> str | None:
    """A reply with its work links as the plugin writes them (work_tool.
    mend_links), the line for what its turn added to Pulse (pulse_tag), and
    a room reply with credential-shaped text replaced; None leaves the reply
    as it is."""
    text = kwargs.get("response_text")
    if not isinstance(text, str):
        return None
    if not text:
        # A turn that said nothing still gets its Pulse line (pulse_tag).
        session_id = _text(kwargs.get("session_id"))
        if _in_room_with_others(session_id, kwargs.get("platform")):
            return None
        return _pulse_lined("", session_id, kwargs.get("turn_id"), kwargs.get("platform")) or None
    try:
        mended = work_tool.mend_links(text)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't check a reply's work links", exc_info=True)
        mended = None
    reply = mended or text
    session_id = _text(kwargs.get("session_id"))
    if not _in_room_with_others(session_id, kwargs.get("platform")):
        rescued = _rescued_shows(reply, session_id, kwargs.get("turn_id"))
        reply = rescued if rescued is not None else reply
        filled = _filled_cards(reply, session_id, kwargs.get("turn_id"))
        reply = filled if filled is not None else reply
        lined = _pulse_lined(reply, session_id, kwargs.get("turn_id"), kwargs.get("platform"))
        reply = lined if lined is not None else reply
        return reply if reply != text else None
    # A room's reply gets no Pulse line (the tag is one person's, in their own
    # chat), and one the model wrote out itself means nothing there either.
    try:
        cleaned = pulse_tag.clean(reply)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        cleaned = None
    reply = cleaned if cleaned is not None else reply
    scrubbed = room_rules.scrub(reply)
    return scrubbed if scrubbed != text else None


def _pulse_tag_note(session_id: str, turn_id: Any, message: Any, platform: Any) -> str | None:
    """What a turn whose message holds "@pulse" is told (pulse_tag.start),
    and the tag kept for the reply's line. Not a workstream's turn or an
    automation's: their messages are written for them, and one that quotes
    the user's tag would add it twice."""
    if _automation_turn(platform, session_id) or work_tool.is_workstream(session_id):
        return None
    if "@pulse" in str(message).lower() and _guest_turn(session_id, turn_id=turn_id):
        return None  # Pulse is the owner's
    return pulse_tag.start(session_id, turn_id, message)


def _pulse_lined(text: str, session_id: str, turn_id: Any, platform: Any) -> str | None:
    """The reply with the line for what its turn added to Pulse (pulse_tag.
    finish), a tagged message the model added nothing for added here first;
    and without any such line the model wrote out itself. None when the
    reply stays as it is."""
    if forks.inside() or _is_child(session_id):
        return None
    try:
        cleaned = pulse_tag.clean(text)
        reply = text if cleaned is None else cleaned

        def draws() -> bool:
            # Where a reply is spoken, the model's words say it; a messaging
            # platform or an older Conduit shows the line as text, and so
            # does Hermes' terminal or its own dashboard, whose turn no
            # Conduit sent, even with a Conduit that draws it signed in.
            return (turn_surface.from_conduit(session_id)
                    and turn_surface.turn_entry(session_id) != "spoken" and not calls.in_call()
                    and not reply_sources.is_messaging(str(platform or ""))
                    and PresentStore(get_hermes_home()).has_feature_everywhere(pulse_tag.FEATURE))

        lined = pulse_tag.finish(reply, session_id, turn_id, home=Path(get_hermes_home()), draws=draws,
                                 ask=pulse.tag_reader())
        return lined if lined is not None else cleaned
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't add a reply's Pulse line", exc_info=True)
        return None


def _rescued_shows(text: str, session_id: str, turn_id: Any = None) -> str | None:
    """The reply with each conduit_show call it wrote out as text shown, and
    the board's line in its place (leaked_calls); None when it wrote none.
    Its review becomes the next round of the workstream's, when the call's
    Markdown names the files of the review the plugin built (work_tool).
    A call that shows nothing leaves its Markdown, or nothing. Each runs as a
    real call, through Hermes' dispatch (tool_dispatch): every plugin's
    pre_tool_call hook may refuse it, this one's rules included (Pulse's, the
    coordinator's policy), and one refused leaves its Markdown too."""
    try:
        leaks = leaked_calls.shows(text)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't read a reply's written-out calls", exc_info=True)
        return None
    # A room's boards go through the room (show_tool's room_board), never a
    # line in the reply.
    if not leaks or _is_child(session_id) or _is_room_turn(session_id):
        return None
    pieces, at = [], 0
    for leak in leaks:
        pieces.append(text[at:leak.start].rstrip() + "\n\n")
        pieces.append(_shown_in_place(leak.args, session_id, text[leak.start:leak.end], turn_id))
        at = leak.end
    pieces.append(text[at:])
    return "".join(pieces).strip()


def _filled_cards(text: str, session_id: str, turn_id: Any = None) -> str | None:
    """The reply with what its cards' Data tags came back with written into
    them (card_data); None when they ask nothing. Each runs as a real call of
    this turn, so a guard or this chat's own rules may refuse it, as above."""
    if "<data" not in text.lower() or forks.inside() or _is_child(session_id) or _is_room_turn(session_id):
        return None
    try:
        from . import card_data, card_markup

        if not PresentStore(get_hermes_home()).has_feature_everywhere(card_data.FEATURE):
            return None
        return card_markup.fill(text, lambda calls: card_data.run(calls, session_id, turn_id))
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't fill a reply's cards", exc_info=True)
        return None


def _shown_in_place(args: dict, session_id: str, written: str, turn_id: Any = None) -> str:
    args = dict(args)
    written_args = args
    # Only Markdown (and a title): a call's screen text, or a review's files.
    if not args.get("cards") and args.get("from_work") is None and set(args) <= {"title", "markdown"}:
        try:
            ref = work_tool.review_naming(session_id, written)
        except Exception:  # noqa: BLE001
            ref = None
        if ref:
            args = {"title": args.get("title") or "", "from_work": ref}
        else:
            # Markdown alone is for a call's screen: in a chat it's the reply.
            return args["markdown"] if isinstance(args.get("markdown"), str) else ""
    try:
        # Kept for the coordinator by _post_tool_call, as a made call is.
        answer = tool_dispatch.run_json(leaked_calls.SHOW, args, session_id=session_id, turn_id=turn_id)
    except Exception:  # noqa: BLE001 — no dispatcher, or it failed: nothing is shown
        logger.debug("conduit_push: couldn't show a written-out call", exc_info=True)
        answer = {}
    shown = _unshown(args, answer)
    # A review that didn't show leaves what the call wrote.
    return shown or (_unshown(written_args) if written_args is not args else "")


def _unshown(args: dict, answer: dict | None = None) -> str:
    """What takes a written-out call's place: the board's line when it was
    shown, else what it would have shown, as the reply's text."""
    answer = answer or {}
    if answer.get("directive"):
        return answer["directive"]
    if answer.get("ok") and answer.get("cards"):
        board = {key: answer[key] for key in ("cards", "layout", "next", "markdown") if key in answer}
        board_id = _keep_line_board(board)
        if board_id:
            return f'::conduit-board{{id="{board_id}"}}'
    # Not shown: what it would have shown, as the reply's text.
    markdown = answer.get("markdown") if isinstance(answer.get("markdown"), str) else ""
    if not markdown and isinstance(args.get("markdown"), str):
        markdown = args["markdown"]
    if not markdown and isinstance(args.get("cards"), list):
        try:
            markdown = show_tool.card_schema.fallback_markdown(show_tool.card_schema.normalize_cards(args["cards"], []))
        except Exception:  # noqa: BLE001
            markdown = ""
    return markdown


def _keep_line_board(board: dict) -> str | None:
    """Keeps a board a reply's line names, for Conduit to draw where the
    reply holds ``::conduit-board{id="cb-…"}`` (room_boards.DesktopBoards)."""
    try:
        from . import room_boards, room_identity
        return room_boards.DesktopBoards(room_identity.root_home(get_hermes_home())).add(board)
    except Exception:  # noqa: BLE001
        room_rules.warn_often("line board", "conduit_push: couldn't keep a written-out card; its Markdown goes in "
                              "the reply")
        return None


def _in_room_with_others(session_id: str, platform: Any = None) -> bool:
    """Whether the session is a turn in a room with other people's agents; a
    room whose roster can't be read counts as one, and so does a turn on
    Hermes' room platform whose session can't be read."""
    if not session_id:
        return False
    try:
        home = get_hermes_home()
    except Exception:  # noqa: BLE001
        home = None
    try:
        turn = room_rules.room_turn(session_id, home)
    except room_rules.SessionStoreError:
        return _room_platform(platform)
    except room_rules.RoomStoreError:
        return True
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't tell whether session %s is a group room's", session_id, exc_info=True)
        return False
    return turn is not None and turn.with_others


def _room_framing(session_id: str, platform: Any = None, prompt: Any = None) -> str | None:
    """Who's asking and what the owner allows, for a turn in a room with
    other people's agents (room_rules.py); None for any other turn. On a
    member's Hermes, the turn's ``prompt`` is checked for lines under its
    owner's name that they didn't post (room_posts.py)."""
    if not session_id:
        return None
    # A turn starts: only what this turn is framed with or given is heard when it replies (room_asks). A delegated
    # child's turn is the room's agent at work, never the room's turn: it neither hears nor is framed with answers.
    # Nor is a fork of the chat (forks), so the turn keeps the answers it was framed with.
    child = _is_child(session_id)
    if not child:
        _quietly(room_asks.begin, lambda: PresentStore(get_hermes_home()), session_id)
        _quietly(_room_work_ended, session_id, None)
    try:
        home = get_hermes_home()
    except Exception:  # noqa: BLE001
        home = None
    try:
        turn = room_rules.room_turn(session_id, home)
    except room_rules.SessionStoreError:
        # Whether it's a room's is unknown: a turn on Hermes' room platform is
        # framed as one with others; any other keeps its usual notes.
        return room_rules.framing(None, room_rules.RoomChoices()) if _room_platform(platform) else None
    except room_rules.RoomStoreError:
        # Unknown who's in it: framed as a room with others, under the defaults.
        return room_rules.framing(None, room_rules.RoomChoices())
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.debug("conduit_push: couldn't tell whether session %s is a group room's", session_id, exc_info=True)
        return None
    if turn is None or not turn.with_others:
        return None
    try:
        choices = room_rules.choices_for(turn, home)
    except Exception:  # noqa: BLE001 — the tools stay blocked; the careful defaults frame the turn
        choices = room_rules.RoomChoices()
    people, posts, unread = None, None, False
    if turn.side == "member" and not turn.room_id:
        # Hermes titles a member's session with its room in a second write: until then who's who can't be read.
        unread = True
        _warn_room_once("title", "conduit_push: room session %s isn't titled with its room yet; its framing says "
                                 "the user's lines may be anyone's", session_id, exc_info=False)
    if turn.room_id and home is not None:
        root = room_identity.root_home(home)
        try:
            people = room_invites.people(root, turn.room_id, strict=True)
        except Exception:  # noqa: BLE001 — framed without owners' names, and told the user's lines may be anyone's
            unread = True
            _warn_room_once("people", "conduit_push: couldn't read who's who in room %s", turn.room_id)
        if turn.side == "member" and people is not None and people.get("you"):
            try:
                posts = {"as": people["you"], "forged": room_posts.forged_for(
                    root, turn.room_id, session_id, str(people["you"]), prompt)}
                if not child and not room_rules.is_room_prompt(prompt):
                    # Its lines under the owner's name can't be checked (a child's prompt is no room prompt).
                    _warn_room_once("prompt", "conduit_push: a turn in room %s isn't Hermes' room prompt",
                                    turn.room_id, exc_info=False)
            except Exception:  # noqa: BLE001 — framed without checking its owner's lines, and told so
                unread = True
                _warn_room_once("posts", "conduit_push: couldn't read the posts of room %s", turn.room_id)
    framing = room_rules.framing(turn, choices, people, posts, unread=unread)
    try:
        # A picture the turn's messages name, which the agent sees only by looking.
        pictures = room_rules.turn_pictures_line(prompt)
    except Exception:  # noqa: BLE001 — the standing pictures line still says how
        pictures = None
    if pictures:
        framing += f"\n- {pictures}"
    if home is not None and turn.room_id and not child:
        try:
            # What the owner answered the agent's asks since (room_asks), once.
            framing += "".join(f"\n- {line}" for line in room_asks.frame(PresentStore(home), turn.room_id,
                                                                            session_id))
        except Exception:  # noqa: BLE001 — the answers wait for the next turn
            _warn_room_once("asks", "conduit_push: couldn't read the answers to session %s's asks", session_id)
        try:
            # What the room's work reported since (Run work), once.
            framing += "".join(f"\n- {line}" for line in work_tool.frame_room(home, turn.room_id, session_id))
        except Exception:  # noqa: BLE001 — the lines wait for the next turn
            _warn_room_once("work", "conduit_push: couldn't read what room %s's work reported", turn.room_id)
    return framing


def _room_work_ended(session_id: str, answered: Any) -> None:
    work_tool.room_turn_ended(get_hermes_home(), session_id, answered)


_room_warned: set[tuple[str, str]] = set()


def _warn_room_once(what: str, message: str, room_id: str, exc_info: bool = True) -> None:
    """Logs what a room's framing couldn't read at warning the first time, then at debug."""
    level = logging.DEBUG if (what, room_id) in _room_warned else logging.WARNING
    _room_warned.add((what, room_id))
    logger.log(level, message, room_id, exc_info=exc_info)


def _room_platform(platform: Any) -> bool:
    """Whether Hermes runs this turn on its group room platform."""
    return str(platform or "").strip().lower() == room_rules.ROOM_SOURCE


def _turn_surface_note(platform: Any, message: Any, session_id: str = "",
                       told: standing_notes.Told = standing_notes.never_told) -> str | None:
    """Which Conduit surface sent this turn's message (turn_surface.py)."""
    transport = reply_sources.current_transport()
    try:
        from_conduit = _turn_source(platform, session_id) == "conduit"
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        from_conduit = False
    line = turn_surface.note(from_conduit, message, transport, session_id=session_id, platform=platform,
                             told=told)
    if line is None:
        return None
    # Sent from the user's computer: the phone shows the turn's card too,
    # started by the relay (hermes-conduit #3605). Only a turn whose card
    # the reporter follows (not Pulse's, a workstream's or a script's).
    if turn_surface.turn_surface(session_id) in turn_surface.COMPUTER_SURFACES:
        _quietly(_start_card_on_phone, session_id)
    # The phone's state goes only with a turn Conduit sent, when the user
    # lets it (issue 888).
    state = phone_tool.turn_note()
    return f"{line}\n{state}" if state else line


def _start_card_on_phone(session_id: str) -> None:
    """Asks the relay to start the phone's Lock Screen card for this turn,
    with the chat's title and the bot's name (sealed when they go)."""
    if not live_activity.reporter.has_running_turn(session_id):
        return
    live_activity.reporter.start_on_phone(session_id, {
        "title": _session_title(session_id),
        "profile": _current_profile(),
        "profile_name": _bot_name(),
    })


def _note_lead_routing(session_id: str, turn_id: Any, user_message: Any) -> None:
    """Notes a turn that is a room lead's routing pick: in a room routed
    through its lead, Hermes first asks the lead who should take a message
    that names nobody, and records the JSON answer as "Ada gave this to
    Linus". It's no reply anyone reads, so it sends no push and no failure
    (a failed pick hands the message to the lead, whose answer pushes)."""
    if not isinstance(turn_id, str) or not turn_id:
        return
    if not any(map(room_rules.is_lead_routing_prompt, _text_parts(user_message))) or not _is_room_turn(session_id):
        return
    with _turn_started_lock:
        _routing_turns.pop(turn_id, None)
        _routing_turns[turn_id] = None
        while len(_routing_turns) > MAX_TURN_STARTS:
            _routing_turns.pop(next(iter(_routing_turns)))


def _waits_only_turn(turn_id: Any, *, end: bool = False) -> bool:
    """Whether this Bot Chat turn answers a work update that only says a
    workstream waits on the user (work_tool.note_wait_wake): the
    workstream's own approval or question push told them, so this answer
    sends none (notifier issue 908)."""
    try:
        return work_tool.waits_only_turn(turn_id, end=end)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        return False


def _peer_turn(turn_id: Any) -> bool:
    """Whether this Bot Chat turn answers a work update that is only another
    bot's (its ask, its note, or work done for its ask): that bot tells the
    user, so this answer sends no push unless it wrote one with
    conduit_notify (notifier issue 1682)."""
    try:
        return work_tool.peer_turn(turn_id)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        return False


def _lead_routing(turn_id: Any, *, end: bool = False) -> bool:
    """Whether this turn is a room lead's routing pick (_note_lead_routing);
    its end forgets it."""
    if not isinstance(turn_id, str) or not turn_id:
        return False
    with _turn_started_lock:
        return (_routing_turns.pop(turn_id, _MISSING) if end else _routing_turns.get(turn_id, _MISSING)) is not _MISSING


def _note_turn_start(turn_id: Any) -> None:
    """When each turn started, for the quick-reply check in post_llm_call. A
    turn that never reaches post_llm_call leaves its entry, so the oldest go
    once there are many."""
    if not isinstance(turn_id, str) or not turn_id:
        return
    with _turn_started_lock:
        # A repeated id moves to the end, so eviction takes the oldest turn.
        _turn_started.pop(turn_id, None)
        _turn_started[turn_id] = time.monotonic()
        while len(_turn_started) > MAX_TURN_STARTS:
            _turn_started.pop(next(iter(_turn_started)))


def _start_parent_turn(session_id: str, turn_id: Any) -> None:
    if not session_id:
        return
    try:
        home = get_hermes_home()
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        home = None
    with _parent_turns_lock:
        _parent_turns.pop(session_id, None)
        _parent_turns[session_id] = (turn_id if isinstance(turn_id, str) else "", time.monotonic())
        while len(_parent_turns) > MAX_TURN_STARTS:
            _parent_turns.pop(next(iter(_parent_turns)))
        if home is not None:
            _session_homes.pop(session_id, None)
            _session_homes[session_id] = home
            while len(_session_homes) > MAX_TURN_STARTS:
                _session_homes.pop(next(iter(_session_homes)))


def _turn_home() -> Any:
    try:
        return get_hermes_home()
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        return None


@contextlib.contextmanager
def _in_session_home(session_id: str) -> Iterator[None]:
    """Runs what a chat sends outside its turn (a background task's finish,
    Hermes' close of the chat on its own thread) in the Hermes home its
    last turn ran in: there the ambient home is the launch profile's, so a
    gateway holding several profiles' loads named that profile and sealed
    the push with its pairing (notifier issue 1088). A Hermes that can't
    set the home, or a chat with no turn seen since this load started,
    keeps the ambient home, as before."""
    with _parent_turns_lock:
        home = _session_homes.get(session_id) if session_id else None
    with _in_home(home):
        yield


@contextlib.contextmanager
def _in_home(home: Any) -> Iterator[None]:
    """Runs in this Hermes home (None: the ambient one, as is)."""
    reset, token = None, None
    if home is not None:
        try:
            from hermes_constants import reset_hermes_home_override, set_hermes_home_override

            token = set_hermes_home_override(home)
            reset = reset_hermes_home_override
        except Exception:  # noqa: BLE001 — an older Hermes: the ambient home, as before
            logger.debug("conduit_push: couldn't run in the chat's home", exc_info=True)
    try:
        yield
    finally:
        if reset is not None:
            reset(token)


def _note_turn_starting(session_id: str) -> None:
    with _parent_turns_lock:
        _ended_turns.pop(session_id, None)


def _note_turn_ended(session_id: str) -> None:
    """This session's turn end is handled. Evicted when there are many,
    which only lets a later close run as a stopped turn, as before."""
    if not session_id:
        return
    with _parent_turns_lock:
        _ended_turns.pop(session_id, None)
        _ended_turns[session_id] = None
        while len(_ended_turns) > MAX_TURN_STARTS:
            _ended_turns.pop(next(iter(_ended_turns)))


def _turn_end_handled(session_id: str) -> bool:
    with _parent_turns_lock:
        return session_id in _ended_turns


def _end_parent_turn(session_id: str) -> None:
    with _parent_turns_lock:
        _parent_turns.pop(session_id, None)


def _turn_running(session_id: str) -> bool:
    """Whether any turn of ``session_id`` runs now."""
    with _parent_turns_lock:
        running = _parent_turns.get(session_id)
    return running is not None and time.monotonic() - running[1] < PARENT_TURN_MAX_S


def _inside_parent_turn(session_id: str, turn_id: Any) -> bool:
    """Whether the turn ``turn_id`` of ``session_id`` runs now. Unnamed on
    either side counts as not (the task notifies); one whose end was never
    reported stops counting after a while."""
    if not isinstance(turn_id, str) or not turn_id:
        return False
    with _parent_turns_lock:
        running = _parent_turns.get(session_id)
        if running is not None and time.monotonic() - running[1] >= PARENT_TURN_MAX_S:
            _parent_turns.pop(session_id, None)
            running = None
    return running is not None and turn_id == running[0]


def _voice_persona_note(history: Any) -> str | None:
    """Keep a voice-live delegation's reply speakable without flattening the persona.

    The TUI gateway prepends Hermes' voice-live note to the model input of a
    turn delegated from a live spoken conversation; the ``user_message`` kwarg
    is the clean text, so the note is read from the turn's own user row in
    ``conversation_history``.
    """
    try:
        if not isinstance(history, list):
            return None
        for message in reversed(history):
            if isinstance(message, dict) and message.get("role") == "user":
                prefix = _voice_note_prefix()
                if any(text.lstrip().startswith(prefix) for text in _text_parts(message.get("content"))):
                    return PERSONA_VOICE_NOTE + ("\n" + SHOW_VOICE_NOTE if show_tool.call_screen() else "")
                return None
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        return None
    return None


# Ids checked against compaction lineage and found not to be a child. A
# session's lineage never changes, so the answer can be kept.
_not_child_lineage: set[str] = set()
_LINEAGE_HOPS = 32


# Hermes' "running inside a delegated child" check (agent.delegation_context,
# Hermes 0.22+), looked up once: False when this Hermes has none.
_delegated_child_check: Any = None
_delegated_check_failed = False


def _inside_delegated_child() -> bool:
    """Whether the code running now is a delegated child's run. Hermes binds
    the flag in the child's own thread, on a copy of the parent's context, so
    the parent never sees it set."""
    global _delegated_child_check, _delegated_check_failed
    if _delegated_child_check is None:
        try:
            from agent.delegation_context import is_delegated_child_context

            _delegated_child_check = is_delegated_child_context
        except ImportError:
            logger.info("conduit_push: this Hermes has no delegation flag; subagents are found by session id")
            _delegated_child_check = False  # an older Hermes: ids and lineage answer
        except Exception:  # noqa: BLE001 — a broken module must not break every hook
            logger.warning("conduit_push: Hermes' delegation context failed to load", exc_info=True)
            _delegated_child_check = False
    if _delegated_child_check is False:
        return False
    try:
        return bool(_delegated_child_check())
    except Exception:  # noqa: BLE001
        if not _delegated_check_failed:
            _delegated_check_failed = True
            logger.warning("conduit_push: Hermes' delegation check failed; using session ids", exc_info=True)
        return False


def _is_child(session_id: Any) -> bool:
    """Whether the session running now is a delegated child: Hermes'
    delegation flag, else :func:`_is_child_session`. A fork of a chat
    (forks) counts as one: it runs under its chat's id, and nothing it does
    is the chat's turn."""
    return forks.inside() or _inside_delegated_child() or _is_child_session(session_id)


def _is_child_session(session_id: Any) -> bool:
    """Whether this id is a delegated child, whichever session is running: an
    id ``subagent_start`` reported, or one that continues it. With
    ``compression.in_place: false`` a compaction gives the agent a new session
    id without firing ``subagent_start`` again; Hermes records the old id as
    the new session's parent and ends the old one with ``compression``, so
    following those links back finds the child it was."""
    value = _text(session_id)
    if not value:
        return False
    with _children_lock:
        if value in _child_sessions or value in _compacted_children:
            return True
        if not _child_sessions or value in _not_child_lineage:
            return False  # no child running: nothing to read the store for
        known = _child_sessions | set(_compacted_children)
    continues = _continues_a_child(value, known)
    if continues:
        with _children_lock:
            root = _compacted_children.get(continues, continues)
            if root in _child_sessions:
                _compacted_children[value] = root
        return True
    if continues is None:
        return False  # unread, so not kept: the next call reads again
    with _children_lock:
        if len(_not_child_lineage) > 4096:
            _not_child_lineage.clear()
        _not_child_lineage.add(value)
    return False


def _continues_a_child(session_id: str, children: set[str]) -> str | bool | None:
    """The child ``session_id`` descends from, through compactions (or
    delegations under it), read from Hermes' session store; False when none,
    None when that can't be settled yet."""
    import sqlite3

    try:
        path = Path(get_hermes_home()) / "state.db"
        if not path.exists():
            return None
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        _lineage_unread("couldn't open the session store to check a subagent's lineage")
        return None
    try:
        current, settled = session_id, True
        for _ in range(_LINEAGE_HOPS):
            row = db.execute("SELECT parent_session_id FROM sessions WHERE id = ?", (current,)).fetchone()
            if row is None and current == session_id:
                return None  # not stored yet, or another profile's store: ask again later
            parent = row[0] if row else None
            if not parent:
                # A root: no child above. Kept only if every link passed was
                # settled; an open one may be a compaction still being written.
                return False if settled else None
            ended = db.execute("SELECT end_reason FROM sessions WHERE id = ?", (parent,)).fetchone()
            reason = ended[0] if ended else None
            if reason == "branched":
                return False  # a branch is a new conversation, not the child going on
            if parent in children:
                return parent  # a child's compaction, or a subagent under it
            settled = settled and bool(reason)
            current = parent
        return None  # longer than we follow: not an answer to keep
    except sqlite3.Error:
        _lineage_unread("couldn't read a subagent's lineage from the session store")
        return None
    finally:
        db.close()


_lineage_unread_count = 0


def _lineage_unread(message: str) -> None:
    """Warn on the first failure and every 100th after: while a child runs
    every hook may ask again, and an operator should see the gate degraded."""
    global _lineage_unread_count
    _lineage_unread_count += 1
    if _lineage_unread_count % 100 == 1:
        logger.warning("conduit_push: %s (%d times so far); a compacted subagent may not be recognised",
                       message, _lineage_unread_count, exc_info=True)
    else:
        logger.debug("conduit_push: %s", message, exc_info=True)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""
