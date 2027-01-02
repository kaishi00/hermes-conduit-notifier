"""Pulse, slice 0: the home chat delivery probe (designs/proactivity.md 6.4-6.4.2, 7.6).

Off unless turned on (``hermes conduit-push pulse on``). When on, the
process that hosts Conduit's chats (the dashboard) sends a short hidden
probe turn into the home chat every few hours (or when ``pulse probe``
asks), and records whether Hermes delivered it. That answers the hard gate:
can the home chat take turns with nobody watching, after a quiet day, a
restart and a reboot.

A Pulse turn is recognised by its tag in ``pre_llm_call``. On such a turn
every tool is blocked in ``pre_tool_call`` (the probe needs none; later
slices allow named reads only), and no push or Live Activity goes out for it.

A few times a day it also sends the report (pulse_report): what Hermes would
bring up since the last one, each item its own card on the Pulse screen. A
model call lists the report's candidates first, on a thread of its own, and
code picks what goes in (pulse_candidates); without model access, or when the
list fails twice, that report is skipped and the next scheduled one makes a
new list (a report is never written without its list). Those
model calls, memory's and follow-ups' too, run on the model the Pulse chat
runs on unless the user gave Hermes's "Pulse memory" slot one of its own
(``lent_route``).

While Pulse is on, every tool call in the profile also gets a row in the
outcome ledger (pulse_ledger), the record later slices check claims against,
and quiet chats are read into memory items (pulse_memory), on a thread of
their own so a slow model call never holds up delivery.

Follow-ups (pulse_followup) run on that thread after memory: each promise
Hermes made is checked on, and news worth telling goes to the home chat as a
follow-up turn, the one Pulse turn whose reply pushes like any reply.

A pick the daily look ahead held for a place (pulse_places) comes up in a
turn of its own as the user gets there or leaves, which pushes too.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import secrets
import socket
import sqlite3
import sys
import threading
import time
import types
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from hermes_constants import get_hermes_home

from . import compaction_skip, stamps
from . import pulse_delivery as delivery
from . import pulse_ahead as ahead
from . import pulse_brief as brief
from . import pulse_calendar as calendar
from . import pulse_candidates as candidates
from . import pulse_claims as claims
from . import pulse_feeds as feeds
from . import pulse_followup as followup
from . import pulse_hermes as hermes
from . import pulse_host as host
from . import pulse_hours as hours
from . import pulse_learning as learning
from . import pulse_ledger as ledger
from . import pulse_memory as memory
from . import pulse_places as places
from . import pulse_prep as prep
from . import pulse_due, pulse_picks
from . import pulse_prefs as prefs
from . import pulse_proposals as proposals
from . import pulse_push as push
from . import pulse_quiet as quiet
from . import pulse_report as report
from . import pulse_spots as spots
from . import pulse_store as store
from . import pulse_tools as tools
from . import pulse_transcript as transcript

logger = logging.getLogger(__name__)

PROBE = "probe"
REPORT = "report"
FOLLOWUP = followup.FOLLOWUP
BRIEF = brief.BRIEF
MOMENT = places.MOMENT
# Settings > Pulse's model for Pulse's turns ({"provider", "model"}); unset,
# they run on the Pulse chat's own model.
MODEL = "turn_model"
CARDS_KEEP = 500
# Held cards a brief never took (no home chat for weeks) go too, past CARDS_KEEP.
HELD_DAYS = 30
# A report that didn't get through is tried again after this, up to
# REPORT_TRIES a day, and only this long after its time (a dashboard down at
# 08:00 still sends it at 11:00, but not at midnight).
REPORT_RETRY_S = 1800.0
REPORT_TRIES = 3
REPORT_WINDOW_S = 8 * 3600.0
# The report's candidate list (pulse_candidates): {"id", "state", "started_at",
# ...}. Its model call runs on a thread of its own ("working"); the tick then
# sends its picks ("ready"); a list that failed ("failed") or was left working
# by a process that stopped skips that report ("skipped").
REPORT_RUN = "report_run"
RUN_WORKING, RUN_READY, RUN_FAILED, RUN_SENT, RUN_DROPPED = "working", "ready", "failed", "sent", "dropped"
RUN_SKIPPED = "skipped"  # the list failed twice (or no model access): no report this time
RUN_STALE_S = 2 * memory.CALL_TIMEOUT_S + 60
# Ratings are read back from the home chat this often, for reports this old.
RATINGS_EVERY_S = 300.0
RATINGS_DAYS = 3
# Quiet chats are looked for this often (or when `pulse memory now` asks).
MEMORY_EVERY_S = 300.0
# Between runs, how often memory looks for a chat with a day or a time said
# in it that went quiet (_dated_early); when it last did, in this process.
DATED_CHECK_S = 60.0
_dated_checked_at = 0.0
TICK_S = 30.0
# `pulse status` calls the loop stopped after this many missed ticks.
STALE_TICK_S = 10 * TICK_S
# One process runs the loop; its lease outlives a few missed ticks.
LEADER_TTL_S = 4 * TICK_S
# Loaded only in the dashboard: how a Hermes before v0.22.0 tells it apart (_hosts_chats).
DASHBOARD_MODULE = "hermes_cli.web_server"
MAX_TURNS = 256
PROBE_TEXT = "Pulse delivery check {tag}. Nothing to do: reply with one short line."
PROBE_NOTE = ("This turn was started by Pulse, the plugin that lets Hermes speak up on its own, to check that "
              "this chat can take turns while nobody is watching. Reply with one short line saying the check "
              "arrived. Don't use any tools.")
BLOCK_MESSAGE = tools.NO_TOOLS
HELD_MESSAGE = ("Tools are off in this chat while a Pulse turn is in progress here: answer without them, or ask "
                "the user to try again in a moment.")

_ctx: Any = None
# Set once pre_llm_call is registered: without it a Pulse turn isn't
# recognized, so it would run with tools and push like the user's own.
turns_marked = False
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_wake = threading.Event()
_started_at = 0.0
# (session id, turn id) -> tag, for the Pulse turns that ran in this process.
_turns: dict[tuple[str, str], str] = {}
_turns_lock = threading.Lock()
# (session id, turn id) -> the look-ups a Pulse turn made (pulse_tools).
_looks: dict[tuple[str, str], int] = {}
_looks_lock = threading.Lock()
# (session id, turn id) -> when the turn started (pre_llm_call): a turn that
# began before Pulse asked anything of its chat is the user's own.
_started: dict[tuple[str, str], float] = {}
MAX_STARTED = 1024
# The home chats' ids (their compression chains) when a Pulse attempt was
# last seen in flight: while Pulse's store or Hermes's state.db can't be
# read, these chats stay held to Pulse's rules (_held_home_turn).
_known_home: set[str] = set()
# Today's look-ups by label (pulse_tools.DAILY), with the UTC day they count.
LOOK_COUNTS = "look_counts"
# How many times a report asks for its candidate list before it skips the round.
REPORT_LIST_TRIES = 2
# The last problem logged, so a missing home chat isn't logged every tick.
_last_problem = ""
_last_ratings = 0.0
_owner = f"{socket.gethostname()}:{os.getpid()}"
# One Pulse loop per process: Hermes loads a plugin copy per profile scope
# into one process (each as its own module), and every copy shares the
# process's lease owner, so each would run the loop and send its own report
# (Eric, 2026-11-08: three copies of every card from one run). The copy that
# ticks holds this process-wide slot; another takes it once the holder stops
# ticking (stopped, or a newer build installed over it).
_SLOT = "_conduit_push_pulse_slot_registry"
# Each loaded copy by its module name (Hermes names each scope's its own,
# "…conduit_push" and "…conduit_push__home_<digest>"): a profile whose plugin
# folder is a link to the main install still loads a copy of its own.
_me = __name__
_memory_thread: Optional[threading.Thread] = None
_report_thread: Optional[threading.Thread] = None
_reminders_thread: Optional[threading.Thread] = None
# When the next reminder with a time of its own is due, if that's before the
# next tick would come: the loop wakes then (_pause).
_next_reminder_at: Optional[float] = None
# Whether Hermes took the plugin's auxiliary task, so memory calls can name it.
_memory_task = False


def build_stamp() -> str:
    """The plugin's code as installed on disk now (stamps.build)."""
    return stamps.build()


_build = build_stamp()
_said_stale = False
# Per profile, when to look again whether this process can't run Pulse: never,
# once said. Each loaded copy of this module says it once (the dashboard's
# routes load their own, which never ticks).
_next_host_check: dict[str, float] = {}
HOST_CHECK_S = 600.0


def _owner_gone(owner: Any) -> bool:
    """Whether the process a lease names has exited: one on this host whose
    pid no longer runs. Unknown (another host, Windows, where signal 0 would
    end the process) counts as still there, as does a pid already reused:
    the status then waits out the lease, as it did before."""
    hostname, _, pid = str(owner).rpartition(":")
    if os.name == "nt" or hostname != socket.gethostname() or not (pid.isascii() and pid.isdigit()):
        return False
    if len(pid) > 10 or not 0 < int(pid) <= 2**31 - 1:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False


def lease_on_older_build(lease: Any) -> bool:
    """Whether the loop's lease is held by a process running an older build
    than the one installed. A process that has exited, as the dashboard a
    plugin update restarted has, holds nothing: the new one takes over at
    its next tick."""
    return (isinstance(lease, dict) and lease.get("build") != build_stamp()
            and not _owner_gone(lease.get("owner")))


def register(ctx: Any) -> None:
    """Starts the Pulse loop for this load. It only acts in a process that
    hosts Conduit's chats, and only while Pulse is on."""
    global _ctx, _thread, _stop, _started_at, _memory_task, _dated_checked_at
    _ctx = ctx
    try:
        ctx.register_auxiliary_task(memory.TASK, display_name=memory.TASK_NAME, description=memory.TASK_DESCRIPTION)
        _memory_task = True
    except Exception:  # noqa: BLE001 — an older Hermes: memory uses the main model
        logger.debug("conduit_push: Pulse: no auxiliary task for memory", exc_info=True)
    if _thread is not None and _thread.is_alive() and not _stop.is_set():
        return  # loaded again without an unload: the running loop serves the new context
    _started_at = time.time()
    _dated_checked_at = 0.0  # a new loop looks for dated chats from its first tick
    # Each loop has its own stop, so one still winding down never resumes.
    _stop = threading.Event()
    _thread = threading.Thread(target=_run, args=(_stop,), name="conduit-pulse", daemon=True)
    _thread.start()


def _process_slot() -> bool:
    """Whether this copy of the plugin runs the loop in this process
    (``_SLOT``): the slot is free, its own, or its holder hasn't ticked for
    LEADER_TTL_S. Taking it marks this copy as ticking now. It's held by
    this copy's loop thread, so a loop started again after an unload waits
    for the old one to finish rather than ticking beside it."""
    slot = sys.modules.setdefault(_SLOT, types.ModuleType(_SLOT))
    lock = slot.__dict__.setdefault("lock", threading.Lock())
    me, now = (_me, threading.get_ident()), time.monotonic()
    with lock:
        holder, at = getattr(slot, "holder", None), getattr(slot, "at", 0.0)
        if holder not in (None, me) and now - at < LEADER_TTL_S:
            return False
        slot.holder, slot.at = me, now
        return True


def _leave_slot() -> None:
    """Lets go of the slot, if this thread of this copy holds it (_run, as
    its loop ends: after its last tick, so none can take it again)."""
    slot = sys.modules.get(_SLOT)
    lock = getattr(slot, "lock", None)
    if slot is None or lock is None:
        return
    with lock:
        if getattr(slot, "holder", None) == (_me, threading.get_ident()):
            slot.holder = None


def stop(timeout: float = 1.0) -> None:
    _stop.set()
    _wake.set()
    thread = _thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)


def wake() -> None:
    """Runs the next tick now instead of after TICK_S (new inbox events)."""
    _wake.set()


def open_store(home: Optional[Path] = None) -> store.PulseStore:
    return store.open_store(home or get_hermes_home())


# Hooks ----------------------------------------------------------------------

def pre_llm_call(session_id: str, turn_id: Any, user_message: Any) -> Optional[str]:
    """The hidden note for a Pulse turn, or None for any other turn. The
    tag must be one this profile's store sent, so a user typing something
    that looks like one gets nothing."""
    _note_started(session_id, turn_id)
    if not isinstance(user_message, str) or "Pulse" not in user_message:
        return None
    home = get_hermes_home()
    if not (Path(home) / store.DB_NAME).exists():
        return None
    pulse_store = open_store(home)
    for row in pulse_store.in_flight():
        # The whole injected text, not just its tag: a user quoting a tag
        # doesn't make their turn Pulse's (that would only take their tools).
        if row["text"] in user_message:
            _mark_turn(session_id, turn_id, row["tag"])
            if row["state"] != store.RUNNING:
                pulse_store.update_attempt(row["attempt_id"], state=store.RUNNING,
                                           turn_id=turn_id if isinstance(turn_id, str) else "")
            return turn_note(pulse_store, row)
    return None


def turn_note(pulse_store: store.PulseStore, row: dict) -> str:
    """The hidden note for a Pulse attempt's turn: with look_first on, a
    report, follow-up, brief or held pick may look things up first
    (pulse_tools)."""
    kind = row["kind"]
    if kind not in (REPORT, FOLLOWUP, BRIEF, MOMENT):
        return PROBE_NOTE
    if not looks_first(pulse_store):
        return {REPORT: report.REPORT_NOTE, FOLLOWUP: followup.NOTE, BRIEF: brief.NOTE, MOMENT: places.PICK_NOTE}[kind]
    note = {REPORT: report.REPORT_LOOK_NOTE, FOLLOWUP: followup.LOOK_NOTE, BRIEF: brief.LOOK_NOTE,
            MOMENT: places.PICK_LOOK_NOTE}[kind]
    return f"{note} {tools.look_note(_tool_turn(pulse_store, row))}"


def looks_first(pulse_store: store.PulseStore) -> bool:
    """Whether Pulse's turns may look things up first (`pulse look on|off`,
    PUT /pulse's "look_first"): on unless set to False."""
    return pulse_store.get(store.LOOK_SETTING) is not False


def _tool_turn(pulse_store: store.PulseStore, row: dict, calls: int = 0,
               today: Optional[dict[str, int]] = None) -> tools.Turn:
    """What pulse_tools needs to know about an attempt's turn: its kind, for
    a follow-up the kind of its item, and whether it may read where the
    user is (pulse_places.reads)."""
    item_kind = ""
    if row["kind"] == FOLLOWUP:
        _, _, number = str(row["item_id"] or "").rpartition("-f")
        item = pulse_store.item(int(number)) if number.isdigit() else None
        item_kind = item["kind"] if item else ""
    return tools.Turn(row["kind"], item_kind, calls, today or {},
                      places.reads(pulse_store, time.time(), get_hermes_home()))


def is_pulse_turn(session_id: str, turn_id: Any) -> bool:
    if not isinstance(turn_id, str) or not turn_id:
        return False
    with _turns_lock:
        return (session_id, turn_id) in _turns


def _turn_attempt(session_id: str, turn_id: Any) -> Optional[dict]:
    """The attempt a Pulse turn is (None when it isn't one, or its store
    can't be read)."""
    if not is_pulse_turn(session_id, turn_id):
        return None
    with _turns_lock:
        tag = _turns.get((session_id, turn_id))
    try:
        return open_store().attempt_by_tag(tag) if tag else None
    except Exception:  # noqa: BLE001 — an unreadable store keeps the turn quiet, never breaks the hook
        logger.debug("conduit_push: Pulse couldn't read the turn's attempt", exc_info=True)
        return None


def _run_picks(pulse_store: store.PulseStore, attempt: dict) -> Optional[list[dict]]:
    """The picks of the candidate list a report attempt says, in order; None
    for a report the turn picked itself (no list behind it)."""
    rows = pulse_store.run_candidates(str(attempt["item_id"])) if attempt["item_id"] else []
    return candidates.picks(rows) if rows else None


def _run_closes(pulse_store: store.PulseStore, attempt: dict, now: float) -> list[int]:
    """The open cards any pick of a report attempt's list closes, whether
    that pick came up or not: decide let a new pick about the same subject
    through on it (pulse_candidates.decide), so the close is applied too."""
    rows = pulse_store.run_candidates(str(attempt["item_id"])) if attempt["item_id"] else []
    return pulse_picks.closed_in(pulse_store, [(pulse_picks.loads(row.get("pick")), str(row.get("subject") or ""))
                                               for row in rows], now)


def _pushed_picks(attempt: dict) -> Optional[list[dict]]:
    """A report turn's picks that came up as a push (pulse_candidates.levels;
    one journaled before levels were counts as one, as every item rode its
    report's push then); None for a report with no candidate list behind
    it. Raises when Pulse's store can't be read."""
    picked = _run_picks(open_store(), attempt)
    if picked is None:
        return None
    return [pick for pick, level in zip(picked, candidates.levels(picked)) if level in ("push", "")]


def _report_lines(picks: Optional[list[dict]]) -> list[tuple[str, str, Optional[int]]]:
    """The pushed picks as lines; none for a report with no candidate list
    behind it (its words aren't read back)."""
    return candidates.lines(picks) if picks else []


def pushes(session_id: str, turn_id: Any, response: Any = None) -> bool:
    """Whether a Pulse turn's reply goes to the phone like any reply: a
    follow-up, the morning brief or a pick held for a place does (it's news
    for the user), and so does a report with something that came up as a
    push (``_pushed_picks``: a report whose picks all came up quieter lands
    as cards only); a probe doesn't."""
    if compaction_skip.notice(response):
        return False  # Hermes' status line: compaction ended the turn before the model ran
    attempt = _turn_attempt(session_id, turn_id)
    kind = attempt["kind"] if attempt else ""
    if kind == REPORT:
        try:
            return bool(_pushed_picks(attempt))
        except Exception:  # noqa: BLE001 — push_copy then says only that Pulse has something
            logger.debug("conduit_push: Pulse couldn't read the report's picks", exc_info=True)
            return True
    return kind in (FOLLOWUP, BRIEF, MOMENT)


# What Conduit titles a Pulse push (its `title_label`), and the English
# `title` an app without that label shows.
PUSH_TITLES = {FOLLOWUP: ("pulse.followup", "Pulse · Follow-up"), BRIEF: ("pulse.brief", "Your morning brief"),
               MOMENT: ("pulse.noticed", "Pulse noticed something")}


def push_copy(session_id: str, turn_id: Any, response: Any) -> dict[str, Any]:
    """What a Pulse turn's push says, as push_event takes it: titled by
    what it is, not by Pulse's hidden chat. A report's body is its items
    that came up as a push (``_pushed_picks``), one after another, without
    the numbers, kinds and remembered-item refs that are for the cards, and
    ``count`` says how many there are (two or more). Then how it goes
    (``_push_how``): its "level", and a private one's "private" and body;
    and how many cards are urgent or due with it (``_push_due``).
    When a Pulse turn's attempt or a report's picks can't be read here
    (``pushes`` read them a moment before), it fails closed as ``_push_how``
    does: it says only that Pulse has something, with no level."""
    attempt = _turn_attempt(session_id, turn_id)
    kind = attempt["kind"] if attempt else ""
    response = response if isinstance(response, str) else ""
    try:
        picks = _pushed_picks(attempt) if kind == REPORT else None
    except Exception:  # noqa: BLE001 — never breaks the hook
        logger.debug("conduit_push: Pulse couldn't read the report's picks", exc_info=True)
        return _unread_copy()  # a pick may be private where the reply's words don't say so
    lines = _report_lines(picks) if kind == REPORT else []
    if lines:
        copy = {"title_label": "pulse.noticed", "title": "Pulse noticed something",
                "body": " · ".join(" ".join(text.split()) for _, text, _ in lines)}
        if len(lines) > 1:  # one thing is "something", with no count
            copy.update(title=f"Pulse noticed {len(lines)} things", count=len(lines))
    else:
        label, title = PUSH_TITLES.get(kind, ("response.ready", "Pulse"))
        copy = {"title_label": label, "title": title,
                "body": brief.summary_line(response, _pushed_brief_items(attempt)) if kind == BRIEF else response}
    if attempt:
        return {**copy, **_push_how(attempt, copy["body"], picks or []), **_push_due(attempt)}
    if is_pulse_turn(session_id, turn_id):  # what it is can't be read, so its words stay home
        return _unread_copy()
    return copy


def _unread_copy() -> dict[str, Any]:
    """A Pulse push whose turn or picks can't be read: only that Pulse has
    something, with no level."""
    return {"title_label": "pulse.noticed", "title": "Pulse noticed something",
            "private": True, "body": push.PRIVATE_BODY}


def _push_how(attempt: dict, body: str, picks: list[dict]) -> dict[str, Any]:
    """How a Pulse turn's push goes (pulse_push): its "level" (a place's
    moment, a follow-up that can't wait, a report's quiet picks, and whether
    the phone says the user is busy), and, with Hide private reminders on,
    for a private one (its words, its item, its picks or its held card),
    "private" and the private body in place of its words. When Pulse's store
    can't be read it fails closed, with no level: a follow-up's or a
    moment's push, or one with a pick on a remembered item or a date, is
    private, as are private words, and Hide private reminders counts as on."""
    try:
        pulse_store = open_store()
        home = Path(get_hermes_home())
        now = time.time()
        timing: dict[str, Any] = {}
        item = card = None
        if attempt["kind"] == FOLLOWUP:
            item, timing = _attempt_followup(pulse_store, attempt)
        elif attempt["kind"] == MOMENT:
            card = places.attempt_card(pulse_store, str(attempt["item_id"] or ""))
        level = push.level(pulse_store, moment=attempt["kind"] == MOMENT or bool(timing.get("moment")),
                           cant_wait=timing.get("urgent") is True or timing.get("cant_wait") is True,
                           quiet=attempt["kind"] == REPORT and push.quiet_picks(picks),
                           busy=hours.busy(home, now), zone=report_zone(pulse_store, home, now), now=now)
        private = (push.private_words(body) or push.private_item(item)
                   or any(push.private_row(pulse_store, pick) for pick in picks)
                   or (card is not None and (places.held(card).get("private") is True
                                             or push.private_words(card["news"]) or push.private_words(card["title"]))))
        hide = push.hides_private(pulse_store)
    except Exception:  # noqa: BLE001 — never breaks the hook: the push goes at the default level
        logger.debug("conduit_push: Pulse couldn't tell how its push goes", exc_info=True)
        # What the push rests on can't be read, so its words stay home.
        level, hide = "", True
        private = (attempt["kind"] in (FOLLOWUP, MOMENT) or push.private_words(body)
                   or any(push.private_row(None, pick) for pick in picks))
    how = {"level": level} if level else {}
    return {**how, "private": True, "body": push.PRIVATE_BODY} if private and hide else how


def _attempt_followup(pulse_store: store.PulseStore, attempt: dict) -> tuple[Optional[dict], dict[str, Any]]:
    """A follow-up attempt's item and its timing as it went out."""
    _, _, number = str(attempt["item_id"] or "").rpartition("-f")
    item = pulse_store.item(int(number)) if number.isdigit() else None
    row = pulse_store.followup(item["id"]) if item else None
    return item, followup.followup_timing(row) if row else {}


def _push_due(attempt: dict) -> dict[str, int]:
    """How many cards are urgent or due once this push has landed
    (pulse_due), its "pulse_due", for the app icon's number while Conduit
    isn't running; nothing when that can't be read, which leaves the number."""
    try:
        pulse_store = open_store()
        now = time.time()
        zone = report_zone(pulse_store, Path(get_hermes_home()), now)
        item, timing = _attempt_followup(pulse_store, attempt) if attempt["kind"] == FOLLOWUP else (None, {})
        picks = (_run_picks(pulse_store, attempt) or []) if attempt["kind"] == REPORT else []
        pending = pulse_store.get(brief.PENDING) if attempt["kind"] == BRIEF else None
        brought = pending.get("ids") or [] if isinstance(pending, dict) \
            and pending.get("item_id") == attempt["item_id"] else []
        closing = _run_closes(pulse_store, attempt, now) if picks else []
        place = places.attempt_card(pulse_store, str(attempt["item_id"] or "")) if attempt["kind"] == MOMENT else None
        return {"pulse_due": pulse_due.count_with(pulse_store, zone, now, item=item, timing=timing, picks=picks,
                                                  closing=closing, place=place, brought=brought)}
    except Exception:  # noqa: BLE001 — never breaks the hook: the push goes without it
        logger.debug("conduit_push: Pulse couldn't count what's due", exc_info=True)
        return {}


def pre_tool_call(session_id: str, turn_id: Any, tool_name: Any = None,
                  args: Any = None) -> Optional[dict[str, str]]:
    """Default deny on Pulse turns (proactivity.md 7.6): a Pulse turn may make
    the look-ups pulse_tools allows, with look_first on, and nothing else. A
    turn in the home chat while a Pulse attempt is in flight there is held to
    Pulse's rules even when it wasn't recognised (the note hook failed, Hermes
    gave no turn id), with no tools at all. Never returns Hermes's "approve",
    so YOLO or an "always" rule can't widen it. Raises when it can't decide
    for a Pulse turn: Hermes then blocks the call."""
    if not is_pulse_turn(session_id, turn_id):
        return {"action": "block", "message": HELD_MESSAGE} if _held_home_turn(session_id, turn_id) else None
    attempt = _turn_attempt(session_id, turn_id)
    if attempt is None:
        return {"action": "block", "message": BLOCK_MESSAGE}
    pulse_store = open_store()
    if not looks_first(pulse_store):
        return {"action": "block", "message": BLOCK_MESSAGE}
    key = (session_id, turn_id)
    with _looks_lock:  # parallel calls in one turn count one at a time
        now = time.time()  # one day for what's read and what's written back
        today = looks_today(pulse_store, now)
        verdict = tools.check(tool_name, args, _tool_turn(pulse_store, attempt, _looks.get(key, 0), today))
        if verdict.allowed and verdict.labels:
            _looks[key] = _looks.get(key, 0) + len(verdict.labels)
            while len(_looks) > MAX_TURNS:
                _looks.pop(next(iter(_looks)))
            for label in verdict.labels:
                today[label] = today.get(label, 0) + 1
            pulse_store.set(LOOK_COUNTS, {"day": _utc_day(now), "counts": today})
            pulse_store.note_looked(attempt["attempt_id"], verdict.labels)
    if verdict.propose:
        # A calendar add never runs: it's kept as a suggestion with an Add
        # button. Not a look-up, so outside the lock: its caps are counted
        # where it's kept.
        return {"action": "block", "message": proposals.propose(
            pulse_store, attempt, args, profile=proposals.profile_name(Path(get_hermes_home())), now=now)}
    if not verdict.allowed:
        return {"action": "block", "message": verdict.message}
    return None


def _utc_day(now: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now))


def looks_today(pulse_store: store.PulseStore, now: Optional[float] = None) -> dict[str, int]:
    """Today's look-ups by label (UTC days), for pulse_tools.DAILY and
    `pulse look`."""
    stored = pulse_store.get(LOOK_COUNTS)
    if not isinstance(stored, dict) or stored.get("day") != _utc_day(now) or not isinstance(stored.get("counts"), dict):
        return {}
    return {label: count for label, count in stored["counts"].items()
            if label in tools.LABELS and isinstance(count, int) and not isinstance(count, bool)}


# Pulse stores whose last read found no attempt in flight, with their stamp
# then (``_in_flight_here``).
_nothing_in_flight: dict[str, tuple] = {}
_nothing_in_flight_lock = threading.Lock()


def _in_flight_here(session_id: str) -> Optional[list[float]]:
    """When each Pulse attempt in flight in this chat (or what compression
    made of it; every chat for an empty ``session_id``) was made: [] for
    none, or no Pulse store; None when Pulse's store or Hermes's state.db
    can't be read. An attempt whose turn Pulse saw end counts as done, and
    so does one older than the loop lets an attempt run (delivery.STUCK_S),
    which it counts failed: no process may be running the loop to say so.
    Read without opening the store for writing, as this runs for every call
    in every chat while Pulse has a store."""
    global _known_home
    home = get_hermes_home()
    path = Path(home) / store.DB_NAME
    if not path.exists():
        return []
    # Nothing in flight when the store was last read, and it hasn't changed
    # since: still nothing (notifier issue 960). Starting an attempt writes it.
    stamp = stamps.sqlite_store(path)
    if stamp is not None and _nothing_in_flight.get(str(path)) == stamp:
        return []
    now = time.time()
    try:
        made: dict[str, float] = {}
        attempts = store.in_flight_attempts(path)
        if not attempts and stamp is not None:
            with _nothing_in_flight_lock:
                _nothing_in_flight[str(path)] = stamp
                while len(_nothing_in_flight) > 64:
                    _nothing_in_flight.pop(next(iter(_nothing_in_flight)))
        for key, created_at, detail in attempts:
            if key and detail != delivery.ENDED and now - created_at < delivery.STUCK_S:
                made[key] = min(created_at, made.get(key, created_at))
        chains = {key: hermes.chain_ids(Path(home), key) for key in made}
    except Exception:  # noqa: BLE001 — unreadable: the callers hold the chats known to be Pulse's
        logger.debug("conduit_push: Pulse couldn't tell whether a turn is in its chat", exc_info=True)
        return None
    if chains:
        _known_home = set().union(*chains.values())
    return [made[key] for key, chain in chains.items() if not session_id or session_id in chain]


def _held_home_turn(session_id: str, turn_id: Any) -> bool:
    """Whether a turn Pulse didn't recognise is held to Pulse's rules (7.6,
    item 1): it's in a chat where a Pulse attempt is in flight
    (``_in_flight_here``), and it didn't start before the attempt was made,
    so it may be Pulse's own (the note hook failed, Hermes gave no turn id,
    or the injected text didn't match). When Pulse's store or Hermes's
    state.db can't be read, the chats last known to be home chats are held,
    and every other chat is left alone."""
    times = _in_flight_here(session_id)
    if times is None:
        return not session_id or session_id in _known_home
    if not times:
        return False
    with _turns_lock:
        started = _started.get((session_id, turn_id)) if isinstance(turn_id, str) else None
    return started is None or started >= min(times)


def home_chat_busy(session_id: str) -> bool:
    """Whether a Pulse attempt is in flight in this chat (``_in_flight_here``):
    the phone tools refuse changes asked for from it then, so nothing Pulse's
    turn calls changes the phone, even past this hook (pulse_proposals). As
    for a held turn, unreadable stores hold the chats known to be Pulse's."""
    times = _in_flight_here(session_id)
    if times is None:
        return not session_id or session_id in _known_home
    return bool(times)


def note_started(session_id: str, turn_id: Any) -> None:
    """When a turn of ``session_id`` started, for one whose note pre_llm_call
    doesn't ask for (a fork of the chat, forks.py)."""
    _note_started(session_id, turn_id)


def _note_started(session_id: str, turn_id: Any) -> None:
    if not isinstance(turn_id, str) or not turn_id:
        return
    with _turns_lock:
        _started.setdefault((session_id, turn_id), time.time())
        while len(_started) > MAX_STARTED:
            _started.pop(next(iter(_started)))


def turn_ended(session_id: str, turn_id: Any) -> None:
    """A turn ended (every turn's end comes here): when it started is
    forgotten, so a turn id Hermes uses again starts afresh. A Pulse turn's
    end is noted on its attempt (a reply row should follow at once), and the
    loop reconciles now instead of at its next tick."""
    if isinstance(turn_id, str):
        with _turns_lock:
            _started.pop((session_id, turn_id), None)
    if not is_pulse_turn(session_id, turn_id):
        return
    with _turns_lock:
        tag = _turns.get((session_id, turn_id))
    pulse_store = open_store() if tag else None
    row = pulse_store.attempt_by_tag(tag) if pulse_store else None
    if row is not None and row["state"] in store.IN_FLIGHT:
        pulse_store.update_attempt(row["attempt_id"], detail=delivery.ENDED)
    _wake.set()


def post_tool_call(**kwargs: Any) -> None:
    """The outcome ledger's row for one tool call, in any session, while
    Pulse is on (pulse_ledger)."""
    ledger.record(get_hermes_home(), **{key: kwargs.get(key) for key in (
        "tool_name", "args", "result", "session_id", "turn_id", "task_id", "tool_call_id", "status",
        "error_type", "error_message")}, duration_ms=kwargs.get("duration_ms") or 0)


def _mark_turn(session_id: str, turn_id: Any, tag: str) -> None:
    if not isinstance(turn_id, str) or not turn_id:
        return
    with _turns_lock:
        _turns.pop((session_id, turn_id), None)
        _turns[(session_id, turn_id)] = tag
        while len(_turns) > MAX_TURNS:
            _turns.pop(next(iter(_turns)))


# The loop -------------------------------------------------------------------

def _run(stopped: threading.Event) -> None:
    while not stopped.is_set():
        # Cleared before the tick, so a turn ending during it wakes the next.
        _wake.clear()
        try:
            tick()
        except Exception:  # noqa: BLE001 — the loop must outlive a bad tick
            logger.warning("conduit_push: Pulse tick failed", exc_info=True)
        _wake.wait(_pause(time.time()))
    _leave_slot()


def _pause(now: float) -> float:
    """How long the loop waits for its next tick: TICK_S, or until a
    reminder due before then."""
    if _next_reminder_at is None:
        return TICK_S
    return min(TICK_S, max(0.1, _next_reminder_at - now))


def _hosts_chats() -> bool:
    """Whether this process hosts Conduit's chats: the dashboard (or `hermes
    serve`) publishes a session host to plugins, and its method table is
    loaded; a gateway serving its own listener (the Webapp) runs them on its
    session authority (hermes-conduit#1618). The messaging gateway alone and
    the CLI have neither. A Hermes from before the plugin manager knew of a
    session host (before v0.22.0, notifier#513) has no such flag: there the
    dashboard is the process with its web server loaded."""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return False  # even an imported method table here is not the parent's
    if host.on_authority():
        return True
    manager = getattr(_ctx, "_manager", None)
    if hasattr(manager, "has_tui_message_injector"):
        return bool(manager.has_tui_message_injector) and host.available()
    return _dashboard_here() and host.available()


def _dashboard_here() -> bool:
    return DASHBOARD_MODULE in sys.modules


def recently_ticked(ticked: Any, now: float) -> bool:
    return isinstance(ticked, (int, float)) and not isinstance(ticked, bool) and now - ticked <= STALE_TICK_S


def isolation_problem() -> str:
    """Read the profile setting, not Hermes's isolation_mode(): a host child
    reports in_process to avoid recursion. The child marker alone also covers
    other profiles' dashboard routes, even without explicit isolation."""
    try:
        from hermes_cli.config import load_config
        plugins = load_config().get("plugins")
    except Exception:  # older Hermes or unreadable config: don't guess
        return ""
    if isinstance(plugins, dict) and str(plugins.get("isolation")).strip().lower() == "host":
        return ("Pulse can't send turns with plugins.isolation: host. It needs plugins.isolation: in_process "
                "and a restart of the gateway or dashboard that hosts your chats. Only switch if you trust "
                "all enabled plugins; this changes isolation for the whole profile.")
    return ""


def host_problem() -> str:
    """Why the dashboard answering a request can't run Pulse: a description
    for an isolated host, the legacy hermes_too_old code, or no known problem.
    A gateway's listener is left out: its chats wait on its session authority.
    From the process alone, never _ctx: the dashboard's routes load their own
    copy of this module (core._plugin_package_module), which never registers."""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return isolation_problem()
    if not _dashboard_here() or host.gateway_runs_here() or host.available():
        return ""
    return "hermes_too_old"


def _say_no_host() -> None:
    """Explain a silent loop once per profile in a dashboard or an isolated
    plugin host. With nothing to say, the store and the config are read again
    every HOST_CHECK_S rather than every tick, so Pulse turned on later or a
    changed isolation still shows (notifier issue 1845)."""
    if not (_dashboard_here() or os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1"):
        return
    try:
        home = get_hermes_home()
        now = time.monotonic()
        if now < _next_host_check.get(str(home), 0.0):
            return
        _next_host_check[str(home)] = now + HOST_CHECK_S
        if not (Path(home) / store.DB_NAME).exists():
            return
        settings = open_store(home)
        if not settings.get("enabled") or recently_ticked(settings.get("last_tick_at"), time.time()):
            return
    except Exception:  # noqa: BLE001 — an unreadable store is no reason to fail every tick
        logger.debug("conduit_push: Pulse couldn't read whether it's on", exc_info=True)
        return
    problem = host_problem()
    if not problem:
        return
    if problem == "hermes_too_old":
        problem = ("Pulse is on, but this Hermes can't run it: its dashboard has no session host "
                   "that takes a turn into a chat (session.resume and prompt.submit). Update Hermes.")
    logger.warning("conduit_push: %s", problem)
    _next_host_check[str(home)] = float("inf")


def tick(now: Optional[float] = None) -> None:
    """One pass: reconcile what's in flight, read report ratings, then send
    a probe or the report if one is due. With Pulse off, a turn it sent
    before is still followed to its end, so the Pulse chat's hold
    (_held_home_turn) ends with it, and nothing else runs."""
    global _next_reminder_at
    _next_reminder_at = None
    if _ctx is None or not turns_marked or not _hosts_chats():
        _say_no_host()
        return
    home = get_hermes_home()
    if not (Path(home) / store.DB_NAME).exists():
        return  # never turned on: leave no file behind
    pulse_store = open_store(home)
    on = bool(pulse_store.get("enabled"))
    if not on and not pulse_store.in_flight():
        return
    now = time.time() if now is None else now
    if build_stamp() != _build:
        # Installed over since this process started: leave the loop to a
        # process running the new code (the lease runs out on its own).
        global _said_stale
        if not _said_stale:
            logger.warning("conduit_push: Pulse: a newer build of the plugin is installed; this process (%s) "
                           "stopped running Pulse until it's restarted", _owner)
            _said_stale = True
        return
    if not _process_slot():
        return  # another copy of the plugin in this process runs the loop
    if not pulse_store.claim_leader(_owner, LEADER_TTL_S, now, build=_build):
        return  # another process on this Hermes home runs the loop
    changed = delivery.reconcile(pulse_store, home, process_started_at=_started_at, now=now)
    # A report's text carries a day of private chat; keep it only while in flight.
    pulse_store.trim_finished(REPORT)
    pulse_store.trim_finished(FOLLOWUP)  # likewise the chat a follow-up quotes
    pulse_store.trim_finished(BRIEF)
    pulse_store.trim_finished(MOMENT)  # and what a held pick rests on
    if not on:
        return
    # The loop's heartbeat: `pulse status` warns when nothing runs the loop.
    pulse_store.set("last_tick_at", now)
    # The ledger records while Pulse is on: Hermes's claims are judged from then.
    claims.start(pulse_store, now)
    _turn_cards(pulse_store, home, changed, now)
    _collect_ratings(pulse_store, home, now)
    # Even with follow-ups turned off: one already sent still lands.
    followup.settle(pulse_store, now, home)
    brief.settle(pulse_store, now)
    # Suggestions whose turn's message is in get their cards, after the turn's own.
    proposals.settle(pulse_store, home, now)
    # And what the user said they'd do by a time, with nothing on the phone
    # for it: the model never suggested those on its own (2026-12-03).
    if looks_first(pulse_store):
        try:
            proposals.from_memory(pulse_store, home, now, report_zone(pulse_store, home, now))
        except Exception:  # noqa: BLE001 — a suggestion is never worth a tick
            logger.exception("Pulse couldn't make suggestions from memory")
    # What a moved or cancelled calendar entry changes: the item said for its
    # old time, and the cards made from that (notifier issue 1334).
    try:
        calendar.reconcile(pulse_store, home, now, report_zone(pulse_store, home, now))
    except Exception:  # noqa: BLE001 — the cards stay as they were until the next pass
        logger.exception("Pulse couldn't follow the phone's calendar")
    # A card about an Inbox feed report goes once the report is read, wherever.
    try:
        feeds.reconcile(pulse_store, home, now)
    except Exception:  # noqa: BLE001 — the cards stay until the next pass
        logger.exception("Pulse couldn't follow the Inbox feeds")
    # A look ahead's card held for a brief that didn't take it that day (it
    # failed, or Pulse went quiet) goes to the screen at midnight, so a later
    # brief doesn't say "tomorrow" about today.
    pulse_store.release_held(ahead.RUN_PREFIX, report.slot_on(now, report_zone(pulse_store, home, now), "00:00", 0))
    # Not now until a time that has come: the card comes back as new (one
    # about something still open after its chat is read, in _memory_run).
    followup.return_rested(pulse_store, now)
    # One open card per remembered thing: items recorded twice are joined
    # and an item's extra cards fold into one (issue 4446).
    try:
        learning.fold_item_cards(pulse_store, now)
    except Exception:  # noqa: BLE001 — the cards stay until the next pass
        logger.exception("Pulse couldn't fold an item's extra cards")
    learning.drop_empty_turns(pulse_store)
    pulse_store.prune_cards(CARDS_KEEP, held_before=now - HELD_DAYS * 86400.0)
    pulse_store.prune_candidates(now - candidates.JOURNAL_DAYS * 86400.0)
    pulse_store.prune_signals(now - prefs.KEEP_S)
    # A push left alone is a false alarm that what Pulse learned weighs.
    pulse_store.note_ignored(now)
    # Claims too, with memory off: they're kept a month at most.
    pulse_store.prune_claims(now - claims.KEEP_S)
    pulse_store.prune_spot_entries(now - spots.KEEP_S)
    # Deadlines from the Shortcuts inbox: a day after they're over, or at
    # once when their event was deleted there.
    memory.forget_inbox(pulse_store, home, now)
    # Arrivals and departures at saved places, before anything else starts:
    # one makes due what waits for it, which memory's run checks first.
    places.take_moments(pulse_store, home, report_zone(pulse_store, home, now), now)
    # A pick the look ahead held for a place: its card on the screen once its
    # turn is in, or back to waiting; one no moment reached in time goes there too.
    places.settle_picks(pulse_store, home, now)
    places.release_picks(pulse_store, now)
    _maybe_reminders(pulse_store, home, now)
    _maybe_memory(pulse_store, home, now)
    # One new turn per tick: a probe first, then a follow-up, a held pick, the brief, then the report.
    if not _maybe_probe(pulse_store, home, now) and not _maybe_followup(pulse_store, home, now) \
            and not _maybe_moment(pulse_store, home, now) and not _maybe_brief(pulse_store, home, now):
        _maybe_report(pulse_store, home, now)


# Why a report or brief card is on the Pulse screen. A report gives none: a
# card's Why? is a reason of its own (its items' cards carry theirs, when a
# candidate list gave them), never a stock line.
TURN_WHY = {
    REPORT: "",
    BRIEF: "Your morning brief: what's still outstanding, and the news you asked Pulse to hold for the morning.",
}


# How long a delivered report or brief whose card didn't land is tried again.
TURN_CARD_RETRY_S = 600
# The attempts whose cards landed, newest last.
TURN_CARDS_DONE = "turn_cards_done"
TURN_CARDS_DONE_KEEP = 50


def _turn_cards(pulse_store: store.PulseStore, home: Path, changed: list[dict], now: float) -> None:
    """A report or brief that reached the Pulse chat goes on the Pulse screen
    too: a report as one card per item, a brief as Hermes wrote it, linked
    to its message in the chat. Those
    delivered in the last few minutes are tried again, so a card a busy
    state.db kept out still lands (a card is never added twice)."""
    rows = {row["attempt_id"]: row for row in changed}
    for kind in TURN_WHY:
        for row in pulse_store.attempts_since(kind, now - TURN_CARD_RETRY_S - 86400):
            if row["updated_at"] >= now - TURN_CARD_RETRY_S:
                rows.setdefault(row["attempt_id"], row)
    # An attempt whose card landed isn't looked up again: a compaction since
    # would give its reply new ids, and a second card.
    done = pulse_store.get(TURN_CARDS_DONE)
    done = [str(attempt) for attempt in done] if isinstance(done, list) else []
    rows = {attempt: row for attempt, row in rows.items() if row["state"] == store.DELIVERED
            and row["kind"] in TURN_WHY and attempt not in done}
    if not rows:
        return
    chat = home_chat(pulse_store, home)[0]
    title = (chat.title if chat else "") or pulse_store.get("home_title") or "Pulse"
    for attempt, row in rows.items():
        # What the turn looked up first, on each of its cards for Why?.
        looked = store.looked_labels(row.get("looked"))
        try:
            turn = hermes.find_turn(home, chat_id=row["session_key"], tag=row["tag"],
                                    since=row["created_at"] - delivery.SINCE_SLACK_S)
            picked = _run_picks(pulse_store, row) if turn is not None and row["kind"] == REPORT else None
            if picked is not None:
                # Made from the candidate list: its picks are its cards, whatever the reply says.
                closing = _run_closes(pulse_store, row, now)
                if picked or closing:
                    learning.add_noticed_cards(
                        pulse_store, turn=turn, lines=candidates.lines(picked), chat_id=row["session_key"],
                        chat_title=title, shown=candidates.shown(picked),
                        kinds=report.KINDS, item_chat_title=lambda item: followup.chat_title(home, item), now=now,
                        attempt=str(attempt), marks=(TURN_CARDS_DONE, store.SPLIT_REPORTS),
                        keep=TURN_CARDS_DONE_KEEP, links=[pick["id"] for pick in picked],
                        found_in=candidates.found_in(picked), whys=candidates.whys(picked),
                        levels=candidates.levels(picked), factors=candidates.factors(picked),
                        attrs=candidates.card_attrs(picked), looked=looked,
                        looks=candidates.looks(picked), subjects=candidates.subjects(picked), closing=closing)
                else:
                    _mark_turn_card(pulse_store, attempt)
                continue
            if row["kind"] == REPORT:
                # A report with no candidate list behind it (one an older
                # build sent): its words aren't read back into cards.
                if turn is not None:
                    _mark_turn_card(pulse_store, attempt)
                continue
            # A brief comes with a push.
            if turn is not None and learning.empty_turn(row["kind"], turn.reply):
                # Nothing brought up: no card, and no looking it up again.
                _mark_turn_card(pulse_store, attempt)
                continue
            items = _brief_items(pulse_store, row) if row["kind"] == BRIEF else []
            card = turn is not None and learning.add_turn_card(
                pulse_store, kind=row["kind"], chat_id=row["session_key"], chat_title=title, turn=turn,
                level_name="push" if row["kind"] == BRIEF else "screen", why=TURN_WHY[row["kind"]], now=now,
                brief=str(row["item_id"] or "") if row["kind"] == BRIEF else "", looked=looked,
                look=_brief_look(pulse_store, row, turn, now, items) if row["kind"] == BRIEF else None,
                text=brief.plain(turn.reply or "", items) if row["kind"] == BRIEF else None)
            if card:
                _mark_turn_card(pulse_store, attempt)
        except (hermes.HermesUnreadable, sqlite3.Error):
            logger.debug("conduit_push: Pulse: no card for %s yet", row["tag"], exc_info=True)


def _brief_items(pulse_store: store.PulseStore, row: dict) -> list[int]:
    """The remembered items this brief's context listed (brief.ITEMS), which
    its lines may name; none for an older brief."""
    listed = pulse_store.get(brief.ITEMS)
    if not isinstance(listed, dict) or listed.get("item_id") != str(row["item_id"] or ""):
        return []
    return [value for value in listed.get("ids") or [] if isinstance(value, int) and not isinstance(value, bool)]


def _pushed_brief_items(attempt: Optional[dict]) -> list[int]:
    """The remembered items a brief being pushed listed, so its summary loses
    a "#12" naming one; none when its store can't be read."""
    if not attempt:
        return []
    try:
        return _brief_items(open_store(), attempt)
    except Exception:  # noqa: BLE001 — never breaks the hook
        logger.debug("conduit_push: Pulse couldn't read the brief's items", exc_info=True)
        return []


def _brief_look(pulse_store: store.PulseStore, row: dict, turn: Any, now: float,
                items: Sequence[int]) -> Optional[dict]:
    """A brief's parts for its card, the held cards it brought counted
    (those still pending when it isn't settled yet)."""
    item_id = str(row["item_id"] or "")
    held = pulse_store.brought_by(item_id) if item_id else 0
    pending = pulse_store.get(brief.PENDING)
    if not held and isinstance(pending, dict) and pending.get("item_id") == item_id:
        held = len(pending.get("ids") or [])
    try:
        look = brief.look(turn.reply or "", held, items)
        pulse_picks.count(pulse_store, now, ["shape:brief"] + (["brief:no_lines"] if not any(
            look["facts"]["counts"][key] for key in ("today", "open")) else []))
        return look
    except Exception:  # noqa: BLE001 — the card goes as Hermes wrote it
        logger.debug("conduit_push: Pulse: brief look failed", exc_info=True)
        return None


def _mark_turn_card(pulse_store: store.PulseStore, attempt: Any) -> None:
    """Notes that ``attempt``'s card is settled, appended in one write so a
    second process's marks are never written over."""
    pulse_store.add_cards([], attempt=str(attempt), marks=(TURN_CARDS_DONE,), keep=TURN_CARDS_DONE_KEEP)


def turn_model(pulse_store: Any) -> Optional[dict[str, str]]:
    """The model Settings > Pulse picked, or None for the chat's own. A stored
    value that isn't one word per field is dropped: it goes into a flag string."""
    model = pulse_store.get(MODEL)
    if not isinstance(model, dict):
        return None
    name, provider = model.get("model"), model.get("provider") or ""
    if not isinstance(name, str) or not isinstance(provider, str) or not host.plain_flag_value(name) \
            or (provider and not host.plain_flag_value(provider)):
        return None
    return {"provider": provider, "model": name}


def chat_route(home: Path, chat_id: str) -> Optional[dict[str, str]]:
    """The model and provider the Pulse chat's turns run on, as Hermes reads
    them back off the chat when it reopens it (a provider no longer set up is
    healed or dropped there, the same here): {"provider", "model"}, with
    "base_url" and "api_mode" when Hermes has them. None when the chat runs on
    Hermes's main model, or outside the process that hosts the chat, which
    can't tell."""
    if not chat_id:
        return None
    # On a gateway's session authority (the Webapp) the chat's pick is in its policy, not its stored row.
    try:
        from . import gateway_chats
        hosted = gateway_chats.chat_model(chat_id)
    except Exception:  # noqa: BLE001 — Pulse's model calls stay on Hermes's main model
        logger.warning("conduit_push: Pulse couldn't read its chat's model from the gateway's session authority; "
                       "its memory, report lists and follow-up checks stay on Hermes's main model", exc_info=True)
        return None
    if hosted is not None:
        if not hosted["own"] or not hosted["provider"]:
            return None
        return {key: hosted[key] for key in ("provider", "model", "base_url", "api_mode") if hosted[key]}
    server = sys.modules.get("tui_gateway.server")
    read_back = getattr(server, "_stored_session_runtime_overrides", None)
    if not callable(read_back):
        return None
    try:
        row = hermes.chat_model_row(home, chat_id)
        with _own_profile_scope():
            overrides = read_back(row) if row else {}
    except Exception:  # noqa: BLE001 — Pulse's model calls stay on Hermes's main model
        logger.warning("conduit_push: Pulse couldn't read its chat's model; its memory, report lists and "
                       "follow-up checks stay on Hermes's main model", exc_info=True)
        return None
    picked = overrides.get("model_override") if isinstance(overrides, dict) else None
    if not isinstance(picked, dict):
        return None
    model, provider = str(picked.get("model") or "").strip(), str(picked.get("provider") or "").strip()
    if not model or not provider:
        return None  # a dropped provider: the chat is on Hermes's main one, as "auto" is
    route = {"provider": provider, "model": model, "base_url": str(picked.get("base_url") or "").strip(),
             "api_mode": str(picked.get("api_mode") or "").strip()}
    return {key: value for key, value in route.items() if value}


def lent_route(home: Path, chat_id: str) -> Optional[dict[str, str]]:
    """The route Pulse's calls outside its chat borrow: the Pulse chat's
    (``chat_route``), unless Hermes's "Pulse memory" slot names a model of its
    own, which then runs them without one."""
    return None if memory_slot() else chat_route(home, chat_id)


def chat_model(home: Path, chat_id: str) -> Optional[dict[str, str]]:
    """The model the Pulse chat is set to, for Settings > Pulse and ``pulse
    status`` to show: {"provider", "model"}. From the gateway's session
    authority where one hosts the chat in this process, as ``chat_route``
    reads it, else as stored. None when it runs on Hermes's main model, or
    neither can say."""
    try:
        from . import gateway_chats
        hosted = gateway_chats.chat_model(chat_id)
    except Exception:  # noqa: BLE001 — shown as stored, below
        logger.warning("conduit_push: Pulse couldn't read its chat's model from the gateway's session authority",
                       exc_info=True)
        hosted = None
    if hosted is not None:
        return {"provider": hosted["provider"], "model": hosted["model"]} if hosted["own"] else None
    try:
        row = hermes.chat_model_row(home, chat_id)
    except hermes.HermesUnreadable:
        return None
    if not row:
        return None
    try:
        config = json.loads(row.get("model_config") or "{}")
    except (TypeError, ValueError):
        config = {}
    config = config if isinstance(config, dict) else {}
    runtime = config.get("gateway_runtime") if isinstance(config.get("gateway_runtime"), dict) else {}
    billed = str(row.get("billing_provider") or "").strip()
    model = str(row.get("model") or config.get("model") or "").strip()
    # Where Hermes reads the provider from, in its order; "auto" and "custom" there name none.
    provider = str(runtime.get("provider") or config.get("provider")
                   or (billed if billed.lower() not in ("auto", "custom") else "")).strip()
    return {"provider": provider, "model": model} if model else None


def memory_slot() -> Optional[dict[str, str]]:
    """The model the user gave Hermes's "Pulse memory" slot: {"provider",
    "model"}. None while it's on "auto", which is the Pulse chat's model, or
    the config can't be read."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except Exception:  # noqa: BLE001 — can't tell: "auto", as it starts out
        return None
    auxiliary = config.get("auxiliary") if isinstance(config, dict) else None
    slot = auxiliary.get(memory.TASK) if isinstance(auxiliary, dict) else None
    if not isinstance(slot, dict):
        return None
    provider, model = slot.get("provider") or "", slot.get("model") or ""
    if not isinstance(provider, str) or not isinstance(model, str):
        return None  # hand-edited into something Hermes can't route either
    provider, model = provider.strip(), model.strip()
    if not provider or provider.lower() == "auto":
        return None
    return {"provider": provider, "model": model}


def _sender(pulse_store: store.PulseStore) -> Callable[[str, str], host.Sent]:
    """Sends a Pulse turn on this profile, on the model Settings > Pulse picked."""
    profile = str(getattr(_ctx, "profile_name", "") or "")
    model = turn_model(pulse_store)

    def send(chat_id: str, body: str) -> host.Sent:
        _set_aside(pulse_store, chat_id)
        return host.send(chat_id, body, profile=profile, model=model)

    return send


def _set_aside(pulse_store: store.PulseStore, chat_id: str) -> None:
    """Archives Pulse's older turns in its chat when they take too much room
    (pulse_transcript), so a turn gets through whether or not Hermes can
    compact the chat. Not while a turn runs there: the next one does it. A
    failure leaves the chat as it is, and the turn goes all the same."""
    home = Path(get_hermes_home())
    try:
        # The attempt about to go is recorded already.
        if len(pulse_store.in_flight()) > 1 or _turn_running(home, chat_id):
            return
        transcript.set_aside(home, chat_id)
    except Exception:  # noqa: BLE001 — Hermes' compaction may still manage
        logger.warning("conduit_push: Pulse couldn't set its older messages aside", exc_info=True)


def _turn_running(home: Path, chat_id: str) -> bool:
    """Whether a turn this process saw start is still running in the chat."""
    since = time.time() - delivery.STUCK_S
    with _turns_lock:
        running = {session for (session, _), started in _started.items() if started >= since}
    return bool(running) and not running.isdisjoint(hermes.chain_ids(home, chat_id))


def _send(pulse_store: store.PulseStore, *, kind: str, chat_id: str, text: Any) -> dict:
    return delivery.submit(pulse_store, _sender(pulse_store), kind=kind,
                           chat_id=chat_id, text=text)


def _quiet(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Whether Pulse keeps to itself now (pulse_quiet): nothing goes on its
    own, only what the user asked for."""
    return bool(quiet.why(pulse_store, report_zone(pulse_store, home, now), now))


def _maybe_probe(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends a probe if one was asked for, or is due and Pulse isn't quiet; True when one went."""
    asked = pulse_store.take_probe_request()
    if not asked and (_quiet(pulse_store, home, now) or not _probe_due(pulse_store, now)):
        return False
    if any(row["kind"] == PROBE for row in pulse_store.in_flight()):
        if asked:
            logger.info("conduit_push: Pulse: a delivery check is already in flight; not sending another")
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        if asked:
            logger.info("conduit_push: Pulse: the requested delivery check wasn't sent; run `pulse probe` again "
                        "once the home chat is there")
        return False
    _send(pulse_store, kind=PROBE, chat_id=chat.chat_id, text=lambda tag: PROBE_TEXT.format(tag=tag))
    return True


def _maybe_report(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the report if asked for or due; True when it went. With model
    access its candidate list comes first, on a thread of its own, and a
    later tick sends what the list picked (``_send_report``)."""
    asked = pulse_store.take_request("report_requested")
    stored = pulse_store.get(REPORT_RUN)
    run = stored if isinstance(stored, dict) and isinstance(stored.get("id"), str) and stored["id"] else {}
    started = run.get("started_at")
    started = float(started) if isinstance(started, (int, float)) and not isinstance(started, bool) else 0.0
    if run.get("state") == RUN_WORKING and now - started < RUN_STALE_S:
        if asked:
            logger.info("conduit_push: Pulse: a report is already on its way; not sending another")
        return False
    pending = run.get("state") in (RUN_WORKING, RUN_READY, RUN_FAILED)
    if pending and now - started > REPORT_WINDOW_S:
        # Too late to send, like a report long past its time.
        dropped = {**run, "state": RUN_DROPPED}
        if pulse_store.swap(REPORT_RUN, stored, dropped):
            stored = dropped  # so a run asked for now starts from it
        pending = False
    if pending and not asked and not run.get("asked") and _quiet(pulse_store, home, now):
        # Pulse went quiet while a scheduled report was on its way: it doesn't
        # go. One asked for by hand still does.
        dropped = {**run, "state": RUN_DROPPED}
        if pulse_store.swap(REPORT_RUN, stored, dropped):
            stored = dropped
        pending = False
    if not pending and not asked and (_quiet(pulse_store, home, now) or not _report_due(pulse_store, home, now)):
        return False  # a quiet day: the next scheduled one covers it
    if any(row["kind"] == REPORT for row in pulse_store.in_flight()):
        if asked:
            logger.info("conduit_push: Pulse: a report is already in flight; not sending another")
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        if asked:
            logger.info("conduit_push: Pulse: the requested report wasn't sent; run `pulse report` again "
                        "once the home chat is there")
        return False
    if pending:
        return _send_report(pulse_store, home, run, chat.chat_id, now)
    if getattr(_ctx, "llm", None) is not None:
        return _start_report_run(pulse_store, home, chat.chat_id, now, stored, asked=asked)
    # A report is made from its candidate list only, which needs model access.
    skipped = {"id": secrets.token_hex(8), "state": RUN_SKIPPED, "started_at": now, "error": "no model access"}
    if pulse_store.swap(REPORT_RUN, stored, skipped):
        pulse_picks.count(pulse_store, now, ["report_skipped:no_model"])
        logger.warning("conduit_push: Pulse: no report this time; this Hermes gives plugins no model access")
    return False


def _start_report_run(pulse_store: store.PulseStore, home: Path, chat_id: str, now: float, stored: Any, *,
                      asked: bool = False) -> bool:
    """Starts the report's candidate list on a thread of its own, so a slow
    model call never holds up the loop; True when it started. A run the user
    asked for says so: it goes even if Pulse goes quiet meanwhile."""
    global _report_thread
    run = {"id": secrets.token_hex(8), "state": RUN_WORKING, "started_at": now, "owner": _owner}
    if asked:
        run["asked"] = True
    if not pulse_store.swap(REPORT_RUN, stored, run):
        return False  # another process started one
    _report_thread = threading.Thread(target=_report_run, args=(home, chat_id, run), name="conduit-pulse-report",
                                      daemon=True)
    _report_thread.start()
    return True


def _report_run(home: Path, chat_id: str, run: dict) -> None:
    """Makes the report's candidate list and journals it (pulse_candidates);
    the tick then sends the report. A list that fails is asked for once
    more; failing again, this report is skipped (``_send_report``)."""
    pulse_store = None
    day = ""
    spent = 0
    over_memory_cap = False
    try:
        pulse_store = open_store(home)
        now = float(run["started_at"])
        zone = report_zone(pulse_store, home, now)
        day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
        mem_used, mem_cap = _spent_today(pulse_store, "memory", day)
        res_used, res_cap = _spent_today(pulse_store, "reserve", day)
        over_memory_cap = mem_used >= mem_cap
        if over_memory_cap and res_used >= res_cap:
            logger.warning("conduit_push: Pulse: skipping report candidate list; daily token and reserve budgets "
                           "are spent (%d/%d memory, %d/%d reserve)", mem_used, mem_cap, res_used, res_cap)
            pulse_store.swap(REPORT_RUN, run, {**run, "state": RUN_FAILED, "error": "daily_budget"})
            return
        # Ratings reach the list through learning (pulse_prefs, in decide), not as text.
        gathered = report.gather(home, pulse_store, home_chat_id=chat_id, now=now, room=candidates.CONTEXT_BUDGET,
                                 extra=candidates.recent_section(pulse_store, zone, now), keyed=True, ratings=False,
                                 next_steps=True, interests=True)
        route = lent_route(home, chat_id)
        lessons = candidates.lessons_block(seen=learning.report_lessons(pulse_store, learning.SEEN),
                                           sooner=learning.report_lessons(pulse_store, learning.SOONER_LESSON))
        drawn = pulse_picks.drawn_types(home)
        room, found = candidates.REPLY_TOKENS, candidates.MAX_FOUND

        def ask_candidates(instructions: str, text: str, schema: Optional[dict] = None) -> tuple[Any, int]:
            nonlocal spent
            try:
                parsed, used_tokens = _memory_llm(instructions, text, purpose="pulse report", max_tokens=room,
                                                  route=route, schema=schema, cut_off=candidates.CutOff)
            except candidates.CutOff as cut:
                spent += int(getattr(cut, "tokens", 0) or 0)
                raise
            spent += int(used_tokens or 0)
            return parsed, used_tokens

        for tries in range(REPORT_LIST_TRIES):
            # The report is made from this list only (no free text to read back):
            # a list that fails is asked for once more.
            try:
                rows, tokens = candidates.ask(
                    ask_candidates,
                    gathered, nudge=learning.nudge(pulse_store), note=report.note(pulse_store), lessons=lessons,
                    drawn=drawn, found=found)
                break
            except Exception as error:  # noqa: BLE001 - the last try's error marks the run failed below
                if tries + 1 == REPORT_LIST_TRIES:
                    raise
                if isinstance(error, candidates.CutOff):
                    # Asked the same, it overruns the same (notifier issue 947): less, with more room.
                    room, found = candidates.RETRY_REPLY_TOKENS, candidates.RETRY_FOUND
                elif not isinstance(error, candidates.BadReply):
                    # The call itself failed (a provider that refused 8,000 took 6,000); a
                    # reply short of its limit keeps its room.
                    room, found = candidates.FALLBACK_REPLY_TOKENS, candidates.RETRY_FOUND
                logger.info("conduit_push: Pulse: the report's candidate list failed; asking once more",
                            exc_info=True)
        candidates.decide(pulse_store, rows, now=now, zone=zone)
        ready = {**run, "state": RUN_READY, "since": gathered.since, "tokens": tokens}
        if not pulse_store.finish_run(REPORT_RUN, run, rows, ready, now=now):
            logger.info("conduit_push: Pulse: the report's candidate list took too long; that report is skipped")
    except BaseException as error:  # noqa: BLE001 — asked once more, then the report is skipped
        logger.warning("conduit_push: Pulse couldn't list the report's candidates; the report is skipped this time",
                       exc_info=True)
        try:
            if pulse_store is not None:
                pulse_store.swap(REPORT_RUN, run, {**run, "state": RUN_FAILED, "error": type(error).__name__})
        except Exception:  # noqa: BLE001 — left working, it is skipped once stale
            logger.debug("conduit_push: Pulse couldn't mark the report's candidate list failed", exc_info=True)
        if not isinstance(error, Exception):
            raise  # an interpreter exit or the like: marked, and on its way
    finally:
        if pulse_store is not None and day and spent > 0:
            try:
                pulse_store.add_daily_tokens("memory_today", day, spent)
                if over_memory_cap:
                    pulse_store.add_daily_tokens("reserve_today", day, spent)
            except Exception:  # noqa: BLE001 — token accounting must not mask run completion
                logger.debug("conduit_push: Pulse couldn't record report candidate tokens", exc_info=True)
        _wake.set()  # the next tick sends it now, not a whole TICK_S later


def _send_report(pulse_store: store.PulseStore, home: Path, run: dict, chat_id: str, now: float) -> bool:
    """Sends the report a candidate list was started for, its picks, once
    the list is ready. A list that failed twice, or that a process that
    stopped left working, skips this report (nothing goes, and the run says
    why, for `pulse candidates`): a report is never written without its
    list. Marked sent first, so it goes once."""
    if run["state"] != RUN_READY:
        skipped = {**run, "state": RUN_SKIPPED, "error": run.get("error") or "left working"}
        if pulse_store.swap(REPORT_RUN, run, skipped):
            pulse_picks.count(pulse_store, now, ["report_skipped"])
            logger.warning("conduit_push: Pulse: no report this time; its candidate list failed (%s)",
                           skipped["error"])
        return False
    sent = {**run, "state": RUN_SENT}
    if not pulse_store.swap(REPORT_RUN, run, sent):
        return False  # another process got to it
    try:
        picked = candidates.picks(pulse_store.run_candidates(run["id"]))
        since = str(run.get("since") or "")
        # The attempt's item id is the run's, so its turn finds its picks (_run_picks).
        attempt = delivery.submit(pulse_store, _sender(pulse_store), kind=REPORT, chat_id=chat_id,
                                  text=lambda tag: candidates.report_text(tag, picked, since),
                                  item_id=run["id"])
    except BaseException:
        # Nothing recorded (the store refused the attempt): back as it was, so
        # a later tick sends it. Should this write fail too, the run stays sent
        # and the next scheduled report makes a new list.
        pulse_store.swap(REPORT_RUN, sent, run)
        raise
    if attempt.get("state") in (store.REFUSED, store.NOT_ADMITTED):
        # Hermes didn't take it: `pulse candidates` says so, and the report is
        # tried again as any report is (_report_due), from a new list.
        pulse_store.swap(REPORT_RUN, sent, {**sent, "refused": attempt.get("detail") or attempt["state"]})
    return True


def _maybe_followup(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the next follow-up whose check said to tell the user; True when
    one went."""
    if not pulse_store.get("followups"):
        return False
    zone = report_zone(pulse_store, home, now)
    picked = followup.next_send(pulse_store, now, home, quiet=_quiet(pulse_store, home, now), zone=zone)
    if picked is None:
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False
    item, row, attempt = picked
    text = followup.text_for(item, row, title=followup.chat_title(home, item), zone=zone)
    delivery.submit(pulse_store, _sender(pulse_store), kind=FOLLOWUP,
                    chat_id=chat.chat_id, text=text, item_id=followup.attempt_item_id(item["id"]), attempt=attempt)
    return True


def _maybe_moment(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Brings up a pick the look ahead held for a place the user just got
    to or left (pulse_places.next_pick), in a turn of its own that may look
    things up; True when one went."""
    card = places.next_pick(pulse_store)
    if card is None:
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False  # it waits for the next time (pulse_places.settle_picks)
    item_id = places.attempt_item_id(card["id"])
    if not places.sending(pulse_store, card, item_id):
        return False
    delivery.submit(pulse_store, _sender(pulse_store), kind=MOMENT, chat_id=chat.chat_id,
                    text=places.pick_text(card, zone=report_zone(pulse_store, home, now)), item_id=item_id)
    return True


def _maybe_brief(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the morning brief when it's time (not on a quiet day: the first
    one after carries what's held), with what's still open and what's held
    for it; True when it went."""
    zone = report_zone(pulse_store, home, now)
    time_value = pulse_store.get("brief_time")
    slot, _ = report.last_slot(now, zone, time_value or brief.DEFAULT_TIME)
    if quiet.why(pulse_store, zone, now) or quiet.why(pulse_store, zone, slot):
        return False  # quiet now, or at its time: not sent late once it isn't (at midnight, say)
    planned = brief.next_attempt(pulse_store, now, zone, time_value)
    if planned is None:
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False
    item_id, attempt = planned
    # Claimed in one write before the slow part: each process hosting a
    # profile can reach the brief's time together, and only one sends it.
    # A claim whose attempt never got recorded (its process died) lapses.
    held = pulse_store.get(brief.CLAIM)
    if (isinstance(held, list) and len(held) == 3 and held[:2] == [slot, attempt]
            and isinstance(held[2], (int, float)) and now - held[2] < brief.CLAIM_S):
        return False
    if not pulse_store.swap(brief.CLAIM, held, [slot, attempt, now]):
        return False
    cards = pulse_store.held_cards(brief.MAX_CARDS)
    listed: list[int] = []
    context = brief.context(home, pulse_store, cards, home_chat_id=chat.chat_id, now=now, zone=zone,
                            listed_out=listed)
    pulse_store.set(brief.PENDING, {"item_id": item_id, "ids": [card["id"] for card in cards]})
    pulse_store.set(brief.ITEMS, {"item_id": item_id, "ids": listed})
    delivery.submit(pulse_store, _sender(pulse_store), kind=BRIEF,
                    chat_id=chat.chat_id, text=brief.text_for(context, report.note(pulse_store)), item_id=item_id,
                    attempt=attempt)
    return True


def _maybe_reminders(pulse_store: store.PulseStore, home: Path, now: float) -> None:
    """Starts the checks of reminders with a time of their own as they come
    due, on a thread of their own: neither MEMORY_EVERY_S nor a memory run
    still reading chats makes "remind me in 2 minutes" late (notifier issue
    2084)."""
    global _reminders_thread, _next_reminder_at
    if not pulse_store.get("memory") or not pulse_store.get("followups"):
        return
    due, _next_reminder_at = followup.reminders_due(pulse_store, now, 2 * TICK_S)  # the tick itself takes a while
    if not due or (_reminders_thread is not None and _reminders_thread.is_alive()):
        return
    day = datetime.fromtimestamp(now, report_zone(pulse_store, home, now)).strftime("%Y-%m-%d")
    used, cap = _spent_today(pulse_store, "followup", day)
    if used >= cap:
        return  # `pulse status` says so
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return
    _reminders_thread = threading.Thread(target=_reminders_run, args=(home, chat.chat_id, now, due, _stop),
                                         name="conduit-pulse-reminders", daemon=True)
    _reminders_thread.start()


def _reminders_run(home: Path, home_chat_id: str, now: float, due: Sequence[int], stopped: threading.Event) -> None:
    """Checks the reminders in ``due`` (_maybe_reminders), on the follow-up budget."""
    try:
        now = max(now, time.time())
        pulse_store = open_store(home)
        zone = report_zone(pulse_store, home)
        day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
        used, cap = _spent_today(pulse_store, "followup", day)
        # After days with Hermes off, one a week late isn't reminded of (_memory_run).
        pulse_store.expire_items(due_before=now - memory.EXPIRE_S, now=now)
        checked: dict[str, int] = {}
        try:
            followup.run(pulse_store, home,
                         functools.partial(_memory_llm, purpose="pulse follow-up", route=lent_route(home, home_chat_id)),
                         zone=zone, now=now,
                         still_leader=lambda: (not stopped.is_set() and _leads(pulse_store)
                                               and bool(pulse_store.get("followups"))),
                         budget=cap - used, done=checked, only=due)
        finally:
            if checked:
                wake()  # what they decided to tell goes now, not at the next tick
            _count_checks(pulse_store, checked)
            if checked.get("tokens"):
                pulse_store.add_daily_tokens("followup_today", day, checked["tokens"])
    except Exception:  # noqa: BLE001 — still due, so the next tick tries again
        logger.warning("conduit_push: Pulse reminder checks failed", exc_info=True)


def _maybe_memory(pulse_store: store.PulseStore, home: Path, now: float) -> None:
    """Starts a memory run on its own thread when one is due and none is
    running. Memory starts from the first time it runs: older chats wait
    for a backfill."""
    global _memory_thread
    if _memory_thread is not None and _memory_thread.is_alive():
        return
    asked = pulse_store.take_request("memory_requested")
    if not pulse_store.get("memory"):
        return  # an ask made while memory was off doesn't fire when it's turned on
    last = pulse_store.get("memory_run_at")
    early = not asked and isinstance(last, (int, float)) and now - last < MEMORY_EVERY_S
    if early and not _dated_early(pulse_store, home, last, now):
        return
    since = pulse_store.get("memory_since")
    if not isinstance(since, (int, float)) or isinstance(since, bool):
        pulse_store.swap("memory_since", since, now)  # unless `pulse memory backfill start` just set it
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        if asked:
            logger.info("conduit_push: Pulse: memory didn't read chats; it needs the home chat first, so its own "
                        "reports aren't read as chats")
        return
    pulse_store.set("memory_run_at", now)
    _memory_thread = threading.Thread(target=_memory_run, args=(home, chat.chat_id, now, _stop), name="conduit-pulse-memory",
                                      daemon=True)
    _memory_thread.start()


def _dated_early(pulse_store: store.PulseStore, home: Path, last: float, now: float) -> bool:
    """Whether memory runs before its MEMORY_EVERY_S: a chat has a line of
    the user's naming a day or a time, unread and quiet for
    memory.DATED_IDLE_S (pulse_memory.dated_due). Asked at most every
    DATED_CHECK_S, and never within DATED_IDLE_S of the last run."""
    global _dated_checked_at
    if now - last < memory.DATED_IDLE_S or now - _dated_checked_at < DATED_CHECK_S:
        return False
    _dated_checked_at = now
    try:
        chat, _ = home_chat(pulse_store, home)
        if chat is None:
            return False
        sources = memory_sources(pulse_store, home, chat.chat_id)
        return memory.dated_due(pulse_store, sources, now=now)
    except Exception:  # noqa: BLE001 — the run comes at its usual time
        logger.debug("conduit_push: Pulse couldn't check chats for dates", exc_info=True)
        return False


def memory_sources(pulse_store: store.PulseStore, home: Path, home_chat_id: str, profiles: Optional[str] = None,
                   left_out: Optional[Sequence[str]] = None) -> list[tuple[str, Path, str]]:
    """What memory reads: (profile, home, home chat to leave out), this
    profile first, then the others the report reads (report.read_homes:
    every profile but the ones left out, or none; ``profiles`` and
    ``left_out`` stand in for the settings)."""
    return [("", Path(home), home_chat_id)] + [(name, path, report.their_home_chat(path)) for name, path
                                               in report.read_homes(pulse_store, home, profiles, left_out)]


def _memory_run(home: Path, home_chat_id: str, now: float, stopped: threading.Event) -> None:
    try:
        now = max(now, time.time())  # the thread may start a little after the tick
        pulse_store = open_store(home)
        zone = report_zone(pulse_store, home)
        day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
        used, cap = _spent_today(pulse_store, "memory", day)
        follow_used, follow_cap = _spent_today(pulse_store, "followup", day)
        reserve_used, reserve_cap = _spent_today(pulse_store, "reserve", day)
        follows = bool(pulse_store.get("followups")) and follow_used < follow_cap
        # Do it is the user's own ask: its chat is read whatever follow-ups'
        # switch or regular budget, bounded by the finite daily reserve cap.
        acts = reserve_used < reserve_cap and bool(pulse_store.due_acts(now))
        # Cards held for the morning brief are read again before it, on the
        # follow-up budget, whatever follow-ups' switch: they hold report
        # cards too, and a stale card shouldn't reach the brief either way.
        holds = follow_used < follow_cap and (bool(pulse_store.held_cards(1))
                                              or bool(followup.waiting_for_moment(pulse_store)))
        # Likewise a card swiped away until now, about something still open
        # or found in a chat, or a whole report's: with the budget spent it comes back unread
        # rather than late.
        rests = any(followup.rest_read(card) for card in pulse_store.rested_cards(now))
        # A report item found in a chat is read again while it's new, last
        # and on what the follow-ups leave, so it never crowds out a reminder.
        founds = follow_used < follow_cap and bool(followup.found_due(pulse_store, now))
        # The look ahead (pulse_ahead): once a day before the morning brief,
        # on the follow-up budget, whatever follow-ups' switch; with the
        # budget spent, the dates due still come up, in code's words.
        looks = ahead.due(pulse_store, zone, now, asked=pulse_store.take_request(ahead.REQUESTED))
        # Getting ready for today's calendar entries (pulse_prep): in the
        # morning after the look ahead, and in the evening for tomorrow's
        # early ones, on what the look ahead leaves of the follow-up budget.
        preps = prep.due(pulse_store, zone, now)
        # What waits for a place the user just got to (pulse_places): first,
        # on the finite daily reserve cap even when regular budgets are spent.
        moments = (followup.moment_due(pulse_store, now)
                   if pulse_store.get("followups") and reserve_used < reserve_cap else [])
        if used >= cap and not follows and not acts and not holds and not rests and not founds and not looks \
                and not moments and not preps:
            return  # `pulse status` says so
        # Read once, with the sources: a backfill this run finishes counts
        # for the profiles the run read, whatever the setting says by then.
        profiles, left_out = pulse_store.get("report_profiles"), pulse_store.excluded_profiles()
        sources = memory_sources(pulse_store, home, home_chat_id, profiles, left_out)
        route = lent_route(home, home_chat_id)

        def ask(instructions: str, text: str, purpose: str = "pulse memory",
                schema: Optional[dict] = None) -> tuple[Any, int]:
            return _memory_llm(instructions, text, purpose=purpose, route=route, schema=schema)

        done: dict[str, int] = {}
        checked: dict[str, int] = {}
        acted: dict[str, int] = {}
        found: dict[str, int] = {}
        looked: dict[str, int] = {}
        prepared: dict[str, int] = {}
        placed: dict[str, int] = {}
        try:
            if moments:
                try:
                    followup.run(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                 now=max(now, time.time()),
                                 still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                 budget=max(0, reserve_cap - reserve_used), done=placed, only=moments)
                except Exception:  # noqa: BLE001 — each waits for the next time the user gets there
                    logger.warning("conduit_push: Pulse checks for a place failed", exc_info=True)
                finally:
                    reserve_used += placed.get("tokens", 0)
                    follow_used += placed.get("tokens", 0)
                    _count_checks(pulse_store, placed)
                wake()  # what they decided to tell goes now, not at the next tick
            try:
                if used < cap:
                    memory.run(pulse_store, sources, ask, zone=zone, now=now,
                               reads="all" if profiles == "all" else "this", left_out=left_out,
                               still_leader=lambda: not stopped.is_set() and _leads(pulse_store), budget=cap - used,
                               done=done)
            except Exception:  # noqa: BLE001 — follow-ups on what memory already has still run
                logger.warning("conduit_push: Pulse memory run failed", exc_info=True)
            if used < cap and memory.inbox_on(pulse_store):
                # The Shortcuts inbox's deadlines, after the chats, on what
                # they leave of memory's budget.
                try:
                    memory.read_inbox(pulse_store, home, ask, zone=zone, now=max(now, time.time()),
                                      still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                      budget=cap - used, done=done)
                except Exception:  # noqa: BLE001 — the chats' items are kept already
                    logger.warning("conduit_push: Pulse memory couldn't read the inbox", exc_info=True)
            if acts and reserve_used < reserve_cap:
                try:
                    followup.check_acts(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                        now=max(now, time.time()),
                                        still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                        budget=max(0, reserve_cap - reserve_used), done=acted)
                finally:
                    reserve_used += acted.get("tokens", 0)
                    _count_checks(pulse_store, acted)  # in the totals, not the follow-up day's budget
            if looks:
                # Before the held checks: its cards count as just read, and
                # the checks after it spend what it leaves of the budget.
                try:
                    ahead.run(pulse_store, home, functools.partial(ask, purpose="pulse look ahead"), zone=zone,
                              now=max(now, time.time()),
                              still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                              budget=follow_cap - follow_used, done=looked)
                except Exception:  # noqa: BLE001 — the brief goes without it
                    logger.warning("conduit_push: Pulse look ahead failed", exc_info=True)
                finally:
                    follow_used += looked.get("tokens", 0)
                    _count_checks(pulse_store, looked)  # in the totals, as the held checks are
            if preps:
                try:
                    prep.run(pulse_store, home, functools.partial(ask, purpose="pulse prep"), zone=zone,
                             now=max(now, time.time()), slot=preps,
                             still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                             budget=follow_cap - follow_used, done=prepared)
                except Exception:  # noqa: BLE001 — the entries' cards stay as they are
                    logger.warning("conduit_push: Pulse prep failed", exc_info=True)
                finally:
                    follow_used += prepared.get("tokens", 0)
                    _count_checks(pulse_store, prepared)
            if holds or rests:
                try:
                    if holds:
                        followup.check_held(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                            now=max(now, time.time()),
                                            still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                            budget=follow_cap - follow_used, done=checked)
                    if rests:
                        followup.check_rested(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                              now=max(now, time.time()),
                                              still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                              budget=follow_cap - follow_used, done=checked)
                except Exception:  # noqa: BLE001 — the brief tells them as they were; a rested card waits
                    logger.warning("conduit_push: Pulse held or rested card checks failed", exc_info=True)
                finally:
                    if not follows:
                        _count_checks(pulse_store, checked)  # else the follow-up run counts them with its own
            if follows:
                # After memory, so a promise it just read is scheduled now.
                now = max(now, time.time())
                # Memory expires week-old items as it reads; on a day it
                # doesn't, they still mustn't be reminded of.
                pulse_store.expire_items(due_before=now - memory.EXPIRE_S, now=now)
                followup.schedule(pulse_store, now, zone)
                followup.check_all_now(pulse_store, now)
                followup.check_watches_now(pulse_store, now)
                wake()  # a reminder just scheduled may be due already (_maybe_reminders)
                try:
                    followup.run(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone, now=now,
                                 still_leader=lambda: (not stopped.is_set() and _leads(pulse_store)
                                                       and bool(pulse_store.get("followups"))),
                                 budget=follow_cap - follow_used, done=checked, skip=followup.has_its_time)
                finally:
                    wake()  # what they decided to tell goes now
                    _count_checks(pulse_store, checked)
            if founds:
                try:
                    followup.check_found(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                         now=max(now, time.time()),
                                         still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                         budget=follow_cap - follow_used - checked.get("tokens", 0), done=found)
                except Exception:  # noqa: BLE001 — they stay on the screen as they are
                    logger.warning("conduit_push: Pulse found card checks failed", exc_info=True)
                finally:
                    _count_checks(pulse_store, found)  # counted apart: MAX_CHECKS is the follow-ups' own
                    checked["tokens"] = checked.get("tokens", 0) + found.get("tokens", 0)
        finally:
            # A run stopped by an unreadable state.db still spent its tokens.
            if done.get("tokens"):
                pulse_store.add_daily_tokens("memory_today", day, done["tokens"])
            followup_delta = (placed.get("tokens", 0) + looked.get("tokens", 0) + prepared.get("tokens", 0)
                              + checked.get("tokens", 0))
            if followup_delta:
                pulse_store.add_daily_tokens("followup_today", day, followup_delta)
            reserve_delta = placed.get("tokens", 0) + acted.get("tokens", 0)
            if reserve_delta:
                pulse_store.add_daily_tokens("reserve_today", day, reserve_delta)
            if done.get("chunks") or done.get("failed") or done.get("tokens"):
                usage = pulse_store.get("memory_usage")
                usage = usage if isinstance(usage, dict) else {}
                pulse_store.set("memory_usage", {key: int(usage.get(key, 0) or 0) + done.get(key, 0)
                                                for key in ("chunks", "tokens", "failed", "skipped")})
    except Exception:  # noqa: BLE001 — the next run tries again
        logger.warning("conduit_push: Pulse memory run failed", exc_info=True)


_usage_lock = threading.Lock()


def _count_checks(pulse_store: store.PulseStore, checked: dict[str, int]) -> None:
    if checked.get("checks") or checked.get("failed"):
        with _usage_lock:  # the memory run and the reminders' run both count here
            usage = pulse_store.get("followup_usage")
            usage = usage if isinstance(usage, dict) else {}
            pulse_store.set("followup_usage", {key: int(usage.get(key, 0) or 0) + checked.get(key, 0)
                                              for key in ("checks", "tokens", "failed")})


def _spent_today(pulse_store: store.PulseStore, name: str, day: str) -> tuple[int, int]:
    """Tokens ``name`` ("memory", "followup", or "reserve") used on ``day``, and its daily cap."""
    today = pulse_store.get(f"{name}_today")
    try:
        used = int(today.get("tokens", 0) or 0) if isinstance(today, dict) and today.get("day") == day else 0
    except (TypeError, ValueError):
        used = 0
    cap = pulse_store.get(f"{name}_daily_tokens")
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap < 1:
        cap = (learning.nudging(pulse_store)["followup_tokens"] if name == "followup"
               else store.DEFAULTS[f"{name}_daily_tokens"])
    return used, int(cap)


def _leads(pulse_store: store.PulseStore) -> bool:
    """Whether this process still runs the loop (a memory run stops when not)."""
    lease = pulse_store.get(store.LEADER)
    return (isinstance(lease, dict) and lease.get("owner") == _owner
            and isinstance(lease.get("until"), (int, float)) and lease["until"] > time.time() and pulse_store.get("enabled")
            and bool(pulse_store.get("memory")))


def tag_reader() -> Optional[Callable[[str, str], tuple[Any, int]]]:
    """Pulse's model for reading what and when out of a message tagged
    "@pulse" (pulse_tag), as a call the reply waits on: short, and on the
    slot's own model. None when this Hermes gives plugins no model access."""
    if getattr(_ctx, "llm", None) is None:
        return None
    from . import pulse_tag

    def ask(instructions: str, text: str) -> tuple[Any, int]:
        return _memory_llm(instructions, text, purpose="pulse tag", max_tokens=pulse_tag.READ_MAX_TOKENS,
                           schema=pulse_tag.READ_SCHEMA, timeout=pulse_tag.READ_TIMEOUT_S)
    return ask


def _memory_llm(instructions: str, text: str, purpose: str = "pulse memory",
                max_tokens: int = memory.MAX_TOKENS, route: Optional[dict[str, str]] = None,
                schema: Optional[dict] = None, cut_off: Optional[type[Exception]] = None,
                timeout: float = memory.CALL_TIMEOUT_S) -> tuple[Any, int]:
    """One Pulse model call, on Hermes's "Pulse memory" slot. ``route`` is
    the Pulse chat's model (``lent_route``), which that slot left on "auto"
    then means, as Settings > Pulse's "Default" (and the model it names) says.
    ``schema``: the reply's JSON schema, sent as its shape (structured_args).
    A reply that isn't JSON is logged with its size (``_log_unread``), and
    ``cut_off``, when given, is raised for one that ran out of room."""
    llm = getattr(_ctx, "llm", None)
    if llm is None:
        raise RuntimeError("this Hermes gives plugins no model access")
    try:
        with _own_profile_scope(), _on_route(route):
            result = llm.complete_structured(
                instructions=instructions, input=[{"type": "text", "text": text}], **structured_args(schema),
                task=memory.TASK if _memory_task else None, purpose=purpose, timeout=timeout,
                max_tokens=max_tokens)
    except Exception as error:
        # Callers record only the class; the provider's own words tell why (issue 1001).
        logger.warning("conduit_push: Pulse: the %s call failed: %s", purpose, error_text(error))
        raise
    usage = getattr(result, "usage", None)
    total_tokens = int(getattr(usage, "total_tokens", 0) or 0)
    parsed = getattr(result, "parsed", None)
    if parsed is None and _log_unread(result, purpose, max_tokens) and cut_off is not None:
        err = cut_off(f"the reply ran out of room ({max_tokens} tokens)")
        err.tokens = total_tokens
        raise err
    return parsed, total_tokens


# A reply this close to its limit ran out of room: providers count to it exactly.
CUT_OFF_SHARE = 0.98


def _log_unread(result: Any, purpose: str, max_tokens: int) -> bool:
    """Logs a Pulse call whose reply wasn't the JSON asked for, with what
    tells why from the log alone: the model, the reply's tokens against its
    limit and its length (Hermes gives plugins no finish reason). True when
    it ran out of room (notifier issue 947)."""
    reported = getattr(getattr(result, "usage", None), "output_tokens", None)
    output = int(reported or 0)
    cut = max_tokens > 0 and output >= max_tokens * CUT_OFF_SHARE
    text = getattr(result, "text", None)
    logger.warning("conduit_push: Pulse: the %s reply wasn't the JSON asked for%s (model %s, %s of %d reply tokens, "
                   "%s characters)", purpose, ", cut off at its limit" if cut else "",
                   getattr(result, "model", None) or "unknown", "unknown" if reported is None else output, max_tokens,
                   len(text) if isinstance(text, str) else "unknown")
    return cut


def structured_args(schema: Optional[dict]) -> dict[str, Any]:
    """``complete_structured``'s reply format: the reply's JSON schema, or a
    bare object when a call names none. Never ``json_mode``: Hermes sends that
    as ``json_object``, which the Claude subscription provider refuses before
    calling Claude (only a schema goes), so every read failed on a Claude route
    (notifier issue 848). Hermes sends a schema with ``strict`` off and checks
    the reply against it; Pulse's and the watch's are loose for that, and
    closed (``closed_schema``) for Claude."""
    return {"json_schema": closed_schema(schema if schema is not None else {"type": "object"})}


def closed_schema(schema: Any) -> Any:
    """``schema`` with ``additionalProperties: false`` on every object that
    names its properties, nested ones too. Claude's structured output refuses
    an object schema without it (output_config.format: "'additionalProperties'
    must be explicitly set to false"), and Hermes passes the schema to Claude
    unchanged, so every Pulse call failed on a Claude route (notifier issue
    1001). A bare ``{"type": "object"}`` stays open, as Claude takes it, and
    an object that already says stays as it says. The reply only needs the
    keys it names: the code reads nothing else."""
    if isinstance(schema, list):
        return [closed_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    properties = schema.get("properties")
    out = {key: closed_schema(value) for key, value in schema.items() if key != "properties"}
    if isinstance(properties, dict):  # a map of names, not a schema: only its values close
        out["properties"] = {name: closed_schema(value) for name, value in properties.items()}
        out.setdefault("additionalProperties", False)
    elif "properties" in schema:
        out["properties"] = properties
    return out


# How much of a failed call's error the log keeps: a provider's 400 names the
# cause in its text, which the exception's class alone doesn't (issue 1001).
ERROR_TEXT_LIMIT = 500


def error_text(error: BaseException) -> str:
    """A failed model call's class and what it said, clipped, for the log."""
    said = " ".join(str(error).split())
    if len(said) > ERROR_TEXT_LIMIT:
        said = said[:ERROR_TEXT_LIMIT - 1] + "…"
    return f"{type(error).__name__}: {said}" if said else type(error).__name__


def _on_route(route: Optional[dict[str, str]]) -> Any:
    """Makes ``route`` the main model for one call, so a slot on "auto"
    resolves to it, the way a chat's own side calls resolve to its model
    (Hermes's llm.oneshot lends a chat's model the same way). No route, or a
    Hermes without the binding, leaves Hermes's main model."""
    if not route:
        return nullcontext()
    try:
        from agent.auxiliary_client import scoped_runtime_main
    except ImportError:
        return nullcontext()
    return scoped_runtime_main(route)


def _own_profile_scope() -> Any:
    """This profile's secret scope for a model call off any request.

    Once the dashboard has served another profile (Conduit's ``?profile=``)
    it hosts several, and a key read with no scope raises
    UnscopedSecretError instead of reading this profile's .env.
    """
    try:
        from hermes_cli.web_server_profiles import _config_profile_scope
    except ImportError as exc:
        # Only a Hermes without profile hosting has nothing to scope.
        if exc.name not in ("hermes_cli", "hermes_cli.web_server_profiles"):
            raise
        return nullcontext()
    return _config_profile_scope(None)


# Keyed by str(home): the dashboard serves several profiles in one process,
# each with its own phone store and time zone.
_zone_cache: dict[str, tuple[float, Any]] = {}
_zone_lock = threading.Lock()
ZONE_TTL_S = 3600.0
_MAX_ZONE_HOMES = 64


def _valid_zone_home(home: Any) -> Optional[Path]:
    """A real Hermes home directory, or None when ``home`` is missing,
    placeholder (``Path('.')``) or not an existing directory."""
    if not home:
        return None
    try:
        path = Path(home)
    except TypeError:
        return None
    if str(path) in ("", "."):
        return None
    try:
        if not path.is_dir():
            return None
    except OSError:
        return None
    return path


def report_zone(pulse_store: store.PulseStore, home: Optional[Path], now: Optional[float] = None) -> Any:
    """The report's time zone: the one set with `pulse report`, else the
    phone's (read at most hourly per home), else the host's."""
    if pulse_store.get("time_zone"):
        return report.zone_for(pulse_store.get("time_zone"))
    valid = _valid_zone_home(home)
    if valid is None:
        return report.zone_for(None)
    key = str(valid)
    now = time.time() if now is None else now
    with _zone_lock:
        cached = _zone_cache.get(key)
        if cached is not None and now - cached[0] < ZONE_TTL_S:
            return cached[1]
    zone = report.zone_for(report.phone_zone(valid))
    with _zone_lock:
        _zone_cache.pop(key, None)
        _zone_cache[key] = (now, zone)
        while len(_zone_cache) > _MAX_ZONE_HOMES:
            _zone_cache.pop(next(iter(_zone_cache)))
    return zone


def _report_due(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    if not pulse_store.get("daily_report"):
        return False
    zone = report_zone(pulse_store, home, now)
    at, previous = report.last_slot(now, zone, pulse_store.get("report_time"))
    if now - at > REPORT_WINDOW_S:
        return False
    if quiet.why(pulse_store, zone, at):
        return False  # its time fell while Pulse was quiet: skipped, not sent late once it isn't
    # Any report delivered or on its way in the second half of the gap before
    # this time, an early `pulse report` too, stands in for the scheduled one.
    if any(row["state"] not in (store.REFUSED, store.NOT_ADMITTED, store.FAILED)
           for row in pulse_store.attempts_since(REPORT, at - (at - previous) / 2)):
        return False
    # A report skipped in that time (its list failed, or no model access)
    # stands in for it too: the next one is the next scheduled one.
    run = pulse_store.get(REPORT_RUN)
    started = run.get("started_at") if isinstance(run, dict) else None
    if (isinstance(run, dict) and run.get("state") == RUN_SKIPPED and isinstance(started, (int, float))
            and not isinstance(started, bool) and started >= at - (at - previous) / 2):
        return False
    tries = pulse_store.attempts_since(REPORT, at)
    return len(tries) < REPORT_TRIES and (not tries or now - tries[-1]["updated_at"] >= REPORT_RETRY_S)


def _collect_ratings(pulse_store: store.PulseStore, home: Path, now: float) -> None:
    """Reads the user's ratings of recent reports back from the home chat."""
    global _last_ratings
    if now - _last_ratings < RATINGS_EVERY_S:
        return
    _last_ratings = now
    # A report split into cards is rated on them, not by typing.
    split = pulse_store.get(store.SPLIT_REPORTS)
    split = {str(attempt) for attempt in split} if isinstance(split, list) else set()
    for row in pulse_store.attempts_since(REPORT, now - RATINGS_DAYS * 86400):
        if row["state"] != store.DELIVERED or str(row["attempt_id"]) in split:
            continue
        picked = _run_picks(pulse_store, row)
        shown = None if picked is None else candidates.shown(picked)
        try:
            items, ratings = report.ratings_after(home, chat_id=row["session_key"], tag=row["tag"],
                                                  since=row["created_at"] - delivery.SINCE_SLACK_S, shown=shown)
        except hermes.HermesUnreadable:
            continue
        if items:
            pulse_store.set_ratings(row["attempt_id"], json.dumps(items), report.ratings_json(ratings))


def rating_counts(pulse_store: store.PulseStore) -> dict[str, tuple[int, int]]:
    """Kind -> (rated useful, rated not), over every rated report."""
    return report.rating_counts(pulse_store)


def _log_problem(problem: str) -> None:
    global _last_problem
    if problem and problem != _last_problem:
        logger.info("conduit_push: Pulse: %s", problem)
    _last_problem = problem


def _probe_due(pulse_store: store.PulseStore, now: float) -> bool:
    """Whether a delivery check is due: one interval after the last check,
    and after the last turn of any kind Hermes delivered, which shows as
    much (on Eric's host four checks a day ran beside four delivered
    reports, 2026-12-03)."""
    last = max((at for at in (pulse_store.last_attempt_at(PROBE), pulse_store.last_delivered_at())
                if at is not None), default=None)
    try:
        interval = float(pulse_store.get("probe_interval_hours")) * 3600.0
    except (TypeError, ValueError):
        interval = store.DEFAULTS["probe_interval_hours"] * 3600.0
    return last is None or now - last >= max(interval, 600.0)


# Turns in a row that failed, were refused or never admitted, with none delivered after, before
# Pulse says it isn't getting through (``turn_trouble``). One report and its two
# retries make three.
TROUBLE_AFTER = 3
# The most counted: past it the line says "100 or more".
TROUBLE_COUNTED = 100


def turn_trouble(pulse_store: store.PulseStore, zone: Any) -> Optional[dict[str, Any]]:
    """When Pulse's turns keep failing: how many in a row since the last one
    Hermes delivered, when the first of them was made, and a line saying so
    for Settings > Pulse, the Pulse screen and `pulse status`; None while
    they get through. On Eric's host every turn failed for three days and
    nothing said so: no reports, no briefs, no warning (2026-12-03)."""
    streak = pulse_store.failing_streak(TROUBLE_COUNTED)
    if len(streak) < TROUBLE_AFTER:
        return None
    since = min(float(row["created_at"]) for row in streak)
    detail = " ".join(str(streak[0].get("detail") or "").split())[:160]
    when = datetime.fromtimestamp(since, zone).strftime("%a %d %b %H:%M")
    count = f"{len(streak)} or more" if len(streak) >= TROUBLE_COUNTED else str(len(streak))
    line = (f"Pulse's last {count} turns didn't get through, since {when}"
            + (f" ({detail.rstrip('.')})" if detail else "")
            + ". Pulse's messages aren't arriving; Hermes' log says why, often its compression or Pulse's model.")
    return {"failed": len(streak), "since": since, "detail": detail, "line": line}


def home_chat(pulse_store: store.PulseStore, home: Path,
              looks_elsewhere: bool = False) -> tuple[Optional[hermes.HomeChat], str]:
    """The chat Pulse speaks in, and what's wrong when there's none.
    ``looks_elsewhere``: where the problem is shown (Settings > Pulse,
    ``pulse status``), a chat with its title in another profile is named;
    the loop's calls skip reading every profile's store."""
    try:
        chat_id = pulse_store.get("home_session_key")
        if chat_id:
            chat = hermes.chat_by_id(home, chat_id)
            return (chat, "") if chat else (None, f"no open chat has the id {chat_id}")
        title = pulse_store.get("home_title") or "Pulse"
        chats = hermes.find_home_chat(home, title)
    except hermes.HermesUnreadable as error:
        return None, f"can't read Hermes's state.db: {error}"
    if not chats:
        return None, _no_home_chat(home, title, looks_elsewhere)
    problem = ""
    if len(chats) > 1:
        problem = f'{len(chats)} chats are titled "{title}"; using the {"pinned" if chats[0].pinned else "latest"} one'
    elif not chats[0].pinned:
        problem = f'Pulse\'s chat "{title}" isn\'t pinned, so Hermes could prune it; pin it from Settings > Pulse'
    return chats[0], problem


def _no_home_chat(home: Path, title: str, looks_elsewhere: bool) -> str:
    """Why Pulse has no chat: none is titled ``title`` in its profile, and
    any other profile's chat with that title, which Pulse never reads, is
    named, so a chat made in the wrong profile is found (issue 1681)."""
    there = []
    for name, path in report.profile_homes(home) if looks_elsewhere else ():
        try:
            if hermes.find_home_chat(path, title):
                there.append(name)
        except hermes.HermesUnreadable as error:
            logger.debug("Pulse: couldn't look for its chat in profile %s: %s", name, error)
    if not there:
        return f'Pulse has no chat titled "{title}" yet; set it up in Settings > Pulse'
    profile = proposals.profile_name(home)
    where = " and ".join(f'"{name}"' for name in there)
    return (f'Pulse runs in profile "{profile}" and has no chat titled "{title}" there '
            f'({"profile" if len(there) == 1 else "profiles"} {where} {"has" if len(there) == 1 else "have"} one, which this Pulse doesn\'t read); '
            f'set it up in Settings > Pulse')

