"""Hermes calls you (#449): turning a watched job's end into a call request.

The turn-end hooks hand every top-level turn end here. A turn of a session
Conduit watches consumes the watch (calls_store) and, within the user's
limits, sends a ``call.requested`` event in place of the push the hook would
have sent. Delivery retries a transport or relay failure with the same event
id, which the relay dedupes; a rejection (an older relay, the relay's daily
ceiling), a relay that took the event but couldn't reach Apple, or a final
failure sends that ordinary push instead, so the user still hears about the
job.

A job that ends while its watch is held (the user's call is still going)
gets its ordinary push; the call waits. A waiter thread calls once the hold
runs out unreleased (the phone went away mid-call), and every turn end
sweeps for such calls too, so a gateway restart doesn't lose one.

Hermes asks for a call itself through the ``conduit_call_user`` tool (a watch
on the asking session, see ``tool_watch``). With alert calls on, an approval
or question left unanswered calls through the same waiter (``alert``), and a
failed turn calls in place of its push (``failed_turn``). An alert from a
turn the user is following on a screen (Hermes Desktop, the dashboard, a
terminal, or its chat open in Conduit) waits longer, and a failed one there
sends its push: they're likely reading it already (notifier #474).

A call the user declined or didn't answer comes back from Conduit (the
dashboard's outcome route), and the next turn of its chat tells Hermes so
(``outcome_note``): nothing rings again.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import os
import socket
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable

from hermes_constants import get_hermes_home

from . import chat_on_screen, client, cron_runs, location_profiles, reply_sources, session_titles, speech_server_config, stamps, turn_surface
# Bound at import, so a test that stands in for client still leaves the exit
# order on the real one.
from .client import run_before_exit_drain, stop_running_before_exit_drain
from .calls_store import ALERT_DELAY_S, FOLLOWED_TTL_S, MAX_HOLD_S, RING_ANSWER_WINDOW_S, CallStore, _settled_signature
from .location_store import LocationStore
from .events import push_event

logger = logging.getLogger("hermes.plugins.conduit_push")


def _build_stamp() -> str:
    """The plugin's code as installed on disk now (stamps.build), as Pulse
    stamps it: after an install, a process started before it runs the old
    calls code until restarted."""
    return stamps.build()


_BUILD = _build_stamp()
_said_stale_build = False


def _say_stale_build() -> None:
    """Once per process copy, when a newer build is installed over this one:
    this copy keeps running the old calls code until the process is restarted
    (a call it delivers rings no computer the way the new build would), as
    Pulse says of itself (pulse.tick). Without this the old copy loses such
    calls silently, in a process nobody restarted for the install."""
    global _said_stale_build
    if _said_stale_build or _build_stamp() == _BUILD:
        return
    _said_stale_build = True
    logger.warning("conduit_push: calls: a newer build of the plugin is installed; this process (%s) "
                   "is running the old calls code until it's restarted",
                   f"{socket.gethostname()}:{os.getpid()}")


# A call's title names the bot that calls, as the ring does (issue 2540):
# "Cortana wants to talk", and "Hermes wants to talk" for a main bot nobody
# named. Conduit writes its own from the push's `profile_name`.
CALL_TITLE = "{name} wants to talk"
# Seconds to wait before each delivery attempt.
DELIVERY_DELAYS_S = (0.0, 2.0, 4.0)
# How long a turn's end waits for its call requests to reach the relay. A cron
# job's worker process exits right after its turn, taking a delivery thread
# with it mid-send (#388); the bound keeps a slow relay from holding the turn.
DELIVERY_WAIT_S = 3.0
# How long the process's exit waits for call requests still on their way
# (their retries, or the usual push they fall back to).
EXIT_WAIT_S = 10.0
# A call starts this profile's speech server warming when one is set: dialing
# its realtime socket wakes a sleeping host and starts its model while the
# call rings, so the live voice opens without a cold start. The dial runs in
# the background and closes as soon as the server answers.
SPEECH_PREWARM_OPEN_TIMEOUT_S = 120.0
SPEECH_PREWARM_FIRST_EVENT_S = 10.0
# The relay's errors for an event it took but Apple didn't (relay/src/server.mjs).
APNS_FAILURES = frozenset({"apns_rejected", "apns_unreachable"})
# Where a turn's message came from (reply_sources.turn_source) when the user
# sent it from a screen they're sitting at.
SCREEN_SOURCES = frozenset({"desktop", "terminal"})
# Hermes' own terminal app, whose turns have no app socket to tell by.
TERMINAL_PLATFORMS = frozenset({"cli", "tui"})
# How long an approval or question at a screen waits before it calls: long
# enough to read and answer there, short enough to reach a user who left.
# (add_alert takes no longer than a hold.)
SCREEN_ALERT_DELAY_S = min(600, MAX_HOLD_S)
# Hermes denies an approval nobody answers after approvals.timeout (300 s
# when it can't be read): an approval's call at a screen rings this long
# before then, so there's time to answer it.
APPROVAL_TIMEOUT_S = 300.0
# The same for a question (clarify) on a Hermes too old to say: its timeout
# (agent.clarify_timeout) was an hour then, and is 90 s from Hermes v0.23.
CLARIFY_TIMEOUT_S = 3600.0
# How long before Hermes gives up the call rings.
ANSWER_MARGIN_S = 90.0
# With ring_near_expiry, how long before then an approval's call rings.
EXPIRY_LEAD_S = 300.0
# And the latest it rings after the approval is raised: a call can't answer one
# older than FOLLOWED_TTL_S.
NEAR_EXPIRY_MAX_S = FOLLOWED_TTL_S - 600.0
# Those alerts not yet due, by (home, session ids). In memory only, as Hermes
# holds the approval: a restart takes both, so nothing rings for a dead one.
_later: dict[tuple[str, tuple[str, ...]], Any] = {}
_later_lock = threading.Lock()
_timer = threading.Timer


def _spawn(work: Callable[[], None]) -> bool:
    """Starts ``work`` on a thread of its own; False when the plugin is unloaded."""
    if _stopped.is_set():
        return False
    # Under the profile that started the work (see client.enqueue).
    threading.Thread(target=contextvars.copy_context().run, args=(work,), name="conduit-call", daemon=True).start()
    return True


# Deliveries still on their way, each with what's set once it ends, for the
# wait at exit.
_in_flight: set[threading.Event] = set()
_in_flight_lock = threading.Lock()


# A computer ringing for a call asks the relay how it settled, every
# FOLLOW_RING_EVERY_S for at most FOLLOW_RING_POLLS polls (45 s).
FOLLOW_RING_EVERY_S = 1.5
FOLLOW_RING_POLLS = 30


def _note_ring(event: dict[str, Any], answer: Any = None) -> None:
    """Keeps the call for Conduit on a computer (GET /calls/rings), which rings
    for it beside the iPhone once the relay says the iPhone rang, so a call the
    relay answered without ringing, or that rang nowhere ("Ring like a phone
    call" off), never rings a computer. With no iPhone paired, or when every
    delivery try to the relay failed, a computer asking for rings rings on its
    own (_ring_computer_only), so the rings feed still carries the call.
    ``answer`` is the relay's 202: its ``ring`` (id and token) is kept apart
    from the ring, for the computer that answers to settle it; never put on
    ``event`` or its ``call``, which go to the relay and the usual push.
    Never stops the call itself."""
    try:
        handle = answer.get("ring") if isinstance(answer, dict) else None
        # The pairing that took the call (it may have moved): the settle goes there.
        relay_url = (client.load_state() or {}).get("relay_url") if handle else None
        store = _store(get_hermes_home())
        store.add_ring(
            event.get("call"), name=event.get("profile_name", ""), title=event.get("title", ""), body=event.get("body", ""),
            handle=handle, relay_url=relay_url)
        if handle and relay_url:
            follow_rings(store)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not keep a call for its computers", exc_info=True)


# The rings being followed, by calls file and call: one follower each. A
# ring whose follower ended (settled, refused or limited by the relay, or out
# of polls) is not followed again while it could still be listed: _rings_followed
# keeps when each ended, for twice the answer window.
_following: set[tuple[str, str]] = set()
_rings_followed: dict[tuple[str, str], float] = {}
_following_lock = threading.Lock()


def follow_rings(store: CallStore) -> None:
    """Follows each call still ringing for a listening computer (_follow_ring),
    one follower a ring. From the delivery, and again from GET /calls/rings:
    a long-lived dashboard picks up a ring whose delivering process ended, or
    one a computer started listening for after it went out."""
    if not store.computer_listens():
        return
    with _following_lock:
        now = time.monotonic()
        for old in [k for k, ended in _rings_followed.items() if now - ended > 2 * RING_ANSWER_WINDOW_S]:
            del _rings_followed[old]
    for call_id in store.followed_rings():
        key = (str(store.path), call_id)
        with _following_lock:
            if key in _following or key in _rings_followed:
                continue
            _following.add(key)

        def work(call_id: str = call_id, key: tuple[str, str] = key) -> None:
            unloaded = False
            try:
                unloaded = _follow_ring(store, call_id) is False
            finally:
                with _following_lock:
                    _following.discard(key)
                    if not unloaded:  # an unload leaves the ring to the next start
                        _rings_followed[key] = time.monotonic()

        try:
            started = _spawn(work)
        except BaseException:
            with _following_lock:
                _following.discard(key)
            raise
        if not started:
            with _following_lock:
                _following.discard(key)


def _follow_ring(store: CallStore, call_id: str) -> bool | None:
    """Asks the relay how a ring this computer is ringing for settled, while it
    rings: a Watch answer can precede voice presence, or never reach it, and a
    stop push can be lost. Settles only that ring, and only once. False when
    the plugin unloaded mid-follow, so the ring may be followed again."""
    try:
        handle = store.pending_ring(call_id)
        if not handle or not handle.get("relay_url"):
            return
        base = handle["relay_url"].rstrip("/")
        url = f"{base}/v1/rings/{handle['id']}/settled"
        for _ in range(FOLLOW_RING_POLLS):
            if _stopped.wait(FOLLOW_RING_EVERY_S):
                return False  # the plugin unloaded: the next start may follow it again
            if store.pending_ring(call_id) != handle:
                return
            if call_id not in store.followed_rings():  # past the answer window
                return
            try:
                if (client.load_state() or {}).get("relay_url", "").rstrip("/") != base:
                    return
                result = client.request_json(url, method="GET", credential=handle["token"], timeout=4)
            except Exception as error:  # noqa: BLE001 - an answer that won't change (an older relay, refused, limited) stops it
                if getattr(error, "status", 0) in (401, 403, 404, 405, 429):
                    return
                continue
            if not isinstance(result, dict):
                continue
            if result.get("id") == handle["id"] and result.get("settled") in ("answered", "declined"):
                store.remote_stop(call_id, handle["id"], result["settled"])
                return
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not follow a ringing call's settlement", exc_info=True)


def _deadline() -> float:
    return time.monotonic() + DELIVERY_WAIT_S


def _deliver_waited(event: dict[str, Any], fallback: dict[str, Any] | None, deadline: float | None = None) -> None:
    """Delivers ``event`` on its own thread, returning once it's done or at
    ``deadline`` (DELIVERY_WAIT_S from now), whichever comes first. Retries go
    on past it, and the process's exit waits for them (_wait_at_exit)."""
    if _stopped.is_set():
        return
    done = threading.Event()

    def work() -> None:
        try:
            deliver(event, fallback)
        finally:
            with _in_flight_lock:
                _in_flight.discard(done)
            done.set()
    with _in_flight_lock:
        _in_flight.add(done)
    try:
        started = _spawn(work)
    except BaseException:
        with _in_flight_lock:
            _in_flight.discard(done)
        raise
    if started is False:  # unloaded meanwhile
        with _in_flight_lock:
            _in_flight.discard(done)
        return
    done.wait(max(0.0, (_deadline() if deadline is None else deadline) - time.monotonic()))


def _wait_at_exit() -> None:
    """At interpreter exit: waits up to EXIT_WAIT_S for deliveries still on
    their way. Daemon threads still run while atexit does. Client's drain runs
    it first (client.run_before_exit_drain), so a fallback it queues still
    goes, whichever module started last (notifier 1272)."""
    if _stopped.is_set():
        return
    deadline = time.monotonic() + EXIT_WAIT_S
    with _in_flight_lock:
        pending = list(_in_flight)
    for done in pending:
        done.wait(max(0.0, deadline - time.monotonic()))
    left = sum(not done.is_set() for done in pending)
    if left:
        logger.info("Conduit left %d call request(s) unsent at exit", left)


run_before_exit_drain(_wait_at_exit)


# Homes with a waiter thread running, so a burst of held turn ends starts one,
# and what wakes each early.
_waiting: set[str] = set()
_wakes: dict[str, threading.Event] = {}
_waiting_lock = threading.Lock()
# Set while the plugin is unloaded (stop()): no call request goes out and the
# waiters end. A waiter from before a stop() ends even if start() ran
# meanwhile: it belongs to an older generation.
_stopped = threading.Event()
_generation = 0


def start() -> None:
    _stopped.clear()
    # Back before client's drain, where stop() took it off.
    run_before_exit_drain(_wait_at_exit)


def stop() -> None:
    """The plugin is being unloaded: held calls stay in the store (the next
    load's resume() waits on them again) but nothing here sends them."""
    global _generation
    # Off client's exit list, so it doesn't hold this load's modules (#1262).
    stop_running_before_exit_drain(_wait_at_exit)
    with _waiting_lock:
        _stopped.set()
        _generation += 1
        wakes = list(_wakes.values())
        _waiting.clear()
        _wakes.clear()
    _drop_later()
    for wake in wakes:
        wake.set()


def _sleep(seconds: float, wake: threading.Event | None = None) -> None:
    """Sleeps ``seconds``, or until ``wake`` is set."""
    if wake is None:
        time.sleep(seconds)
    else:
        wake.wait(seconds)


def _clock() -> float:
    return time.time()


def _store(home: Any) -> CallStore:
    return CallStore(home, clock=lambda: _clock(), place_blocked=lambda settings: _place_blocked(home, settings))


def _place_blocked(home: Any, settings: dict[str, Any]) -> bool:
    """Whether the user is at a saved place they don't want calls at (or
    Conduit can't say where they are and they asked to count that too)."""
    # A profile reading another's shared location is held back by it too.
    store, _ = location_profiles.store_for(home, lambda path: LocationStore(path, clock=lambda: _clock()))
    place = store.latest_place()
    known = place is not None and place["trusted"] and not place["paused"]
    if not known:
        return bool(settings["avoid_unknown_place"])
    return place["place_id"] in settings["avoid_places"]


def turn_ended(session_id: str, outcome: str, *, profile: str, fallback: dict[str, Any] | None) -> bool:
    """A top-level turn of ``session_id`` ended with ``outcome``.

    True when a call request now owns the user's notice: the caller must not
    send ``fallback`` itself (delivery sends it if the call can't go out).
    False when no watch covers the session or the call was held back by the
    user's settings or limits; the caller sends its usual push.
    """
    if not session_id:
        return False
    # A hook must never break the turn: every step below is guarded.
    try:
        home = get_hermes_home()
        _drop_later(session_id, home)
        store = _store(home)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not open call watches for this turn", exc_info=True)
        return False
    # One wait for every call this turn end sends.
    deadline = _deadline()
    try:
        # Watches consumed here are sent even if this turn's own check fails.
        _send_due(store.fire_due(), profile, deadline)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not sweep held calls", exc_info=True)
    try:
        result = store.fire(session_id, outcome)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not check call watches for this turn", exc_info=True)
        return False
    if result is None:
        return False
    if result["status"] == "held":
        # The call waits for the user's call to end; this turn's own push
        # goes out as usual.
        try:
            _wait_for_holds(home, profile)
        except Exception:  # noqa: BLE001 — the next turn end sweeps again
            logger.warning("Conduit could not wait on a held call", exc_info=True)
        return False
    if result["status"] != "call":
        logger.info("Conduit call for a finished job held back: %s", result.get("reason") or result["status"])
        return False
    try:
        event = call_event(result["watch"], outcome, session_id=session_id, profile=profile)
        _deliver_waited(event, fallback, deadline)
    except Exception:  # noqa: BLE001 — the caller sends its usual push
        logger.warning("Conduit could not send a call request", exc_info=True)
        return False
    return True


def _send_due(results: list[dict[str, Any]], profile: str, deadline: float | None = None) -> None:
    """Calls for jobs that ended during a hold that ran out. Their ordinary
    push went out when they ended, so there is nothing to fall back to. All
    of them wait together, until ``deadline`` (DELIVERY_WAIT_S from now)."""
    if deadline is None:
        deadline = _deadline()
    for result in results:
        if result["status"] != "call":
            logger.info("Conduit call for a finished job held back: %s", result.get("reason") or result["status"])
            continue
        # One that can't go out never stops the rest: they're consumed too.
        try:
            event = call_event(result["watch"], result["outcome"], session_id=result["session_id"], profile=profile)
            _deliver_waited(event, None, deadline)
        except Exception:  # noqa: BLE001
            logger.warning("Conduit could not send a held call", exc_info=True)


def resume(profile: str) -> None:
    """At start-up: a hold over an ended job that was waiting when the
    agent stopped gets its waiter back, so it doesn't wait for a turn."""
    try:
        home = get_hermes_home()
        if _store(home).next_due() is not None:
            _wait_for_holds(home, profile)
    except Exception:  # noqa: BLE001 — the next turn end sweeps again
        logger.warning("Conduit could not resume held calls", exc_info=True)


def _wait_for_holds(home: Any, profile: str) -> None:
    """Sleeps until each hold over an ended job runs out, then calls for it
    unless Conduit released or removed the watch meanwhile."""
    key = str(home)
    with _waiting_lock:
        if _stopped.is_set():
            return
        if key in _waiting:
            # It may now be due sooner than the waiter wakes (an alert's
            # minute beside a long hold): the waiter looks again.
            if key in _wakes:
                _wakes[key].set()
            return
        _waiting.add(key)
    try:
        _spawn(_waiter(home, profile, key, _generation))
    except BaseException:
        with _waiting_lock:
            _waiting.discard(key)
        raise


def _waiter(home: Any, profile: str, key: str, generation: int = 0) -> Callable[[], None]:
    def wait() -> None:
        try:
            # Inside the try: a store that can't open must still let go of
            # the key, or no later hold for this home starts a waiter.
            store = _store(home)
            while True:
                # Under the lock: a hold that starts now either shows up here
                # or wakes this waiter, or starts its own.
                with _waiting_lock:
                    if generation != _generation:  # stop() already let go of its key
                        return
                    due_at = store.next_due()
                    if due_at is None:
                        _waiting.discard(key)
                        _wakes.pop(key, None)
                        return
                    wake = _wakes.setdefault(key, threading.Event())
                    wake.clear()
                _sleep(max(0.0, due_at - store.clock()) + 1.0, wake)
                if generation != _generation:
                    return
                _send_due(store.fire_due(), profile)
        except Exception:  # noqa: BLE001 — the next turn end sweeps again
            logger.warning("Conduit stopped waiting on a held call", exc_info=True)
            with _waiting_lock:
                if generation == _generation:
                    _waiting.discard(key)
                    _wakes.pop(key, None)

    return wait


def settings() -> dict[str, Any]:
    return _store(get_hermes_home()).settings()


def tool_watch(session_id: str, reason: str, *, asked: bool, scheduled: bool = False) -> dict[str, Any]:
    """The conduit_call_user tool: call when this turn of ``session_id``
    ends. ``scheduled``: the turn is a scheduled job's run (a call watch's
    included), whose chat takes no messages. The store's answer; raises
    ValueError like ``add_tool_watch``."""
    return _store(get_hermes_home()).add_tool_watch(session_id, reason, asked, scheduled=scheduled)


def in_call() -> bool:
    """Whether the user is in a voice call with Hermes right now, so nothing
    rings. Never raises: an unreadable store reads as not in a call."""
    try:
        return _store(get_hermes_home()).in_call()
    except Exception:  # noqa: BLE001 — the call's own decision checks again
        return False


def _ring_later(home: Any, ids: list[str], reason: str, seconds: float, profile: str,
                still_asked: Callable[[], bool] | None = None) -> bool:
    """Raises the approval's alert, due at once, after ``seconds``, unless
    ``still_asked`` says by then that the chat waits on none. The one
    already waiting for these ids stays, as ``add_alert`` keeps it. False when
    no timer could start."""
    key = (str(home), tuple(ids))

    def over() -> bool:
        # An approval that was interrupted may never report an answer.
        return _stopped.is_set() or (still_asked is not None and not still_asked())

    def ring() -> None:
        with _later_lock:
            if _later.get(key) is not timer:
                return
            del _later[key]
        try:
            if over():
                return
            store = _store(home)
            if store.add_alert(ids, "approval", reason, delay_s=0) is None:
                return
            if over():  # while it was written: kept, it would ring now or at the next start
                store.cancel_alerts(ids[0], "approval")
                return
            _wait_for_holds(home, profile)
        except Exception:  # noqa: BLE001
            logger.warning("Conduit could not set up an alert call", exc_info=True)

    # Under the profile that raised it (see _spawn).
    context = contextvars.copy_context()
    timer = _timer(seconds, lambda: context.run(ring))
    timer.daemon = True
    with _later_lock:
        if _stopped.is_set() or any(held[0] == key[0] and set(held[1]) & set(ids) for held in _later):
            return True
        _later[key] = timer
    try:
        timer.start()
    except RuntimeError:  # no thread to be had: the entry would hold back the chat's next alerts
        with _later_lock:
            if _later.get(key) is timer:
                del _later[key]
        return False
    return True


def _drop_later(session_id: str | None = None, home: Any = None) -> None:
    """Forgets the alerts held for ``session_id`` under ``home``; all of them without."""
    with _later_lock:
        for key in [k for k in _later if session_id is None or (k[0] == str(home) and session_id in k[1])]:
            _later.pop(key).cancel()


def alert(session_id: str, kind: str, reason: str, *, profile: str, turn_session_id: str = "",
          opens: str = "", age_s: float = 0.0, still_asked: Callable[[], bool] | None = None) -> None:
    """Hermes waits on the user's approval or answer: call if it stays
    unanswered (alert calls on). ``turn_session_id``: the id the turn hooks
    know the session by when ``session_id`` is the gateway's key, so the
    turn's end drops the alert and its outcome reaches the next turn.
    ``opens``: the chat the call opens, when that key is none (issue 2076).
    ``age_s``: how long ago Hermes raised it, for one listed again.
    ``still_asked``: whether the chat still waits on an approval, asked when a call held
    until shortly before it expires comes due. Never
    raises: a hook calls this."""
    ids = list(dict.fromkeys(value for value in (opens, session_id, turn_session_id) if value))
    if not ids:
        return
    try:
        home = get_hermes_home()
        store = _store(home)
        delay = _screen_delay(kind) if _quiet_at_screen(store, home, ids) else ALERT_DELAY_S
        settings = store.settings()
        if kind == "approval" and settings["ring_near_expiry"] and settings["enabled"] and settings["alerts"]:
            # Never sooner than without the setting; a timeout too short to wait for leaves that.
            later = min(approval_timeout() - EXPIRY_LEAD_S, NEAR_EXPIRY_MAX_S) - age_s
            if later > delay and _ring_later(home, ids, reason, later, profile, still_asked):
                return
        if store.add_alert(ids, kind, reason, delay_s=delay) is not None:
            _wait_for_holds(home, profile)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not set up an alert call", exc_info=True)


def cancel_alerts(session_id: str, kind: str | None = None) -> None:
    """The user answered: no call for it, and nothing left for a call to
    answer. Never raises."""
    if not session_id:
        return
    try:
        home = get_hermes_home()
        if kind in (None, "approval"):
            _drop_later(session_id, home)
        store = _store(home)
        store.cancel_alerts(session_id, kind)
        store.forget_waiting(session_id, kind)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not cancel an alert call", exc_info=True)


def keep_waiting_card(request_id: str, decision: Any) -> bool:
    """The relay holds a question and takes answers for it
    (``CallStore.keep_waiting_card``): the Needs you list hands Conduit its
    card from now on. Never raises: False when the store couldn't be
    written, so the caller tries again."""
    try:
        _store(get_hermes_home()).keep_waiting_card(request_id, decision)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not keep a question's card on the waiting list", exc_info=True)
        return False


def forget_waiting_card(request_id: str) -> None:
    """A question's card can no longer be answered (``CallStore.forget_waiting_card``):
    the Needs you list stops handing it to Conduit. Never raises."""
    try:
        _store(get_hermes_home()).forget_waiting_card(request_id)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not take a question's card off the waiting list", exc_info=True)


def note_waiting(session_id: str, kind: str, *, turn_session_id: str = "", opens: str = "", **detail: Any) -> bool:
    """Keeps what Hermes waits on (``CallStore.note_waiting``) for Conduit's
    "Needs you" list, and for a call to read and answer: True when a call
    may (alert calls on), or an approval's notification may (``pushed``,
    hermes-conduit issue 3548). ``opens``: the chat its row opens, as for
    ``alert``. Never raises: a hook calls this."""
    ids = list(dict.fromkeys(value for value in (opens, session_id, turn_session_id) if value))
    if not ids:
        return False
    try:
        return _store(get_hermes_home()).note_waiting(ids, kind, **detail)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not keep what Hermes waits on for a call", exc_info=True)
        return False


def taken_answers(request_id: str) -> dict[str, str] | None:
    """A question batch answered in full from a call, taken. Never raises."""
    try:
        return _store(get_hermes_home()).take_answers(request_id)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not read a call's answers", exc_info=True)
        return None


def answer_in_writing(home: Any, session_id: str, words: str, asked_before: float | None = None) -> bool:
    """The user's written answer, passed on from outside the chat, to the
    question Hermes waits on in ``session_id`` (``CallStore.answer_in_writing``):
    True when it answered one. Never raises."""
    try:
        return _store(home).answer_in_writing(session_id, words, asked_before=asked_before)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not pass on an answer to a question", exc_info=True)
        return False


def has_call_answers(request_id: str) -> bool:
    """Whether a call has answered every question of ``request_id``,
    without taking them. Never raises."""
    try:
        return _store(get_hermes_home()).answers_ready(request_id)
    except Exception:  # noqa: BLE001
        return False


# How often an approval waiting on the user looks for an answer from a call,
# and for how long at most (Hermes' own approval timeout ends it sooner).
APPROVAL_ANSWER_POLL_S = 1.0
APPROVAL_ANSWER_MAX_S = 2 * 3600.0
# Polls a call's answer may find no matching pending approval before it's dropped.
APPROVAL_MATCH_TRIES = 5
# A poll that found nothing is trusted while the calls file is unchanged
# (notifier #962), but read again at least this often: a wait ages out with
# no write.
APPROVAL_QUIET_RECHECK_S = 60.0


# The chats whose approval a follower watches for a call's answer.
_followed: set[tuple[Any, str]] = set()
_followed_lock = threading.Lock()


def follow_approval(session_key: str, command: str) -> None:
    """An approval waits on the user in ``session_key`` and a call may
    answer it (``note_waiting`` kept it): until it's answered or gone,
    passes a call's answer to Hermes as its own /approve or /deny would.
    Only the request the call read out: the one whose command it is."""
    if not session_key:
        return
    try:
        home = get_hermes_home()
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not follow an approval for a call", exc_info=True)
        return

    if _stopped.is_set():
        return
    with _followed_lock:
        # A replayed hook finds its follower running: one per chat; it reads
        # the newest wait's command from the store.
        if (home, session_key) in _followed:
            return
        _followed.add((home, session_key))

    def follow() -> None:
        try:
            while True:
                follow_answer()
                with _followed_lock:
                    # A new approval in the chat while this one was answered:
                    # its hook found this follower running, so keep watching.
                    try:
                        again = not _stopped.is_set() and _store(home).has_waiting(session_key, "approval")
                    except Exception:  # noqa: BLE001
                        again = False
                    if not again:
                        _followed.discard((home, session_key))
                        return
        except BaseException:
            with _followed_lock:
                _followed.discard((home, session_key))
            raise

    def follow_answer() -> None:
        store = _store(home)
        deadline = time.monotonic() + APPROVAL_ANSWER_MAX_S
        # Its own wait, not _sleep: the plugin's unload ends it at once.
        misses = 0
        claimed = ""
        # The file as it was when a poll last found the approval waiting and
        # unanswered, and when that read is due again regardless. An answer, a
        # withdrawal or a settlement is a write, which changes the file, so
        # until it changes neither read can say anything new (as answers_ready
        # does for parked questions, #563).
        quiet: tuple[Any, float] | None = None
        while time.monotonic() < deadline and not _stopped.wait(APPROVAL_ANSWER_POLL_S):
            signature = _settled_signature(store.path)
            if quiet is not None and signature is not None and quiet[0] == signature and time.monotonic() < quiet[1]:
                continue
            quiet = None
            try:
                if not store.has_waiting(session_key, "approval"):
                    if claimed:
                        # Answered on its card meanwhile: the call says the
                        # user's answer didn't go.
                        store.settle_approval(claimed, False)
                    return
                # Read and claimed, not taken: it stays until a pending
                # request takes it.
                answer = store.take_approval(session_key, keep=True)
            except Exception:  # noqa: BLE001
                logger.warning("Conduit could not read a call's approval answer", exc_info=True)
                return
            if answer is None:
                if signature is not None:
                    quiet = (signature, time.monotonic() + APPROVAL_QUIET_RECHECK_S)
                continue
            claimed = answer["answer_id"]
            try:
                resolved = _resolve_approval(session_key, command, answer)
            except Exception:  # noqa: BLE001
                logger.warning("Conduit could not pass a call's approval answer to Hermes", exc_info=True)
                resolved = 0
            if not resolved:
                misses += 1
                if misses < APPROVAL_MATCH_TRIES:
                    # Hermes may list the request a moment late: try again.
                    continue
                # Answered on its card meanwhile, or not the request the call
                # read out: the call says it didn't go, and the user answers
                # it there.
                logger.warning("Conduit found no pending approval for a call's answer (%s)", answer["choice"])
            else:
                logger.info("Conduit passed a call's approval answer (%s): %s resolved", answer["choice"], resolved)
            try:
                # The call hears which: it says it went only when it did.
                store.settle_approval(answer["answer_id"], bool(resolved))
            except Exception:  # noqa: BLE001
                logger.warning("Conduit could not settle a call's approval answer", exc_info=True)
            return
        if claimed:
            # Unloaded (or out of time) mid-answer: the call hears it didn't
            # go, rather than waiting on an answer nothing will settle.
            try:
                store.settle_approval(claimed, False)
            except Exception:  # noqa: BLE001
                logger.warning("Conduit could not settle a call's approval answer", exc_info=True)

    # A thread of its own, not _spawn: it waits as long as the approval does.
    try:
        threading.Thread(target=contextvars.copy_context().run, args=(follow,), name="conduit-call-approval",
                         daemon=True).start()
    except RuntimeError:
        # A hook never raises: the user answers on the card instead.
        logger.warning("Conduit could not follow an approval for a call", exc_info=True)
        with _followed_lock:
            _followed.discard((home, session_key))


def _resolve_approval(session_key: str, command: str, answer: dict[str, Any]) -> int:
    """Answers the pending approval whose command is ``command``, by its
    request id: never another one queued in the same session."""
    import hashlib

    from tools.approval import list_gateway_approvals, resolve_gateway_approval

    wanted = answer.get("command_sha") or hashlib.sha256(command.encode("utf-8")).hexdigest()
    pending = list_gateway_approvals(session_key)
    matches = [entry for entry in pending
               if hashlib.sha256(str(entry.get("command") or "").encode("utf-8")).hexdigest() == wanted]
    if len(matches) != 1:
        # None, or two the same: which one the user heard can't be told.
        return 0
    request_id = str(matches[0].get("request_id") or "")
    if not request_id and len(pending) != 1:
        # A Hermes without request ids answers its oldest: only safe alone.
        return 0
    kwargs: dict[str, Any] = {"request_id": request_id} if request_id else {}
    reason = answer.get("reason") or None
    if not _takes_reason(resolve_gateway_approval):
        # A Hermes before /deny reasons.
        return resolve_gateway_approval(session_key, answer["choice"], **kwargs)
    return resolve_gateway_approval(session_key, answer["choice"], reason=reason, **kwargs)


def _takes_reason(function: Any) -> bool:
    import inspect

    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(parameter.name == "reason" or parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters)


def failed_turn(session_id: str, *, profile: str, fallback: dict[str, Any] | None, turn_id: Any = None,
                task_id: Any = None) -> bool:
    """A turn no watch covers failed: with alert calls on, the call takes the
    place of ``fallback`` (True, like ``turn_ended``). ``turn_id`` keeps a
    replayed hook to the same call; ``task_id`` tells a gateway-owned cron
    run (a ``local-…`` session) for the call's ``scheduled`` mark."""
    if not session_id:
        return False
    try:
        home = get_hermes_home()
        store = _store(home)
        seed = "" if turn_id is None else str(turn_id)
        # Seeded like a call, so a replay that can't tell where the turn came
        # from doesn't ring beside the push this one sends.
        result = store.alert_now(session_id, "failed", "", seed=seed,
                                 at_screen=_quiet_at_screen(store, home, [session_id]))
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not check alert calls for a failed turn", exc_info=True)
        return False
    if result is None:
        return False
    if result["status"] != "call":
        logger.info("Conduit call for a failed turn held back: %s", result.get("reason") or result["status"])
        return False
    try:
        watch = result["watch"]
        # A scheduled run's chat takes no messages: the call says it came from
        # one, so its requests run in a new chat (hermes-conduit issue 4376).
        if cron_runs.job_id(session_id, task_id) is not None:
            watch = {**watch, "scheduled": True}
        event = call_event(watch, "failed", session_id=session_id, profile=profile)
        _deliver_waited(event, fallback)
    except Exception:  # noqa: BLE001 — the caller sends its usual push
        logger.warning("Conduit could not send a call request", exc_info=True)
        return False
    return True


def _screen_delay(kind: str) -> int:
    """How long an alert at a screen waits: SCREEN_ALERT_DELAY_S, but rung
    while Hermes still waits for the answer. Never less than an alert
    anywhere else waits."""
    timeout = approval_timeout() if kind == "approval" else _clarify_timeout()
    if timeout <= 0 and kind != "approval":  # a question that never times out
        return SCREEN_ALERT_DELAY_S
    return int(max(ALERT_DELAY_S, min(SCREEN_ALERT_DELAY_S, timeout - ANSWER_MARGIN_S)))


def approval_timeout() -> float:
    """Hermes' own approval timeout (approvals.timeout), else its default."""
    try:
        try:
            # Newer Hermes keeps it in tools.approval_context.
            from tools.approval_context import _get_approval_timeout
        except ImportError:
            from tools.approval import _get_approval_timeout
        return float(_get_approval_timeout())
    except Exception:  # noqa: BLE001 — an older or different Hermes
        return APPROVAL_TIMEOUT_S


def _clarify_timeout() -> float:
    """Hermes' clarify timeout (0: none), else its default."""
    try:
        try:
            from approval.clarify_gateway import get_clarify_timeout
        except ImportError:
            from tools.clarify_gateway import get_clarify_timeout
        return float(get_clarify_timeout())
    except Exception:  # noqa: BLE001 — an older or different Hermes
        return CLARIFY_TIMEOUT_S


def _quiet_at_screen(store: CallStore, home: Any, session_ids: list[str]) -> bool:
    """Whether an alert call about this turn should hold back: the user keeps
    "quiet at a screen" on and is following the turn on one. Called from the
    turn's own hooks, which is where Hermes binds its source."""
    settings = store.settings()
    return (settings["enabled"] and settings["alerts"] and settings["quiet_at_screen"]
            and _at_screen(home, session_ids))


def _at_screen(home: Any, session_ids: list[str]) -> bool:
    """Whether this turn's message came from Hermes Desktop, the dashboard or
    a terminal, or Conduit has its chat on screen. Unknown counts as not, so
    a fault here can only let a call through."""
    try:
        platform = reply_sources.current_platform()
        transport = reply_sources.current_transport()
        # The plugin's own work update was sent from no screen, whichever
        # client has the chat open; Conduit's on-screen chats still count.
        elsewhere = any(turn_surface.woken(value) for value in session_ids)
        # Nor is a turn Conduit reported sending a terminal's, though the
        # gateway's authority can label its chat cli.
        if transport is None and any(turn_surface.sent_from_conduit_on_authority(value) for value in session_ids):
            elsewhere = True
        source = reply_sources.turn_source(platform, transport)
        if source is None and transport is None:
            # A client typing into a chat the authority runs says which it is
            # when it connects: Hermes Desktop, the web dashboard, the TUI.
            source = reply_sources.turn_client_source()
        if not elsewhere and source in SCREEN_SOURCES:
            return True
        # Hermes' terminal app: no app socket, and not a messaging platform.
        # A fanout is app clients (a chat open on several), never a terminal.
        if (not elsewhere and not reply_sources._is_app_socket(transport) and reply_sources._fanout_peers(transport) is None
                and isinstance(platform, str)
                and platform.strip().lower() in TERMINAL_PLATFORMS):
            return True
    except Exception:  # noqa: BLE001
        logger.debug("Conduit could not tell where this turn came from", exc_info=True)
    try:
        return any(chat_on_screen.on_screen(home, value) for value in session_ids)
    except Exception:  # noqa: BLE001
        logger.debug("Conduit's on-screen chats unreadable", exc_info=True)
        return False


def outcome_note(session_id: str) -> str | None:
    """What this turn of ``session_id`` should know about calls the user
    declined or didn't answer since its last turn, once. Never raises: a
    hook calls this."""
    if not session_id:
        return None
    try:
        store = _store(get_hermes_home())
        taken = store.take_outcomes(session_id)
        now = store.clock()
        return "\n".join(_outcome_line(entry, now) for entry in taken) or None
    except Exception:  # noqa: BLE001
        logger.warning("Conduit could not read call outcomes for this turn", exc_info=True)
        return None


def _outcome_line(entry: dict[str, Any], now: float) -> str:
    ago = _ago(now - entry["at"])
    if entry["outcome"] == "declined":
        what = f"the user declined the phone call you placed {ago}"
    else:
        what = f"the phone call you placed {ago} went unanswered"
    if entry["reason"]:
        what += f' (you were calling to say: "{_quoted(entry["reason"])}")'
    elif entry["title"]:
        what += f' (about "{_quoted(entry["title"])}")'
    elif entry["kind"] == "approval":
        what += " (about an approval you were waiting for)"
    elif entry["kind"] == "question":
        what += " (about a question you asked them)"
    return f"[Conduit: {what}. They haven't heard what you called about; if it still matters, tell them.]"


# What a reason or title can't carry into the note: it can't close the quote
# or the bracket around it.
_QUOTED = str.maketrans({'"': "'", "[": "(", "]": ")"})


def _quoted(text: str) -> str:
    return "".join(char for char in text.translate(_QUOTED) if char.isprintable())


def _ago(seconds: float) -> str:
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 2:
        return "just now"
    if minutes < 90:
        return f"{minutes} minutes ago"
    return f"about {int(minutes / 60 + 0.5)} hours ago"


def call_event(watch: dict[str, Any], outcome: str, *, session_id: str, profile: str) -> dict[str, Any]:
    title = str(watch.get("title") or "")
    reason = str(watch.get("reason") or "")
    subject = f"“{title}”" if title else "Your job"
    given = session_titles.bot_name()
    name = session_titles.shown_name(given, profile)
    if outcome in ("approval", "question"):
        lead = f"{name} needs your OK" if outcome == "approval" else f"{name} has a question for you"
        body = f"{lead}: {reason}" if reason else f"{lead}."
    elif watch.get("origin") == "alert":
        body = f"{name} ran into a problem with your request."
    else:
        # What Hermes said it calls about, else how the job ended.
        body = reason or {
            "done": f"{subject} finished.",
            "failed": f"{subject} failed.",
            "stopped": f"{subject} stopped before finishing.",
        }[outcome]
    call = {"id": watch["id"], "kind": outcome, "title": title, "session_ids": watch["session_ids"]}
    if reason:
        call["reason"] = reason
    if outcome in ("done", "failed", "stopped") and _scheduled_run(watch):
        # Hermes keeps a scheduled job's chat read-only (cron_session_read_only):
        # the call's requests can't run there, so Conduit runs them in a new chat
        # that knows the run (hermes-conduit issue 4376). A call about an approval
        # or a question still answers it in the run.
        call["scheduled"] = True
    if watch.get("origin") == "alert":
        call["origin"] = "alert"
    return push_event(
        "call.requested",
        # From the watch: a resend of this call is the same event to the relay.
        identifier=f"call:{watch['id']}",
        session_id=session_id,
        profile=profile,
        profile_name=given,
        title=CALL_TITLE.format(name=name),
        title_label="call.requested",
        body=body,
        call=call,
    )


# Sessions of scheduled jobs' runs still going, seen by a turn's task id,
# newest last: an end that comes without one (a chat close ending the turn)
# still knows the run. An end lets its session go, as its watches keep the mark.
_SCHEDULED_SESSIONS: dict[str, None] = {}
_SCHEDULED_SESSIONS_KEPT = 256
_scheduled_sessions_lock = threading.Lock()


def note_scheduled_run(session_id: Any, task_id: Any, *, mark: bool = True, ended: bool = False) -> None:
    """A turn of a scheduled job's run marks the watches on its session, so a
    watch the app registered on a gateway-owned run (a ``local-…`` session the
    id doesn't tell) still calls from the run (hermes-conduit issue 4376).
    ``mark=False`` (a turn's start) only remembers the run, for an end that
    comes without its task id; ``ended`` (the turn's end) forgets it once its
    watches are marked."""
    if not isinstance(session_id, str) or not session_id:
        return
    try:
        run = cron_runs.job_id(session_id, task_id) is not None
        with _scheduled_sessions_lock:
            if run:
                _SCHEDULED_SESSIONS.pop(session_id, None)
                _SCHEDULED_SESSIONS[session_id] = None
                while len(_SCHEDULED_SESSIONS) > _SCHEDULED_SESSIONS_KEPT:
                    _SCHEDULED_SESSIONS.pop(next(iter(_SCHEDULED_SESSIONS)), None)
            elif session_id not in _SCHEDULED_SESSIONS:
                return
        if not mark:
            return
        _store(get_hermes_home()).mark_scheduled(session_id)
        if ended:
            with _scheduled_sessions_lock:
                _SCHEDULED_SESSIONS.pop(session_id, None)
    except Exception:  # noqa: BLE001 — a hook must never break the turn
        logger.warning("Conduit could not mark a scheduled run's call watches", exc_info=True)


def _scheduled_run(watch: dict[str, Any]) -> bool:
    """Whether a call comes from a scheduled job's run: its watch says so (the
    call tool and call watches know the run by its task id), or a session id
    is a run's own (``cron_<job>_<time>``), as a failed run's alert call is."""
    if watch.get("scheduled") is True:
        return True
    return any(cron_runs.job_id(session_id) is not None for session_id in watch.get("session_ids") or [])


def call_delivery(answer: Any) -> str:
    """Where the relay says a call went, for the host's log: a call that
    rang nowhere is told apart from one that rang, without the phone's trace."""
    answer = answer if isinstance(answer, dict) else {}
    if answer.get("duplicate") is True:
        # A retry of a request the relay already sent: it went the first time.
        return "already sent (a retry of the same call)"
    if answer.get("delivered") is False:
        return "not sent: the paired iPhone turned off notifications of this kind"
    if answer.get("rang") is not True:
        return ("sent as a \"Hermes wants to talk\" notification: the relay didn't ring the paired iPhone "
                "(Ring like a phone call is off, Conduit hasn't registered it, or Apple refused the ring; "
                "the relay's log says which)")
    if answer.get("watch") is True:
        return "rang the paired iPhone, and sent the ring to its Apple Watch (the relay's log says if Apple refused it)"
    if answer.get("watch") is False:
        return "rang the paired iPhone; no Apple Watch rings for it"
    return "rang the paired iPhone"


def can_ring() -> bool:
    """Whether a call from Hermes can ring anywhere: an iPhone is paired, or
    Conduit on a computer asked for rings lately (a computer with no iPhone,
    which rings by itself). Never raises."""
    try:
        if client.load_state() is not None:
            return True
        return _store(get_hermes_home()).computer_known()
    except Exception:  # noqa: BLE001
        return False


def _ring_computer_only(event: dict[str, Any], why: str = "no iPhone is paired") -> bool:
    """No iPhone is paired (or the relay knows none of its pairings): the call
    rings Conduit on a computer that's asking for rings, and goes nowhere else
    (no push has a phone to reach). Whether one rang."""
    try:
        listens = _store(get_hermes_home()).computer_listens()
    except Exception:  # noqa: BLE001
        listens = False
    if listens:
        logger.info("Conduit call request: rang Conduit on a computer (%s)", why)
        _note_ring(event)
    else:
        logger.info("Conduit call request dropped: %s and no computer is asking for rings", why)
    return listens


def _send_moving(event: dict[str, Any]) -> Any:
    """Sends the call through the main pairing. When the relay answers it 401
    (it no longer knows that gateway), the plugin moves the main pairing to the
    next device the relay hasn't refused (client.move_main_off_refused), and
    the call goes there at once, as many times as there are devices to move to."""
    tried: set[str] = set()
    while True:
        state = client.load_state() or {}
        tried.add(str(state.get("credential")))
        try:
            return client.send_now(event)
        except RuntimeError as error:
            moved = client.load_state() or {}
            if getattr(error, "status", 0) != 401 or not getattr(error, "from_relay", False) \
                    or str(moved.get("credential")) in tried:
                raise
            logger.warning("Conduit call request: the relay no longer knows the device calls rang; "
                           "calling the next paired device instead")


# Settings' Try a test call (hermes-conduit "Calls from Hermes"): the chat a
# test ring names. No chat has it: Conduit tells a test call by it, says calls
# work when it's answered and hangs up, and opens no chat. A reserved key
# rather than a kind of its own, so a relay or an app that predates it still
# rings it.
TEST_CALL_SESSION = "conduit-test-call"
TEST_CALL_REASON = "This is a test call from Conduit's settings. Calls from Hermes ring here."


def test_call_event(*, profile: str) -> dict[str, Any]:
    """The test ring: a call request like Hermes' own, about no job."""
    given = session_titles.bot_name()
    name = session_titles.shown_name(given, profile)
    call = {"id": uuid.uuid4().hex[:24], "kind": "done", "session_ids": [TEST_CALL_SESSION],
            "reason": TEST_CALL_REASON}
    event = push_event(
        "call.requested",
        identifier=f"call:test:{call['id']}",
        session_id=TEST_CALL_SESSION,
        profile=profile,
        profile_name=given,
        title=CALL_TITLE.format(name=name),
        title_label="call.requested",
        body=TEST_CALL_REASON,
        call=call,
    )
    # The Apple Watch's answer opens a voice call with Hermes, which a test
    # has nothing for: the relay rings the iPhone alone (one that doesn't
    # read this rings both).
    event["ring_watch"] = False
    return event


def _main_device() -> dict[str, Any]:
    """The device calls ring now, as Settings names it."""
    state = client.load_state() or {}
    key = str(state.get("installation_id") or "")
    device: dict[str, Any] = {"installation": key[:8]} if key else {}
    if isinstance(state.get("device_name"), str) and state["device_name"]:
        device["name"] = state["device_name"]
    moved = state.get("main_moved")
    if isinstance(moved, dict):
        device["moved_from"] = moved.get("from_device_name") or str(moved.get("from_installation_id") or "")[:8]
    return device


def test_call(*, profile: str) -> dict[str, Any]:
    """Rings the device calls ring now, at once, through the same relay path
    as Hermes' calls (the main pairing, moved off one the relay refused), and
    says where it went or where it stopped. Unlike a call from Hermes it
    never falls back to a push, and nothing waits on the user: it is the
    user's own probe. ``outcome`` is one of:

    - ``rang``: Apple took the ring for the iPhone (``watch`` false: the
      Watch isn't rung for a test); a computer asking for rings rings too.
    - ``not_rung``: the relay sent a notification instead (``ring_refused``
      says why when the relay names it: ``no_ring_token`` when the iPhone
      gave the relay no call token, ``no_call`` when the call didn't fit in
      a ring, ``apns_unreachable`` when the relay couldn't reach Apple, else
      Apple's reason, BadDeviceToken for a development build's token).
    - ``muted``: the iPhone turned off this kind of notification.
    - ``apple_refused``: neither the ring nor the notification reached Apple
      (``reason``).
    - ``refused``: the relay knows none of this profile's iPhones (401).
    - ``blocked``: something in front of the relay refused this host.
    - ``relay_failed``: the relay couldn't be reached or failed (``detail``);
      a computer asking for rings rings for it too, as for a call whose
      delivery retries ran out.
    - ``computer``: no iPhone takes calls; a computer asking for rings rang.
    - ``nowhere``: no iPhone is paired and no computer is asking for rings.
    """
    _say_stale_build()
    event = test_call_event(profile=profile)
    if client.load_state() is None:
        return {"outcome": "computer" if _ring_computer_only(event, "a test call, no iPhone is paired") else "nowhere"}
    try:
        answer = _send_moving(event)
    except Exception as error:  # noqa: BLE001 — every failure is the answer
        device = _main_device()
        status = getattr(error, "status", 0)
        from_relay = getattr(error, "from_relay", False)
        detail = getattr(error, "detail", "")
        if status == 401 and from_relay:
            rang = _ring_computer_only(event, "a test call, the relay no longer knows this profile's iPhones")
            return {"outcome": "refused", "device": device, "computer": rang}
        if status == 403 and not from_relay:
            return {"outcome": "blocked", "device": device}
        if detail in APNS_FAILURES:
            result: dict[str, Any] = {"outcome": "apple_refused", "device": device,
                                      "reason": getattr(error, "reason", "") or detail}
            if getattr(error, "ring_refused", ""):
                result["ring_refused"] = error.ring_refused
            return result
        if not status and client.load_state() is None:
            # Unpaired while the test was on its way: what an unpaired start says.
            return {"outcome": "computer" if _ring_computer_only(event, "a test call, no iPhone is paired") else "nowhere"}
        # Transport, a relay that failed, or a refusal a retry can't fix (the
        # daily call ceiling): said as it is, the user tries again later. The
        # error's kind only, never its text, which can name the relay's host.
        # A transport failure or a relay that failed to handle it (the same
        # failures deliver retries) still keeps the ring for a computer asking
        # for rings, as deliver does once its retries run out: the outcome
        # stays relay_failed, but the test call reaches the rings feed.
        rang = (not status or status >= 500) and _ring_computer_only(event, "a test call, the relay couldn't take it")
        return {"outcome": "relay_failed", "device": device, "computer": bool(rang),
                "detail": (detail if status else type(error).__name__)[:120] or f"status {status}"}
    device = _main_device()
    answer = answer if isinstance(answer, dict) else {}
    logger.info("Conduit test call: %s", call_delivery(answer))
    if answer.get("delivered") is False:
        return {"outcome": "muted", "device": device}
    if answer.get("rang") is not True:
        result = {"outcome": "not_rung", "device": device}
        refused = answer.get("ring_refused")
        if isinstance(refused, str) and refused:
            result["ring_refused"] = refused[:80]
        return result
    _note_ring(event, answer)
    return {"outcome": "rang", "device": device, "watch": answer.get("watch") is True}


def test_call_summary(result: dict[str, Any]) -> str:
    """test_call's answer in a sentence, for the host's terminal (Conduit
    writes its own, in the app's language)."""
    device = result.get("device") if isinstance(result.get("device"), dict) else {}
    name = device.get("name") or (f"device {device['installation']}" if device.get("installation") else "the paired iPhone")
    moved = f" (calls moved there from {device['moved_from']}, which the relay no longer knows)" if device.get("moved_from") else ""
    why = result.get("ring_refused") or ""
    because = {
        "no_ring_token": "it gave the relay no call token: Ring like a phone call is off in Conduit, or calls aren't available there",
        "BadDeviceToken": "Apple refused its call token: a development (Xcode) build's tokens only work with Apple's sandbox; "
                          "install Conduit from TestFlight or the App Store",
        "Unregistered": "Apple says Conduit is no longer installed there",
        "DeviceTokenNotForTopic": "Apple says its call token belongs to another app",
        "no_call": "the call didn't fit in a ring, so the relay sent a notification",
        "apns_unreachable": "the relay couldn't reach Apple to ring it",
    }.get(why, f"Apple refused the ring ({why})" if why else "")
    outcome = result.get("outcome")
    if outcome == "rang":
        return f"Rang {name}{moved}."
    if outcome == "not_rung":
        return f"{name} got a notification instead of a ring" + (f": {because}." if because else ".")
    if outcome == "muted":
        return f"Nothing rang: {name} turned off this kind of notification."
    if outcome == "apple_refused":
        reason = result.get("reason") or "unknown"
        return f"Nothing reached {name}: Apple refused it ({reason})" + (f"; the ring failed because {because}." if because else ".")
    if outcome == "refused":
        tail = " A computer running Conduit rang instead." if result.get("computer") else ""
        return ("Nothing rang: the relay no longer knows this profile's iPhones. Open Conduit's Settings > Notifications "
                f"on the iPhone and pair this profile again.{tail}")
    if outcome == "blocked":
        return "Nothing rang: something in front of the relay (a firewall or blocklist) refused this host."
    if outcome == "relay_failed":
        detail = result.get('detail') or 'no answer'
        if result.get("computer"):
            return f"The relay couldn't take it ({detail}), so no iPhone rang; a computer running Conduit rang instead."
        return f"Nothing rang: the relay couldn't take it ({detail}). Try again shortly."
    if outcome == "computer":
        return "Rang Conduit on a computer: no iPhone is paired with this profile."
    return "Nothing rang: no iPhone is paired with this profile and no computer running Conduit is asking for rings."


def _speech_server_prewarm_target() -> tuple[str, dict[str, str]] | None:
    """(url, headers) of this profile's speech server, when it can be warmed.

    The URL, key and model are the live voice's own (speech_server_config):
    the checked URL asking for the set model, and ``api_key`` or else what
    ``api_key_file`` holds. None when no speech server is set, or what is set
    is something the live voice wouldn't dial either."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except Exception as error:  # noqa: BLE001 — a call rings without a prewarm
        logger.info("Conduit call prewarm skipped: the Hermes config couldn't be read (%s)", type(error).__name__)
        return None
    voice = config.get("voice") if isinstance(config, dict) else None
    server = voice.get("speech_server") if isinstance(voice, dict) else None
    if not isinstance(server, dict) or not str(server.get("url") or "").strip():
        return None
    try:
        url, key = speech_server_config.target(server)
    except speech_server_config.KeyFileError as error:
        logger.info("Conduit call prewarm skipped: the speech server key file can't be used: %s", error.reason)
        return None
    except ValueError as error:
        logger.info("Conduit call prewarm skipped: %s", error)
        return None
    return url, ({"Authorization": f"Bearer {key}"} if key else {})


def _speech_server_prewarm_port(url: str) -> int:
    parts = urllib.parse.urlsplit(url)
    return parts.port or (443 if parts.scheme == "wss" else 80)


def _speech_server_prewarm_addresses(url: str) -> list[str] | None:
    """The addresses this host resolves the speech server's name to, or None
    when it can't resolve it."""
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, _speech_server_prewarm_port(url), type=socket.SOCK_STREAM)
    except OSError:
        return None
    return list(dict.fromkeys(str(info[4][0]) for info in infos if info[4]))


def _speech_server_prewarm_refuses(addresses: list[str]) -> bool:
    """True, and logged, when any address is a cloud metadata address."""
    if any(speech_server_config.host_is_metadata(address) for address in addresses):
        logger.info("Conduit call prewarm skipped: the speech server resolves to a cloud metadata address")
        return True
    return False


def _speech_server_prewarm_proxied_name_refused(url: str) -> bool:
    """The live voice's check before a proxied dial: a name this host resolves
    to a cloud metadata address is refused even though the proxy dials it. A
    name only the proxy can resolve is allowed."""
    addresses = _speech_server_prewarm_addresses(url)
    return bool(addresses) and _speech_server_prewarm_refuses(addresses)


class _PrewarmRedirectRefused(ValueError):
    """A redirect the prewarm's handshake was answered with and didn't follow."""


def _speech_server_prewarm_socket(url: str) -> socket.socket | None:
    """A TCP connection to the speech server's checked addresses, or None.

    The name is looked up here and every address it gives is checked, as the
    live voice's dial does: one that is a cloud metadata address refuses the
    prewarm, and the dial goes to the checked addresses so a second lookup
    can't answer differently. A name this host can't resolve isn't warmed."""
    port = _speech_server_prewarm_port(url)
    addresses = _speech_server_prewarm_addresses(url)
    if addresses is None:
        logger.info("Conduit call prewarm skipped: the speech server's name didn't resolve")
        return None
    if not addresses or _speech_server_prewarm_refuses(addresses):
        return None
    error: OSError | None = None
    for address in addresses:
        try:
            return socket.create_connection((address, port), timeout=SPEECH_PREWARM_OPEN_TIMEOUT_S)
        except OSError as exc:
            error = exc
    logger.info("Conduit call prewarm: the speech server didn't answer: %s", type(error).__name__)
    return None


def _speech_server_prewarm_connect(connect: Any) -> Any:
    """``connect`` (the `websockets` client, new or legacy) that follows no
    redirect: the prewarm's handshake carries the speech server's key, and a
    warm-up has nowhere else to go. None when ``connect`` can't be wrapped, so
    nothing is dialed rather than a dial that might follow one."""
    if not isinstance(connect, type):
        return None

    class NoRedirect(connect):  # type: ignore[misc, valid-type]
        def process_redirect(self, exc: Exception) -> Any:  # websockets 13+
            # Every connection error comes here; the client follows a returned URL and raises a
            # returned exception, so only a redirect it would follow becomes a refusal.
            followed = super().process_redirect(exc)
            if isinstance(followed, str):
                return _PrewarmRedirectRefused("the call prewarm follows no redirect")
            return followed

        def handle_redirect(self, uri: str) -> None:  # the legacy client
            # The legacy client follows unless this raises.
            raise _PrewarmRedirectRefused("the call prewarm follows no redirect")

    return NoRedirect


def _speech_server_prewarm_proxy(url: str, connect: Any) -> dict[str, Any] | bool | None:
    """How the prewarm reaches the server, as the live voice does: False when
    it dials straight to the checked addresses, the connect arguments when
    CONDUIT_PUSH_PROXY or (websockets 15+) the environment's proxy carries it
    (the proxy looks the name up), None when a proxy is set but can't be used."""
    from . import push_proxy
    try:
        kwargs = push_proxy.websocket_kwargs(url, connect)
    except push_proxy.ProxyUnavailableError as error:
        logger.info("Conduit call prewarm skipped: %s", error)
        return None
    if kwargs:
        return kwargs
    try:
        from websockets.proxy import get_proxy
        from websockets.uri import parse_uri
    except ImportError:
        return False
    try:
        return {} if get_proxy(parse_uri(url)) is not None else False
    except Exception:  # noqa: BLE001 — settings it can't read: dial directly, as the live voice does
        return False


async def _speech_server_prewarm_off_loop(work: Any, url: str, slow: str = "looking the speech server up took too long") -> Any:
    """``work(url)`` (a name lookup, a TCP dial) on a daemon thread of its
    own, or None when it takes longer than the open timeout. Nothing waits for
    the thread, the process's exit included, so a resolver that hangs ends the
    prewarm instead of holding it or a shutdown. ``slow`` says what took too
    long, in the log. A socket that lands after the timeout is closed."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(outcome: Any, error: BaseException | None) -> None:
        if future.done():
            # Too late: nobody takes it, so a socket closes here.
            if hasattr(outcome, "close"):
                outcome.close()
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(outcome)

    def run() -> None:
        try:
            outcome, error = work(url), None
        except BaseException as exc:  # noqa: BLE001 — handed to the waiting prewarm
            outcome, error = None, exc
        try:
            loop.call_soon_threadsafe(settle, outcome, error)
        except RuntimeError:  # the prewarm's loop already ended
            if hasattr(outcome, "close"):
                outcome.close()

    threading.Thread(target=run, name="conduit-prewarm-lookup", daemon=True).start()
    try:
        return await asyncio.wait_for(future, timeout=SPEECH_PREWARM_OPEN_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.info("Conduit call prewarm skipped: %s", slow)
        return None


def _prewarm_speech_server(target: tuple[str, dict[str, str]]) -> str:
    """Dials the speech server once so a sleeping host wakes and its realtime
    model starts while the call rings. Closes as soon as the server answers
    (or the timeout passes); never raises into the call. Returns, and logs,
    "warm" once it answered, "connected" when it took the connection but sent
    nothing in time, "not_ready" when it didn't, "no_client" when the
    websockets package is missing."""
    url, headers = target

    async def dial() -> str:
        try:
            from websockets.asyncio.client import connect
            options: dict[str, Any] = {"additional_headers": headers}
        except ImportError:  # websockets < 13
            try:
                from websockets import connect  # type: ignore[no-redef]
                options = {"extra_headers": headers}
            except ImportError:
                return "no_client"
        connect = _speech_server_prewarm_connect(connect)
        if connect is None:
            logger.info("Conduit call prewarm skipped: this websockets client can't be kept from following redirects")
            return "not_ready"
        proxied = _speech_server_prewarm_proxy(url, connect)
        if proxied is None:
            return "not_ready"
        sock = None
        if proxied is False:
            sock = await _speech_server_prewarm_off_loop(
                _speech_server_prewarm_socket, url, slow="the speech server didn't answer in time"
            )
            if sock is None:
                return "not_ready"
            sock.settimeout(None)
            options["sock"] = sock
            # Direct by construction, as the live voice's direct dial: no proxy is read again.
            try:
                if "proxy" in inspect.signature(connect).parameters:
                    options["proxy"] = None
            except (TypeError, ValueError):
                pass
        else:
            refused = await _speech_server_prewarm_off_loop(_speech_server_prewarm_proxied_name_refused, url)
            if refused is not False:  # refused, or the lookup didn't finish in time
                return "not_ready"
            options.update(proxied)
        try:
            async with connect(url, open_timeout=SPEECH_PREWARM_OPEN_TIMEOUT_S, **options) as socket_:
                try:
                    await asyncio.wait_for(socket_.recv(), timeout=SPEECH_PREWARM_FIRST_EVENT_S)
                except asyncio.TimeoutError:
                    return "connected"
            return "warm"
        except Exception as error:  # noqa: BLE001 — the ring still goes
            if sock is not None:
                sock.close()
            if isinstance(error, _PrewarmRedirectRefused) or isinstance(error.__cause__, _PrewarmRedirectRefused):
                logger.info("Conduit call prewarm: the speech server answered with a redirect, not followed")
            else:
                logger.info("Conduit call prewarm: the speech server didn't answer: %s", type(error).__name__)
            return "not_ready"

    try:
        outcome = asyncio.run(dial())
    except Exception as error:  # noqa: BLE001 — a prewarm must never stop a call
        logger.info("Conduit call prewarm failed: %s", type(error).__name__)
        return "not_ready"
    if outcome == "warm":
        logger.info("Conduit call prewarm: the speech server answered")
    elif outcome == "connected":
        logger.info("Conduit call prewarm: the speech server took the connection but sent nothing in %.0f s",
                    SPEECH_PREWARM_FIRST_EVENT_S)
    elif outcome == "no_client":
        logger.info("Conduit call prewarm skipped: the websockets package isn't installed")
    return outcome


def _start_speech_server_prewarm() -> None:
    """Starts the background warm-up dial when this profile has a speech
    server set. Does not block: the settings, the key and the dial are all
    read in the background, and the call rings at once."""
    if _stopped.is_set():
        return

    def warm() -> None:
        # Read in the background too: a key file on a slow mount mustn't hold the ring.
        target = _speech_server_prewarm_target()
        if target is not None:
            _prewarm_speech_server(target)

    try:
        started = _spawn(warm)
    except Exception as error:  # noqa: BLE001 — a call rings without a prewarm
        logger.info("Conduit call prewarm could not start: %s", type(error).__name__)
        return
    if started is False:
        logger.debug("Conduit call prewarm skipped: the plugin is unloading")


def deliver(event: dict[str, Any], fallback: dict[str, Any] | None) -> None:
    _say_stale_build()
    _start_speech_server_prewarm()
    if client.load_state() is None:
        if _stopped.is_set():
            logger.info("Conduit call request dropped: the plugin was unloaded")
            return
        _ring_computer_only(event)
        return
    relay_failed = False
    for delay in DELIVERY_DELAYS_S:
        if delay:
            _sleep(delay)
        if _stopped.is_set():
            logger.info("Conduit call request dropped: the plugin was unloaded")
            return
        try:
            answer = _send_moving(event)
        except RuntimeError as error:
            if getattr(error, "status", 0) >= 500 and getattr(error, "detail", "") not in APNS_FAILURES:
                # The relay (or a proxy in front of it) failed to handle it:
                # worth another try.
                logger.warning("Conduit call request delivery failed: %s", error)
                relay_failed = True
                continue
            # The relay refused it, the profile lost its pairing, or the
            # relay took it and Apple didn't. The relay gives the id back
            # after an Apple failure, so a retry would be sent again, but
            # Apple just refused or couldn't be reached: the usual push
            # goes instead, at once, rather than a ring that comes late.
            logger.warning("Conduit call request refused: %s", error)
            # The relay knows none of this profile's iPhone pairings: as with
            # no iPhone paired, a computer asking for rings rings by itself.
            # The usual push still goes, to any device the relay takes.
            if getattr(error, "status", 0) == 401 and getattr(error, "from_relay", False):
                _ring_computer_only(event, "the relay no longer knows this profile's iPhones")
            break
        except Exception as error:  # noqa: BLE001 — transport: try again
            logger.warning("Conduit call request delivery failed: %s", error)
            continue
        # After a failure, a duplicate doesn't say the call went: an older
        # relay kept the id of an event it failed to send, and
        # answers the retry as a duplicate without sending it. Today's
        # relay gives a failed send's id back, so there a duplicate means an
        # earlier try did go, and the usual push below comes as a second
        # notice: one too many beats none.
        if not (relay_failed and isinstance(answer, dict) and answer.get("duplicate")):
            logger.info("Conduit call request: %s", call_delivery(answer))
            if isinstance(answer, dict) and answer.get("rang") is True and answer.get("duplicate") is not True:
                _note_ring(event, answer)
            return
        logger.warning("Conduit call request was taken but never sent")
        break
    else:
        # Every try failed in a way worth retrying (the relay or a proxy in
        # front of it failed to handle the call, or the transport dropped):
        # the loop ran out without the relay answering. The usual push below
        # still goes, and a computer asking for rings rings for the call too,
        # exactly as with no iPhone paired, so a relay edge failing (502s
        # observed) doesn't lose the call for rings-feed consumers (Conduit
        # on a computer, Android over Direct). Answered and refused calls
        # return or break above, so this never adds a second record beside
        # the rang path; add_ring also keeps only the first entry per call id.
        _ring_computer_only(event, "every delivery try to the relay failed")
    if fallback is not None and not client.enqueue(fallback):
        logger.warning("Conduit could not queue the usual push for a call that didn't go out")
