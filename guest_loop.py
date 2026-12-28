"""The guest lane's serving loop: the lease, dispatch, dedupe and turns (guest access, stage 2).

One loop per installation reads the guest inbox: whichever process holds
``conduit-guests/loop.lock`` (an ``fcntl`` lock taken without waiting, as
``room_links.LinkLoop.lease`` takes the Links'). Without it the loop reads
nothing. ``start`` runs it in a daemon thread; tests call ``poll_once``.

With no guest and no invite (``GuestRecords.has_any``) the loop takes no
lease, makes no file and starts no watcher: it only looks again now and then.

``stop`` ends the reading: an inbox read already out when it comes is let go
unhandled, nothing new starts, and ``start`` afterwards reads on a fresh thread.
A turn is its worker's only while this loop holds the lease and the ledger
has it running or waiting. A worker whose turn isn't its own any more (this
loop lost the lease, or another holder ended the turn ``lost``) lets it go at
its next batch, tool event or item: it stops the run, sends and keeps no more
batches (``Ledger.batch`` keeps none for an ended turn), sends no close, and
ends the turn ``lost`` itself if nobody has. A lost turn's close takes the n
after the last batch kept (``Ledger.end_lost``), so no batch sent later can
share its message id.

When it first holds the lease it ends every turn the ledger says is running or
waiting and no thread here owns (a process or Hermes that went away mid-turn)
as ``lost``. A lost turn's tools are what the ledger recorded as they started
and ended: ``done`` and ``failed`` stand, and a call that started and never
ended is reported ``unknown``, since its action may have happened before its
result was saved. The transcript only upgrades such a call to ``done`` when it
provably holds that call's result: by its call id, or, with no id, as the k-th
call of that name after the turn's own user row (``prompt_sha``) in a chat a
guest started, where no other turn can overlap. It never downgrades one.
Recovery is done only when every orphan was ended; otherwise the next pass
tries again. Nothing re-runs a turn.

Each envelope is handled in this order:

1. Its kind has a handler (``guest_handlers.HANDLERS``) and its body parses
   (``guest_protocol.parse_request``); anything else is dropped.
2. The guest's record: a device no active guest owns gets ``guest.revoked``
   and nothing else, even for a request answered before.
3. The reply cache (``Ledger.reply``, per guest and ``req``): a request
   answered before gets the same ``guest.reply`` again, and nothing else runs.
4. The handler. A record or ledger that can't be read, or any other slip,
   refuses the request ``unavailable`` (not kept, so it can be asked again).

A join (from an invite's sender, a ``guest_lane.Joining`` peer) takes the
same record check first (``_handle_join``), and joins only a device no guest
has (``guest_handlers.on_join``).

A turn's envelopes go to its audience (``live_audience``): the device that
sent it, and each of the guest's devices that reconnected to it since. A
Reconnect reads the kept batches and joins under the audience's lock, which
the worker holds while it keeps a batch or ends the turn, so the joining
device misses nothing between its backlog and the live sends.

A send's turn runs on a worker thread, at most ``MAX_CONCURRENT_TURNS`` at once
across all guests; the rest wait in order. The ledger records the run and each
tool before the tool's item goes to the guest. When a tool can't be recorded
the run is stopped and the turn fails ``ledger_unavailable``: an action with no
record would leave an outcome nobody could report. A stream batch that can't be
kept does the same, and isn't sent, so a restart never gives a sent n again. The turn is ended in the
ledger before its close goes out, so Recover has what the guest gets.

An approval Hermes asks in a guest's turn (``approval.request``) is that
guest's, never the owner's (the gateway's hooks read the ledger and send the
owner no push, call or Needs you item for it). When the guest always allows
every pattern it's for on this bot (``Ledger.is_allowed``), the loop answers
it ``once`` at once and the stream says so with an ``approval`` tool item.
Otherwise the turn goes ``waiting``, the prompt is noted open in the ledger,
and a ``guest.prompt`` goes in the stream's order with the next n, kept like
a batch so a Reconnect sends it again. ``guest_handlers.on_answer`` answers
Hermes. Every session id the stream reports is noted on the turn, so a turn
a compression moved is still found by the hooks.

A guest's Stop (``stop_turn``) stops the run, at once or as soon as the run
starts, and the turn closes through its stream failed with code ``stopped``.
A turn stopped while still queued never reaches Hermes.

Always allow is offered, and a kept one answers, only for an approval whose
own ``choices`` Hermes gave ``always``: a guest's grant is never broader than
what Hermes itself would let last.

With no guest and no invite in the records, the loop holds the lease but
reads nothing: the mailbox is never asked (most hosts never have a guest).

Invites that ran out unused leave their senders (``gi-{id}``) on the inbox.
A records write that drops expired invites deletes their senders (as a
chore), and once per lease and every ``INVITE_SWEEP_S`` after, the inbox's
invite senders are checked against the invites still kept
(``sweep_invite_senders``), so those another process dropped go too.

When it first holds the lease it also finishes every revoke left half-done
(a revoked record still here: ``finish_revokes``), and takes the revokes
another process handed it (``ask_revoke``: the CLI's, while this loop runs
in the dashboard), so a guest's turns are stopped where they run. A thread
beside the reader looks for those every ``REQUEST_POLL_S``.

Only codes, sizes and timings are logged; a kind the protocol doesn't know is
logged as ``other``.
"""

from __future__ import annotations

import collections
import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Iterator, Optional

from . import (guest_admissions, guest_chats, guest_desk, guest_files, guest_handlers, guest_lane, guest_ledger, guest_live,
               guest_phone, guest_protocol, guest_records, guest_reminders, guest_stream, guest_turns, room_envelope, room_links,
               room_mailbox, room_rules)

logger = logging.getLogger(__name__)

# Set by the dashboard's routes (dashboard/api/guests.py): gives up guests' lost turns in a chat through the gateway
# that holds it, for a lane running in a standalone dashboard. ``(session id, profile, guest ids) -> settled``.
settle_on_gateway: Optional[Callable[[str, str, list], bool]] = None

LEASE_NAME = "loop.lock"
MAX_CONCURRENT_TURNS = 4
# Leaves run at once on their own threads, so one guest's never waits on another's turns.
MAX_CHORES = 4
# File windows waiting to be sent at once (each holds its chunks in memory).
MAX_FILE_WINDOWS = 8
BATCH_INTERVAL_S = 0.25
# How long a finished turn waits for its pump to send the close before the ledger is ended without it.
CLOSE_GRACE_S = 300.0
# What a guest's message waits behind (``_chat_state``), for the log.
WAITS_FOR = {"running": "another turn runs in its chat", "lost": "a turn a restart cut off holds its chat",
             "unread": "its chat's queue can't be read"}
# How long a guest's message waits for the turn already running in its chat, and how often it looks.
QUEUE_WAIT_S = 600.0
QUEUE_POLL_S = 0.5
# Behind a turn a restart cut off, or a queue that can't be read, only this long: a guest's own is settled at once
# (``_settle_lost_runs``, tried again every ``SETTLE_RETRY_S``), and the owner's waits for the owner's Retry or Discard.
LOST_WAIT_S = 10.0
SETTLE_RETRY_S = 2.0
IDLE_S = 2
# How long ``stop`` waits for the reader to let go (a long-poll read may hold it longer).
STOP_JOIN_S = 1.0
MAX_BACKOFF_S = 300
# How long a Revoke, Leave or a device's removal waits for the guest's stopped turns to close.
END_TURNS_WAIT_S = 15.0
# The owner's revokes handed to this loop by another process (``ask_revoke``): looked for this often.
REQUESTS = "requests"
REQUEST_POLL_S = 1.0
# How often the inbox's invite senders are checked against the invites still kept (``sweep_invite_senders``).
INVITE_SWEEP_S = 3600.0
_GUEST_ID = guest_records.ID
# Answered with how things stand now, never from the reply cache: asking twice changes nothing more.
_CURRENT = frozenset({guest_protocol.BOTS, guest_protocol.REMINDERS, guest_protocol.LIVE, guest_protocol.LIVE_ON,
                      guest_protocol.LIVE_END, guest_protocol.WATCH, guest_protocol.RING})
_TOOL_STATES = {"tool.started": "started", "tool.completed": "done", "tool.failed": "failed"}
_LEDGER_ERRORS = (sqlite3.Error, guest_ledger.LedgerReadError)
# Failures of this side's stream (guest_turns), not the run's: the run is stopped so nothing more of it runs.
_CLIENT_FAILURES = frozenset({"stream_lost", "turn_timeout"})


class _TurnPool:
    """Runs jobs on threads, at most ``limit`` at once, the rest in order."""

    def __init__(self, limit: int, label: str = "Guest turn") -> None:
        self._limit = limit
        self._label = label
        self._cond = threading.Condition()
        self._queue: collections.deque = collections.deque()
        self._running = 0
        self._returning = 0
        self._counts: dict[str, int] = {}

    def submit(self, turn_id: str, job: Callable[[], None]) -> None:
        with self._cond:
            self._counts[turn_id] = self._counts.get(turn_id, 0) + 1
            self._queue.append((turn_id, job))
            self._spawn()

    def alive(self) -> set[str]:
        with self._cond:
            return set(self._counts)

    def wait_idle(self, timeout: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: not self._counts, timeout=timeout)

    def wait_for(self, turn_ids: set[str], timeout: float) -> bool:
        """Waits for these turns' jobs to end (queued ones included)."""
        with self._cond:
            return self._cond.wait_for(lambda: not (set(self._counts) & turn_ids), timeout=timeout)

    @contextlib.contextmanager
    def idle(self) -> Iterator[None]:
        """Gives this job's place up while it only waits, so a waiting turn
        never holds back one that could run, and takes one again after (ahead
        of the queue: it started first)."""
        with self._cond:
            self._running -= 1
            self._spawn()
        try:
            yield
        finally:
            with self._cond:
                self._returning += 1
                try:
                    self._cond.wait_for(lambda: self._running < self._limit)
                finally:
                    self._returning -= 1
                self._running += 1

    def _spawn(self) -> None:
        if self._returning:
            self._cond.notify_all()
        while self._running + self._returning < self._limit and self._queue:
            turn_id, job = self._queue.popleft()
            self._running += 1
            threading.Thread(target=self._work, args=(turn_id, job), name="conduit-guest-turn",
                             daemon=True).start()

    def _work(self, turn_id: str, job: Callable[[], None]) -> None:
        try:
            job()
        except Exception as exc:  # noqa: BLE001 - one job's slip never stops the others
            logger.warning("%s ended on an error (%s)", self._label, type(exc).__name__)
        finally:
            with self._cond:
                self._running -= 1
                left = self._counts.get(turn_id, 0) - 1
                if left > 0:
                    self._counts[turn_id] = left
                else:
                    self._counts.pop(turn_id, None)
                self._spawn()
                self._cond.notify_all()


class _Audience:
    """The devices a live turn's envelopes go to: the one that sent it, then
    each device of the guest's that reconnected to it (``guest.sync``, or a
    repeated send). ``lock`` is held while the pump keeps a batch or ends the
    turn, and while a sync reads the kept batches and joins, so a joining
    device gets every batch either from the ledger or live."""

    def __init__(self, first: guest_lane.GuestPeer) -> None:
        self.lock = threading.Lock()
        self.sender = first.id  # the device the turn is from, whoever joined since
        self._peers = [first]
        self._guard = threading.Lock()

    def add(self, peer: guest_lane.GuestPeer) -> None:
        with self._guard:
            if all(p.id != peer.id for p in self._peers):
                self._peers.append(peer)

    def drop(self, device_ids: Collection[str]) -> None:
        with self._guard:
            self._peers = [p for p in self._peers if p.id not in device_ids]

    def peers(self) -> list[guest_lane.GuestPeer]:
        with self._guard:
            return list(self._peers)


class _Stop:
    """A guest's Stop of one turn. ``asked`` is set by ``stop_turn``; the
    worker gives ``stop_run`` once it knows the run, and reads ``asked`` after
    it learns the run id, so a Stop that comes before the run started stops
    it as soon as it does."""

    def __init__(self) -> None:
        self.original: Optional[guest_records.Guest] = None
        self.run_id: Optional[str] = None
        # Each approval's ``execution_generation`` (Hermes' session authority), which its answer names.
        self.generations: dict[str, int] = {}
        self.asked = threading.Event()
        self.stop_run: Optional[Callable[[], Optional[bool]]] = None
        # The worker's let_go, once it runs: a revoke whose run stop Hermes didn't confirm silences
        # the worker (nothing more of the turn goes to any device) and leaves the row live.
        self.let_go: Optional[Callable[[], None]] = None
        # Whether Hermes refused the last stop_turn's stop of a run it knew.
        self.refused = False


def _kind_for_log(kind: Any) -> str:
    """A guest chooses its envelopes' kind: only the protocol's own go in a log line."""
    return kind if kind in guest_protocol.KINDS_FROM_GUEST else "other"


def _profile_names(root: Path) -> set[str]:
    names = {"default"}
    try:
        with os.scandir(root / "profiles") as entries:
            names.update(entry.name for entry in entries if entry.is_dir())
    except FileNotFoundError:
        pass  # a default-only installation need not have a profiles directory
    except OSError:
        raise guest_records.GuestRecordError("unavailable", "Could not read the bot list. Try again.") from None
    return names


class GuestLoop:
    def __init__(self, root: Any, *, home: Any, clock: Callable[[], float] = time.time, lane: Any = None,
                 records: Optional[guest_records.GuestRecords] = None,
                 ledger: Optional[guest_ledger.Ledger] = None,
                 profile_names: Optional[Callable[[], set[str]]] = None,
                 max_turns: int = MAX_CONCURRENT_TURNS) -> None:
        self.root = Path(root)
        self.home = Path(home)
        self.clock = clock
        self.lane = lane if lane is not None else guest_lane.GuestLane(self.root, clock=clock)
        self.records = records if records is not None else guest_records.GuestRecords(
            self.root, profile_names=profile_names or (lambda: _profile_names(self.root)), clock=clock,
            profile_identity=(lambda bot: guest_records.profile_identity(self.root, bot)) if profile_names is None else None,
            on_pruned=self._invites_pruned)
        self.ledger = ledger if ledger is not None else guest_ledger.Ledger(self.root, clock=clock)
        # Guests' uploads, in chunks, and the files they've finished (stage 3).
        self.files = guest_files.GuestFiles(self.root, self.ledger, clock=clock)
        # The Live calls this process holds (stage 4B).
        self.calls = guest_live.Calls(self)
        # Guests' reminders, fired from the watcher while this loop holds the lease (stage 5).
        self.reminders = guest_reminders.Clockwork(self)
        # What guests' own phones are asked, and which device sent a turn (stage 6).
        self.phone = guest_phone.Store(self.root, clock=self.clock)
        # The pumps of the turns this process is running, by turn id (Task 7's Reconnect).
        self.live: dict[str, guest_stream.StreamPump] = {}
        # Who each of those turns' envelopes go to (``live_audience``), from when the turn is queued.
        self._audiences: dict[str, _Audience] = {}
        # Each queued or running turn's Stop (``stop_turn``), from when the turn is queued.
        self._stops: dict[str, _Stop] = {}
        self._pool = _TurnPool(max_turns, "Guest turn")
        # Work a guest's request starts that may wait on their turns (a Leave), off the reading thread.
        self._chores = _TurnPool(MAX_CHORES, "Guest chore")
        # File windows and push claims wait on the mailbox/relay; keep them off the Leave/revoke pool.
        # guest_handlers.on_watch: each iPhone's last Watch request, and the invite the last one got. Never saved.
        self.watch_asked: dict[str, str] = {}
        self.watch_invites: dict[str, tuple[str, dict]] = {}
        self._io = _TurnPool(MAX_CHORES, "Guest file/push job")
        # A due reminder can wait on a busy chat and the relay: never in the way of files and pairing.
        self._reminders = _TurnPool(MAX_CHORES, "Guest reminder")
        self._file_windows = 0
        self._push_claims: set[str] = set()
        self._lock = threading.Lock()
        self._lease: Any = None
        self._lease_gen = 0
        self._recovered = False
        self._recover_misses = 0
        # When this lease's last invite sweep ran (None: not yet).
        self._swept_at: Optional[float] = None
        self._sweep_soon = False
        # The reader thread's stop; each start() gets a fresh one, so a reader
        # still out on a read when stop() came never reads on after it.
        self._stopped = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # The reader stop whose watcher thread runs (``_start_watcher``), if one does.
        self._watching: Optional[threading.Event] = None
        self._local = threading.local()

    # --- The lease and the thread ------------------------------------------------

    def lease(self, stop: Optional[threading.Event] = None) -> bool:
        """Takes the lane's lease, or keeps it: False while another loop, in
        this process or another, has it, and after ``stop``."""
        with self._lock:
            if (stop or self._stopped).is_set():
                return False
            if self._lease is not None:
                return True
            directory = self.root / guest_lane.DIRECTORY
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = open(directory / LEASE_NAME, "a+b")
            if not room_links._try_lock(handle):
                handle.close()
                return False
            self._lease = handle
            self._lease_gen += 1
            self._recovered = False
            self._swept_at = None
            return True

    def holding(self) -> bool:
        """This loop holds the lease and hasn't been stopped: what anything
        that starts work (a turn) checks first."""
        stop = getattr(self._local, "stop", None) or self._stopped
        with self._lock:
            return self._lease is not None and not stop.is_set()

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._stopped.is_set()

    def start(self) -> "GuestLoop":
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and not self._stopped.is_set():
                return self
            # A reader stop() left on a read keeps its own (set) stop and ends when the read returns.
            self._stopped = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stopped,), name="conduit-guest-loop",
                                            daemon=True)
            self._thread.start()
        return self

    def _start_watcher(self, stop: threading.Event) -> None:
        """Starts this reader's watcher (``_watch``) once, when it first holds
        the lease: a host with no guests never gets one."""
        with self._lock:
            if self._watching is stop or stop.is_set():
                return
            self._watching = stop
        threading.Thread(target=self._watch, args=(stop,), name="conduit-guest-requests", daemon=True).start()

    def stop(self) -> None:
        """Stops reading and lets the lease go. A turn still running is let
        go at its next batch (its run stopped, nothing more sent, ended lost);
        one with nothing more to send closes as it would. An envelope a read
        brings back after this is let go unhandled."""
        self.calls.end_all("host_stopped")
        with self._lock:
            self._stopped.set()
            thread = self._thread
            if self._lease is not None:
                room_links._unlock(self._lease)
                self._lease.close()
                self._lease = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(STOP_JOIN_S)

    def wait_idle(self, timeout: float) -> bool:
        """Waits for every turn this loop runs to end and its close to go, and
        for every chore (a Leave, a file window, a push claim) to finish. For tests."""
        deadline = time.monotonic() + timeout
        return (self._chores.wait_idle(timeout) and self._io.wait_idle(max(0.0, deadline - time.monotonic()))
                and self._reminders.wait_idle(max(0.0, deadline - time.monotonic()))
                and self._pool.wait_idle(max(0.0, deadline - time.monotonic())))

    def run_chore(self, key: str, job: Callable[[], None]) -> None:
        """Runs ``job`` off the reading thread (``MAX_CHORES`` at once), so
        work that waits on turns closing (a guest's Leave) never holds up the
        envelopes of other guests read with it."""
        self._chores.submit(key, job)

    def run_io(self, key: str, job: Callable[[], None]) -> None:
        """Runs a file window or push claim off the reading thread, on its own
        pool so concurrent Leaves/revokes can't hold up every guest's files."""
        self._io.submit(key, job)

    def run_reminder(self, key: str, job: Callable[[], None]) -> None:
        """Runs one due reminder's delivery, on a pool of its own."""
        self._reminders.submit(key, job)

    def file_window_slot(self) -> bool:
        """Takes a slot for one file window about to be queued; False when too
        many are waiting already (the guest is told ``busy``, which may pass)."""
        with self._lock:
            if self._file_windows >= MAX_FILE_WINDOWS:
                return False
            self._file_windows += 1
            return True

    def file_window_done(self) -> None:
        with self._lock:
            self._file_windows = max(0, self._file_windows - 1)

    def push_claim_begin(self, key: str) -> bool:
        """True for the first claim of one push request; False for a redelivery
        while that claim is still running (its one reply will go out)."""
        with self._lock:
            if key in self._push_claims:
                return False
            self._push_claims.add(key)
            return True

    def push_claim_end(self, key: str) -> None:
        with self._lock:
            self._push_claims.discard(key)

    def _watch(self, stop: threading.Event) -> None:
        """Takes the revokes other processes hand this loop (``take_requests``)
        and sends the reminders that come round, while it holds the lease:
        apart from the reader, whose inbox read waits up to
        ``room_mailbox.MAX_WAIT_S``."""
        while not stop.wait(REQUEST_POLL_S):
            try:
                self.take_requests()
            except Exception as exc:  # noqa: BLE001 - the next look tries again
                logger.warning("The guest lane couldn't take a revoke handed to it (%s)", type(exc).__name__)
            try:
                self.reminders.tick()
            except Exception as exc:  # noqa: BLE001 - what's due stays due for the next look
                room_rules.warn_often("guest reminders", "Guests' reminders unreadable (%s): they wait",
                                      getattr(exc, "code", type(exc).__name__), exc_info=False)
            try:
                self.phone.sweep()
            except Exception as exc:  # noqa: BLE001 - the next look tries again
                room_rules.warn_often("guest phone", "What a guest's phone answered not cleared yet (%s)",
                                      type(exc).__name__, exc_info=False)

    def _run(self, stop: threading.Event) -> None:
        backoff = 0
        while not stop.is_set():
            try:
                if not self._has_work() or not self.lease(stop):
                    # No guest and no invite (no lease, no file, no watcher yet), or another loop reads.
                    stop.wait(IDLE_S)
                    continue
                self._start_watcher(stop)
                self._poll(room_mailbox.MAX_WAIT_S, stop)
                backoff = 0
            except Exception as exc:  # noqa: BLE001 - the loop outlives any one pass
                backoff = min(MAX_BACKOFF_S, max(5, backoff * 2))
                logger.warning("The guest lane couldn't finish reading its inbox (%s); trying again in %d s",
                               getattr(exc, "code", type(exc).__name__), backoff)
                stop.wait(backoff)

    # --- One pass ----------------------------------------------------------------

    def poll_once(self, wait: int = 0) -> int:
        """One read of the inbox, each envelope handled in order. Returns how
        many were handled (dropped ones aren't counted); 0 without the lease
        or after ``stop``."""
        return self._poll(wait, self._stopped)

    def _poll(self, wait: int, stop: threading.Event) -> int:
        if not self._has_work():
            # No guest and no invite: no lease is taken (no file made), and the mailbox is never asked.
            if wait:
                stop.wait(IDLE_S)
            return 0
        if not self.lease(stop):
            return 0
        self._local.stop = stop
        with self._lock:
            generation = self._lease_gen
        if not self._recovered:
            self._recover(generation)
        elif self.calls.recovery_due():
            self.run_chore("live-calls", self._recover_calls)
        if self._swept_at is None or time.monotonic() - self._swept_at >= INVITE_SWEEP_S:
            self._swept_at = time.monotonic()
            self.sweep_invite_senders()
        self.files.sweep_if_due()
        sweep_after = self._sweep_soon
        handled = 0
        # A turn a restart cut off keeps its chat busy until it ends here, and a gateway still starting
        # can't end it yet: look again soon, then less often, not a whole long read later.
        self._recover_misses = 0 if self._recovered else min(self._recover_misses + 1, 8)
        read = self.lane.read_once(wait if self._recovered else min(wait, 2 ** (self._recover_misses - 1)))
        if sweep_after:
            self._sweep_soon = False  # only now: a read that failed leaves it for the next one
        for index, (peer, opened) in enumerate(read):
            if not self.holding():
                # stop() came, or the lease went, while the read was out: nothing more starts here.
                logger.info("The guest lane let %d envelopes go unhandled: it stopped reading", len(read) - index)
                break
            try:
                if self._handle(peer, opened):
                    handled += 1
            except Exception as exc:  # noqa: BLE001 - one envelope never stops the rest
                logger.warning("The guest lane couldn't answer a %s (%s)", _kind_for_log(opened.header.kind),
                               getattr(exc, "code", type(exc).__name__))
        if sweep_after and self.holding():
            self.sweep_invite_senders()
        return handled

    def _handle(self, peer: guest_lane.GuestPeer, opened: room_envelope.Opened) -> bool:
        if isinstance(peer, guest_lane.Joining):
            return self._handle_join(peer, opened)
        kind = _kind_for_log(opened.header.kind)
        handler = guest_handlers.HANDLERS.get(opened.header.kind)
        if handler is None:
            logger.info("The guest lane dropped a %s: nothing here answers it", kind)
            return False
        try:
            request = guest_protocol.parse_request(opened.header.kind, opened.body)
        except room_envelope.EnvelopeError as exc:
            logger.info("The guest lane dropped a %s that didn't parse (%s)", kind, exc.code)
            return False
        try:
            guest = self.records.by_device(peer.id)
        except Exception as exc:  # noqa: BLE001 - a record that can't be read is never "no guest"
            logger.warning("Guest records unreadable (%s): a %s refused",
                           getattr(exc, "code", type(exc).__name__), kind)
            self._send_reply(None, peer, guest_handlers.refused(request, "unavailable"))
            return True
        if guest is None or not guest.active:
            self.lane.send(peer, guest_protocol.REVOKED, guest_protocol.revoked_reply_id(request["req"]), guest_protocol.revoked_body())
            return True
        self._seen(peer.id)
        try:
            # A roster is a current view, not a durable receipt. Scope cached
            # history to this grant, including changes made on another device.
            history = opened.header.kind in (guest_protocol.CHATS, guest_protocol.PAGE)
            cache_key = (f"history:{guest.grant_revision}:{request['req']}" if history else request["req"])
            if opened.header.kind in _CURRENT or (history and guest.unavailable_bots):
                cached = None
            else:
                cached = self.ledger.reply(guest.id, cache_key)
        except Exception as exc:  # noqa: BLE001 - an unreadable cache is never "not answered before"
            logger.warning("Guest ledger unreadable (%s): a %s refused", type(exc).__name__, kind)
            self._send_reply(None, peer, guest_handlers.refused(request, "unavailable"))
            return True
        if cached is not None:
            self.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(request["req"]), cached)
            return True
        try:
            reply = handler(self, guest, peer, request)
        except (*_LEDGER_ERRORS, guest_records.GuestRecordError) as exc:
            logger.warning("Guest ledger or records unavailable (%s): a %s refused",
                           getattr(exc, "code", type(exc).__name__), kind)
            reply = guest_handlers.refused(request, "unavailable")
        except Exception as exc:  # noqa: BLE001 - the guest hears something, never silence
            logger.warning("A guest %s slipped (%s): refused unavailable", kind, type(exc).__name__)
            reply = guest_handlers.refused(request, "unavailable")
        if reply is not None:
            self._send_reply(None if opened.header.kind in _CURRENT else guest, peer, reply,
                             cache_key=cache_key)
        return True

    def _handle_join(self, peer: "guest_lane.Joining", opened: room_envelope.Opened) -> bool:
        """A join, the one request taken from an invite's sender (the lane
        lets nothing else come from one, and no join from anyone else). The
        record check comes first, as for every request: a device a revoked
        guest had gets ``guest.revoked``; one an active guest has gets the
        welcome it was given (this ``req``'s, kept in the ledger), else
        finishes a join whose welcome never went (``finish_join``). Only a device no guest has joins (``on_join``)."""
        if opened.header.kind != guest_protocol.JOIN:
            return False
        try:
            request = guest_protocol.parse_request(guest_protocol.JOIN, opened.body)
        except room_envelope.EnvelopeError as exc:
            logger.info("The guest lane dropped a join that didn't parse (%s)", exc.code)
            return False
        try:
            guest = self.records.by_device(peer.id)
            if guest is not None and guest.active and not self._is_stored(peer):
                # The lane read its peers once for the whole batch: this device id was taken in it,
                # by another key. Neither its welcome nor a word about it goes to this one.
                logger.info("The guest lane dropped a join naming a device another key just took")
                return False
            cached = self.ledger.reply(guest.id, guest_handlers.join_key(request["req"])) \
                if guest is not None and guest.active else None
        except Exception as exc:  # noqa: BLE001 - a record that can't be read is never "no guest"
            logger.warning("Guest records or ledger unreadable (%s): a join refused",
                           getattr(exc, "code", type(exc).__name__))
            self.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(request["req"]),
                           guest_handlers.refused(request, "unavailable"))
            return True
        if guest is not None and not guest.active:
            self.lane.send(peer, guest_protocol.REVOKED, guest_protocol.revoked_reply_id(request["req"]), guest_protocol.revoked_body())
        elif guest is not None and (guest.stale_bots or guest.unavailable_bots):
            code = "stale_bot" if guest.stale_bots else "unavailable"
            self.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(request["req"]),
                           guest_handlers.refused(request, code))
        elif cached is not None:
            # Retain the device token but never replay a removed grant.
            if tuple(bot["id"] for bot in cached["bots"]) != guest.live_bots:
                cached = {**cached, "bots": guest_handlers.bot_list(self.home, guest.live_bots,
                                                                    guest=guest, files=self.files)}
            self.lane.send(peer, guest_protocol.WELCOME, guest_handlers.welcome_id(request["req"]), cached)
        elif guest is not None:
            guest_handlers.finish_join(self, peer, request, guest)
        else:
            guest_handlers.on_join(self, peer, request)
        return True

    def _is_stored(self, peer: guest_lane.GuestPeer) -> bool:
        """Whether ``peer``'s key is the one the lane keeps for its device id now."""
        stored = self.lane.peer(peer.id)
        return stored is not None and stored.sign_public == peer.sign_public

    def grant_changed(self, guest: guest_records.Guest, turn: guest_ledger.Turn) -> bool:
        """A queued or waiting turn cannot borrow a later grant for the same bot."""
        with self._lock:
            stop = self._stops.get(turn.id)
            original = stop.original if stop else None
        return original is not None and not guest.still_grants(original, turn.profile)

    def approval_origin(self, turn: guest_ledger.Turn) -> Optional[guest_records.Guest]:
        """The original grant of the worker still handling this exact run."""
        with self._lock:
            stop = self._stops.get(turn.id)
            if not stop or stop.asked.is_set() or not turn.run_id or stop.run_id != turn.run_id:
                return None
            return stop.original

    def approval_generation(self, turn_id: str, request_id: str) -> Optional[int]:
        """The run generation Hermes asked this approval in, None when it named none."""
        with self._lock:
            stop = self._stops.get(turn_id)
            return stop.generations.get(request_id) if stop else None

    def still_theirs(self, guest: guest_records.Guest, turn_id: str) -> bool:
        """Whether a turn may run on: its ledger row still running or waiting,
        and its guest still active. Read right before a turn's run is made and
        again once Hermes has made it, so a revoke (here or in another process)
        that came after the send's checks never leaves a run going. A record
        or ledger that can't be read is never a yes."""
        try:
            current = self.ledger.get(turn_id)
            record = self.records.get(guest.id)
        except Exception as exc:  # noqa: BLE001 - unreadable is never "still theirs"
            logger.warning("Guest turn's record or ledger unreadable (%s): it doesn't run on",
                           getattr(exc, "code", type(exc).__name__))
            return False
        return (current is not None and current.state in ("running", "waiting")
                and record is not None and record.still_grants(guest, current.profile))

    def _goes_on(self, turn: guest_ledger.Turn, devices: Optional[Collection[str]]) -> bool:
        """Whether removing ``devices`` leaves this turn running: one of the guest's other devices sent
        it, and this process runs it. That's one their record still has, so asking again stops a Watch
        whose removal was cut short too. One nobody here can name the sender of doesn't go on."""
        audience = self.live_audience(turn.id) if devices is not None else None
        if audience is None or audience.sender in devices or audience.sender not in {
                d.id for d in getattr(self.records.get(turn.guest_id), "devices", ())}:
            return False
        audience.drop(devices)
        return True

    def end_guest_turns(self, guest_id: str, timeout: float = END_TURNS_WAIT_S, *,
                        devices: Optional[Collection[str]] = None) -> None:
        """Stops every running or waiting turn of the guest's and waits for
        each to close: a turn this process runs through its Stop (it closes
        failed ``stopped``, its close sent), another's run through the API
        server. One still running after ``timeout``, or that no worker here
        runs, is ended ``lost`` in the ledger once Hermes says its run is
        stopping or not running (a worker that still has it lets it go at its
        next batch). One whose run Hermes didn't say that of stays running,
        held to the guest's rules by the hooks, and GuestRecordError
        ``run_still_going`` is raised, so the revoke or removal doesn't
        finish until it's asked again. With ``devices``, the ones being removed,
        a turn another of the guest's devices sent goes on (``_goes_on``)."""
        mine: set[str] = set()
        unstopped: set[str] = set()
        live = self.ledger.live_turns_of(guest_id)
        # What a restart cut off, while the record still says whose it is: later nobody could, and the chat would
        # stay held for the next guest.
        record = self.records.get(guest_id)
        settled = all([self._settle_lost_runs(profile, [guest_id]) for profile in dict.fromkeys(
            (*(record.bots if record else ()), *(turn.profile for turn in live)))])
        for turn in live:
            if self._goes_on(turn, devices):
                continue
            if self.stop_turn(turn.id):
                mine.add(turn.id)
                if self._stop_refused(turn.id):
                    self._let_go(turn.id)  # Hermes goes on with it: nothing more of it goes meanwhile
            elif turn.run_id and not self._stop_run(turn):
                unstopped.add(turn.id)
        if mine and not self._pool.wait_for(mine, timeout):
            logger.warning("A stopped guest turn didn't close in %.0f s", timeout)
        still: set[str] = set()
        for turn in self.ledger.live_turns_of(guest_id):
            if turn.id in unstopped or (turn.id in mine and turn.run_id and not self._stop_run(turn)):
                # Hermes didn't say the run stopped: its row stays live, so the hooks keep holding
                # it to the guest's rules, its worker (if any) sends nothing more, and the revoke
                # doesn't finish.
                still.add(turn.id)
                self._let_go(turn.id)
                continue
            if self._goes_on(turn, devices):
                continue
            self.ledger.end_lost(turn.id)
        unstopped = still
        if unstopped or not settled:
            raise guest_records.GuestRecordError(
                "run_still_going", "A guest's run didn't stop; try again in a minute")

    def _stop_refused(self, turn_id: str) -> bool:
        with self._lock:
            stop = self._stops.get(turn_id)
        return stop is not None and stop.refused

    def _let_go(self, turn_id: str) -> None:
        """Silences the worker running ``turn_id`` here, if any: nothing more of
        it is sent, and its end leaves the row to recovery."""
        with self._lock:
            stop = self._stops.get(turn_id)
        if stop is not None and stop.let_go is not None:
            stop.let_go()

    def _stop_run(self, turn: guest_ledger.Turn) -> bool:
        """Asks Hermes to stop the turn's run: True when it's stopping or not running."""
        try:
            home = self.profile_home(turn.profile)
            return guest_desk.stop_run(turn.id, home, turn.profile,
                                       lambda: guest_turns.api_endpoint(home, turn.profile), turn.run_id)
        except (*guest_turns.API_ERRORS, sqlite3.Error) as exc:
            logger.info("Guest run not stopped (%s)", getattr(exc, "code", type(exc).__name__))
            return False

    def _send_reply(self, guest: Optional[guest_records.Guest], peer: guest_lane.GuestPeer, body: dict,
                    *, cache_key: Optional[str] = None) -> None:
        """Keeps the reply for the request's redeliveries (not one that may
        pass), then sends it."""
        if guest is not None and (body.get("ok") or body.get("code") not in guest_handlers.TRANSIENT_CODES):
            try:
                self.ledger.remember_reply(guest.id, cache_key or body["req"], body)
            except _LEDGER_ERRORS as exc:
                logger.warning("Guest reply not kept (%s)", type(exc).__name__)
        self.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(body["req"]), body)

    def _seen(self, device_id: str) -> None:
        try:
            self.records.seen(device_id)
        except (guest_records.GuestRecordError, OSError) as exc:
            logger.info("Guest device's last seen not noted (%s)", getattr(exc, "code", type(exc).__name__))

    def live_audience(self, turn_id: str) -> Optional[_Audience]:
        """The devices a turn this process runs sends to, None for a turn it
        doesn't run. A Reconnect joins it (``guest_handlers.sync_turn``)."""
        with self._lock:
            return self._audiences.get(turn_id)

    def stop_turn(self, turn_id: str) -> bool:
        """A guest's Stop: stops a turn this process has queued or runs (its
        run now, or as soon as it starts). The turn then closes through its
        stream, failed with code ``stopped``. False for a turn it doesn't run."""
        with self._lock:
            stop = self._stops.get(turn_id)
        if stop is None:
            return False
        stop.asked.set()
        if stop.stop_run is not None:
            stop.refused = stop.stop_run() is False
        logger.info("A guest asked to stop their turn")
        return True

    def profile_home(self, profile: str) -> Path:
        return guest_chats._profile_home(self.home, profile)

    # --- Invites, and the owner's revokes ------------------------------------------

    def _has_work(self) -> bool:
        try:
            if self.records.has_any():
                return True
        except Exception:  # noqa: BLE001 - records that can't be read are never "nothing to do"
            return True
        try:
            return self.ledger.has_live_turns() or bool(self.ledger.open_calls())
        except Exception:  # noqa: BLE001 - a ledger that can't be read is never "nothing to do"
            return True

    def _invites_pruned(self, invite_ids: list[str]) -> None:
        """A records write dropped these invites as expired: their senders
        go from the mailbox, off the writer's thread."""
        self.run_chore("invites-pruned", lambda: self._forget_invite_senders(invite_ids))

    def sweep_invites_soon(self) -> None:
        """An invite was dropped before its time: its sender goes after the next read (what it left by then is
        still answered), not at the next hourly sweep."""
        self._sweep_soon = True

    def sweep_invite_senders(self) -> None:
        """Deletes every invite sender on the inbox whose invite isn't kept
        any more (expired unused, or dropped by another process's write).
        The senders are read before the invites, so an invite made between
        the two reads is among the invites. Best effort, logged by code."""
        try:
            senders = self.lane.invite_senders()
            kept = self.records.invite_ids()
        except Exception as exc:  # noqa: BLE001 - the next sweep tries again
            logger.info("Invite senders not swept (%s)", getattr(exc, "code", type(exc).__name__))
            return
        self._forget_invite_senders(sorted(senders - kept))

    def _forget_invite_senders(self, invite_ids: list[str]) -> None:
        gone = 0
        for invite_id in invite_ids:
            try:
                if self.lane.forget_invite_sender(invite_id):
                    gone += 1
            except Exception as exc:  # noqa: BLE001 - the others still go; the next sweep tries again
                logger.info("An expired invite's sender not deleted (%s)", getattr(exc, "code", type(exc).__name__))
        if gone:
            logger.info("Deleted %d expired invites' senders", gone)

    def take_requests(self) -> int:
        """Runs the revokes another process handed this loop (``ask_revoke``,
        the CLI's while the dashboard runs), each off the reading thread, so
        their turns stop here where they run. A request is claimed by
        renaming it, so the asker can tell taken from withdrawn
        (``withdraw_revoke``). Returns how many were taken; none without
        the lease."""
        if not self.holding():
            return 0
        directory = _requests_dir(self.root)
        try:
            names = sorted(path.name for path in directory.glob("revoke-*.json"))
        except OSError:
            return 0
        taken = 0
        for name in names:
            guest_id = name[len("revoke-"):-len(".json")]
            if not _GUEST_ID.fullmatch(guest_id):
                (directory / name).unlink(missing_ok=True)
                continue
            claimed = directory / f"revoke-{guest_id}.taken"
            try:
                os.replace(directory / name, claimed)
            except FileNotFoundError:
                continue  # withdrawn
            self._revoke_chore(guest_id, _delete_chats(claimed))
            taken += 1
        return taken

    def finish_revokes(self) -> None:
        """Finishes every revoke left half-done (a revoked record still here:
        a process stopped midway, or a sender wasn't deleted), each off the
        reading thread. One already running here is left to finish."""
        try:
            guests = [guest for guest in self.records.all() if not guest.active]
        except Exception as exc:  # noqa: BLE001 - the next lease tries again
            logger.warning("Guest records unreadable (%s): revokes left half-done wait",
                           getattr(exc, "code", type(exc).__name__))
            return
        busy = self._chores.alive()
        self._clear_stale_claims(busy)
        for guest in guests:
            if f"leave-{guest.id}" in busy or f"revoke-{guest.id}" in busy:
                continue
            claimed = _requests_dir(self.root) / f"revoke-{guest.id}.taken"
            # A claim left by a process that stopped: its asker is gone, so nobody reads an answer.
            self._revoke_chore(guest.id, _delete_chats(claimed) if claimed.exists() else False, answer=False)
        if guests:
            logger.info("Guest lane finishing %d revokes left half-done", len(guests))

    def _clear_stale_claims(self, busy: Any) -> None:
        """Removes the ``.taken`` claim of a guest no record names any more
        (its revoke finished, and the process that claimed it stopped before
        removing it)."""
        directory = _requests_dir(self.root)
        try:
            claims = list(directory.glob("revoke-*.taken"))
            known = {guest.id for guest in self.records.all()}
        except Exception:  # noqa: BLE001 - the next pass tries again
            return
        for path in claims:
            guest_id = path.name[len("revoke-"):-len(".taken")]
            if guest_id not in known and f"revoke-{guest_id}" not in busy:
                path.unlink(missing_ok=True)

    def _revoke_chore(self, guest_id: str, delete_chats: bool, *, answer: bool = True) -> None:
        def job() -> None:
            result: dict = {"ok": True}
            try:
                guest_handlers.revoke(self.root, guest_id, delete_chats=delete_chats, loop=self)
            except Exception as exc:  # noqa: BLE001 - the record stays revoked: the next lease finishes it
                code = getattr(exc, "code", None) or type(exc).__name__
                result = {"ok": False, "code": code if isinstance(code, str) else type(exc).__name__}
                logger.warning("A guest's revoke didn't finish (%s)", result["code"])
            if answer:
                _answer_revoke(self.root, guest_id, result)
            elif result["ok"]:
                (_requests_dir(self.root) / f"revoke-{guest_id}.taken").unlink(missing_ok=True)

        self.run_chore(f"revoke-{guest_id}", job)

    # --- Restarts ------------------------------------------------------------------

    def _recover(self, generation: Optional[int] = None) -> None:
        try:
            self.take_requests()
        except Exception as exc:  # noqa: BLE001 - the watcher tries again
            logger.warning("The guest lane couldn't take a revoke handed to it (%s)", type(exc).__name__)
        self.finish_revokes()
        self.run_chore("live-calls", self._recover_calls)
        try:
            orphans = self.ledger.orphaned(alive=self._pool.alive())
        except guest_ledger.LedgerReadError as exc:
            logger.warning("Guest ledger unreadable (%s): orphaned turns wait for the next pass", exc)
            return
        complete = self._settle_all_lost_runs()
        for turn in orphans:
            try:
                self._end_lost(turn)
            except Exception as exc:  # noqa: BLE001 - the next orphan still gets its end
                complete = False
                logger.warning("Guest turn not ended as lost (%s): tried again on the next pass", type(exc).__name__)
        with self._lock:
            if generation is None or self._lease_gen == generation:
                self._recovered = complete
        if orphans:
            logger.info("Guest lane ended %d turns a restart left running as lost", len(orphans))

    def _recover_calls(self) -> None:
        try:
            self.calls.recover()
        except Exception as exc:  # noqa: BLE001 - the next lease tries again
            logger.warning("Guests' Live calls left open weren't closed (%s)", type(exc).__name__)

    def _end_lost(self, turn: guest_ledger.Turn) -> None:
        if not self._settle_lost_runs(turn.profile, self._guest_ids(turn.guest_id), turn.chat_id) \
                or (turn.run_id and not self._stop_run(turn)):
            # Its run may still be going on Hermes': the row stays live, so the hooks keep the
            # guest's rules on it, and the next pass tries again.
            raise guest_turns.GuestTurnError("run_still_going")
        every: list[tuple[str, str, bool]] = []
        own: list[tuple[str, str, bool]] = []
        if any(state == "started" for _, _, state in turn.tools):
            chat = self.ledger.chat(turn.chat_id)
            try:
                endpoint = guest_turns.api_endpoint(self.profile_home(turn.profile), turn.profile)
                every, own = guest_turns.turn_tool_calls(*endpoint, turn.chat_id, since=turn.started_at,
                                                         prompt_sha=turn.prompt_sha)
            except (guest_turns.GuestTurnError, ValueError, OSError) as exc:
                logger.info("Guest turn's transcript unread (%s): its started tools stay unknown",
                            getattr(exc, "code", type(exc).__name__))
            if chat is None or chat.started_by == "owner":
                own = []  # an owner's chat can hold an owner turn overlapping this one: by name proves nothing
        for call_id, name in _saved_results(turn.tools, every, own):
            self.ledger.tool(turn.id, call_id, name, "done")
        # Its last_n, the n its guest.failed takes, comes after every batch kept, in the same write.
        self.ledger.end_lost(turn.id)

    def _settle_lost_runs(self, profile: str, guest_ids: Iterable[str], chat_id: Optional[str] = None) -> bool:
        """Gives up these guests' own messages that a gateway restart cut off,
        in one chat or all of the bot's: Hermes never runs one again, but holds
        every later message behind it until someone says so, and a guest has no
        Hermes to say it from. Their turn ends lost, with its Retry. The
        owner's own stays for the owner. False while one may still hold a chat."""
        guests = list(guest_ids)
        try:
            lost = guest_admissions.lost_runs(self.profile_home(profile), guests, chat_id)
        except (sqlite3.Error, OSError) as exc:
            logger.info("Guests' lost runs unread (%s)", type(exc).__name__)
            return False
        from . import gateway_chats

        done = True
        for session, runs in lost.items():
            if gateway_chats.session_api() is not None:
                done = gateway_chats.discard_lost(session, profile, runs) and done
            elif settle_on_gateway is not None:
                done = settle_on_gateway(session, profile, guests) and done
            else:
                done = False
        return done

    def _guest_ids(self, *also: str) -> list[str]:
        try:
            known = [guest.id for guest in self.records.all()]
        except (guest_records.GuestRecordError, OSError):
            known = []
        return list(dict.fromkeys((*also, *known)))

    def _settle_all_lost_runs(self) -> bool:
        """Every bot's: a gateway that restarted under a lane in another
        process (``hermes dashboard``) left no orphaned turn to find them by."""
        try:
            guests = self.records.all()
        except (guest_records.GuestRecordError, OSError):
            return False
        ids = [guest.id for guest in guests]
        return all([self._settle_lost_runs(profile, ids)
                    for profile in dict.fromkeys(bot for guest in guests for bot in guest.bots)])

    # --- Turns ---------------------------------------------------------------------

    def start_turn(self, guest: guest_records.Guest, peer: guest_lane.GuestPeer, turn: guest_ledger.Turn,
                   endpoint: tuple[str, str], text: Any) -> None:
        """Queues a turn the ledger has just begun, with the message it sends
        (``guest_handlers.framed_message``). Without the lease it starts
        nothing: the turn stays running in the ledger, and the next holder's
        recovery ends it lost with no tools."""
        if not self.holding():
            logger.info("Guest turn not started: the lane stopped reading")
            return
        audience = _Audience(peer)
        stop = _Stop()
        stop.original = guest
        with self._lock:
            self._audiences[turn.id] = audience
            self._stops[turn.id] = stop
        self._pool.submit(turn.id, lambda: self._serve_turn(guest, peer, turn, endpoint, text, audience, stop))

    def _chat_state(self, turn: guest_ledger.Turn) -> Optional[str]:
        """What the turn's message would wait behind (``guest_admissions.waiting``), or ``unread``."""
        try:
            return guest_admissions.waiting(self.profile_home(turn.profile), turn.chat_id)
        except (sqlite3.Error, OSError) as exc:
            logger.info("Guest turn's chat queue unread (%s)", type(exc).__name__)
            return "unread"

    def _wait_for_chat(self, turn: guest_ledger.Turn, stop: _Stop, still_granted: Callable[[], bool]) -> bool:
        """Holds a guest's message until nothing runs or waits in its chat, up
        to ``QUEUE_WAIT_S``: Hermes' API server reads the history as a message
        arrives, so one given to it during the owner's turn shows the model the
        owner's request still unanswered, and it may be carried out again in
        the guest's turn. It gives its place in the pool up meanwhile, and
        looks once more when it has it back. False when the chat stayed busy,
        the guest stopped it or lost their access, or the lease went: nothing
        was sent. A Hermes with no queue to read takes the message at once, as
        before. Two guests' messages never wait on one chat: the second is
        refused ``busy`` as it arrives (``guest_handlers.on_send``)."""
        began = time.monotonic()
        kind, since, settle_at, said = "", began, began, set()
        while True:
            state = self._chat_state(turn)
            if not state:
                return True
            with self._pool.idle():
                while state:
                    now = time.monotonic()
                    if state not in said:
                        said.add(state)
                        logger.info("A guest's message waits: %s", WAITS_FOR.get(state, state))
                    if state != kind:
                        kind, since = state, now
                    if state == "lost" and now >= settle_at:
                        self._settle_lost_runs(turn.profile, self._guest_ids(turn.guest_id), turn.chat_id)
                        settle_at = time.monotonic() + SETTLE_RETRY_S
                    if stop.asked.is_set() or not self.holding() or not still_granted():
                        return False
                    if now - began >= QUEUE_WAIT_S or (state != "running" and now - since >= LOST_WAIT_S):
                        return False
                    stop.asked.wait(QUEUE_POLL_S)
                    state = self._chat_state(turn)

    def _serve_turn(self, guest: guest_records.Guest, peer: guest_lane.GuestPeer, turn: guest_ledger.Turn,
                    endpoint: tuple[str, str], message: Any, audience: Optional[_Audience] = None,
                    stop: Optional[_Stop] = None) -> None:
        audience = audience or _Audience(peer)
        stop = stop or _Stop()
        try:
            self._serve(guest, turn, endpoint, message, audience, stop)
        finally:
            self.calls.turn_ended(turn.id)
            with self._lock:
                if self._audiences.get(turn.id) is audience:
                    del self._audiences[turn.id]
                if self._stops.get(turn.id) is stop:
                    del self._stops[turn.id]

    def _serve(self, guest: guest_records.Guest, turn: guest_ledger.Turn, endpoint: tuple[str, str],
               message: Any, audience: _Audience, stop: Optional[_Stop] = None) -> None:
        stop = stop or _Stop()
        home = self.profile_home(turn.profile)
        ledger = self.ledger
        outcome: dict = {}
        refusal: dict = {"code": None}
        ended = threading.Event()
        gone = threading.Event()  # the turn isn't this worker's any more
        end_lock = threading.Lock()
        run: dict = {"id": None}

        def end(last_n: int) -> Optional[bool]:
            """Ends the ledger's turn: False when it had already ended (another
            holder's recovery) or isn't this worker's any more, None when the
            ledger couldn't say."""
            with end_lock:
                if ended.is_set():
                    return None
                ended.set()
            if gone.is_set():
                # Not this worker's to close: if nobody has ended it yet, it
                # ends lost, as the next holder's recovery would end it.
                try:
                    current = ledger.get(turn.id)
                    if current is not None and current.state in ("running", "waiting"):
                        self._end_lost(current)
                except Exception as exc:  # noqa: BLE001 - the next pass's recovery ends it then
                    self._recovered = False
                    logger.warning("Guest turn not ended as lost (%s)", type(exc).__name__)
                return False
            if refusal["code"] is not None:
                state, fields = "failed", {"failure": refusal["code"]}
            else:
                state = outcome["state"]
                fields = {"text": outcome.get("text"), "failure": outcome.get("failure"), "usage": outcome.get("usage"),
                          "extras": outcome.get("extras")}
            try:
                return ledger.end(turn.id, state, last_n=last_n, **fields)
            except _LEDGER_ERRORS as exc:
                logger.warning("Guest turn's end not recorded (%s)", type(exc).__name__)
                return None

        def on_close(kind: str, bodies: list) -> bool:
            before = _read_tools() if kind == guest_protocol.FAILED else None
            with audience.lock:  # a Reconnect sees the turn running and joins, or sees it ended
                if kind == guest_protocol.DONE and bodies:
                    # Keep exactly the extras the close actually carried (a fallback drops oversized ones),
                    # so Recover counts the same parts the guest got.
                    sent = {key: bodies[-1][key] for key in ("files", "cards") if bodies[-1].get(key)}
                    outcome["extras"] = sent
                ended_here = end(bodies[-1]["n"])
            if ended_here is False:
                logger.info("Guest turn had already ended elsewhere: its close isn't sent")
                return False
            if kind == guest_protocol.FAILED:
                # A call left started is unknown, named as Recover names it: the ended turn's
                # tools (frozen at its end), else as read just before.
                after = _read_tools()
                tools = after if after is not None else before
                if tools:
                    bodies[-1].update(guest_protocol.failed_body(turn.id, bodies[-1]["n"], bodies[-1]["code"],
                                                                 tools=tools))
            return True

        def _read_tools() -> Optional[list]:
            """The turn's tools for a failed close (guest_handlers.failed_tools); [] when none was
            left started, None when the ledger can't say."""
            try:
                current = ledger.get(turn.id)
            except Exception as exc:  # noqa: BLE001 - the close still goes
                logger.info("Guest turn's tools unread for its close (%s)", type(exc).__name__)
                return None
            return (guest_handlers.failed_tools(current) or []) if current is not None else None

        sessions: set[str] = {turn.chat_id}

        def stop_the_run() -> Optional[bool]:
            """None with no run yet, else whether Hermes took the stop."""
            if run["id"] is None:
                return None
            try:
                return guest_desk.stop_run(turn.id, home, turn.profile, lambda: endpoint, run["id"])
            except Exception as exc:  # noqa: BLE001 - the turn fails either way
                logger.warning("Guest run's stop failed (%s)", type(exc).__name__)
                return False

        def let_go() -> None:
            """The turn isn't this worker's any more (another holder ended it,
            or this loop lost the lease): its run stops, and nothing more of
            it is sent or kept here, so no batch can take an n its Recover
            close has."""
            with end_lock:
                if gone.is_set():
                    return
                gone.set()
                refusal["code"] = refusal["code"] or "lost"
            logger.info("Guest turn isn't this worker's any more: its run is stopped")
            stop_the_run()

        def still_granted() -> bool:
            # The final send follows ledger.end, so checking for a running
            # ledger row here would discard every legitimate close.
            if gone.is_set():
                return False
            try:
                current = self.records.get(guest.id)
                if current and current.still_grants(guest, turn.profile):
                    return True
            except (guest_records.GuestRecordError, OSError):
                logger.warning("Guest access could not be rechecked; stopping the turn")
            let_go()
            return False

        def on_batch(turn_id: str, n: int, kind: str, body: dict) -> None:
            if not still_granted() or not self.holding():
                let_go()
                raise guest_stream.HookRefused("lost")
            try:
                with audience.lock:  # a Reconnect reads this batch from the ledger, or gets it live
                    kept = ledger.batch(turn_id, n, kind, body)
            except Exception as exc:  # noqa: BLE001 - a batch that isn't kept never goes
                logger.warning("Guest turn's batch not kept (%s): its run is stopped", type(exc).__name__)
                refusal["code"] = "ledger_unavailable"
                stop_the_run()
                raise guest_stream.HookRefused("ledger_unavailable") from None
            if not kept:  # the turn ended under it: lost, by another holder
                let_go()
                raise guest_stream.HookRefused("lost")

        def send(kind: str, message_id: str, body: dict) -> None:
            # Revoke/Leave intentionally sends the stopped receipt before revoked.
            stopped = kind == guest_protocol.FAILED and stop.asked.is_set() and outcome.get("failure") == "stopped"
            if gone.is_set() or (not stopped and not still_granted()):
                return
            first, *others = audience.peers()
            self.lane.send(first, kind, message_id, body)  # its failures are the pump's, retried with the id
            for other in others:
                try:
                    self.lane.send(other, kind, message_id, body)
                except Exception as exc:  # noqa: BLE001 - a reconnected device that misses one syncs again
                    logger.info("A guest's other device missed a turn's envelope (%s)",
                                getattr(exc, "code", type(exc).__name__))

        pump = guest_stream.StreamPump(turn.id, send, interval_s=BATCH_INTERVAL_S, on_batch=on_batch,
                                       on_close=on_close, on_idle=lambda: stop.asked.is_set() or still_granted())
        self.live[turn.id] = pump

        def on_item(item: dict) -> None:
            if gone.is_set():
                raise guest_turns.GuestTurnError("lost")  # ends the stream: nothing more of it goes
            pump.feed(item)

        def on_approval(data: dict) -> None:
            """An approval in the guest's turn goes to the guest, never the
            owner: answered at once when the guest always allows every
            pattern it's for on this bot, else put to them as a prompt."""
            if not still_granted():
                raise guest_turns.GuestTurnError("lost")
            request_id = data.get("request_id")
            if not isinstance(request_id, str) or not guest_protocol.PROMPT_ID.match(request_id):
                logger.warning("Guest turn's approval has no usable request id: it waits for Hermes' timeout")
                return
            patterns = _approval_patterns(data)
            run_id = run["id"]
            if not run_id or data.get("run_id") != run_id or not self.holding() or stop.asked.is_set():
                let_go()
                raise guest_turns.GuestTurnError("lost")
            generation = data.get("execution_generation")
            if type(generation) is int:
                stop.generations[request_id] = generation
            # A grant answers only an approval Hermes itself offers Always for: never broader than Hermes.
            if (run_id is not None and _offers_always(data)
                    and ledger.is_allowed(guest.id, turn.profile, patterns)):
                try:
                    guest_desk.send_answer(turn.id, home, endpoint, run_id, "once", request_id,
                                           stop.generations.get(request_id))
                except guest_turns.GuestTurnError as exc:
                    logger.info("Guest's Always allow not answered (%s): the guest is asked", exc.code)
                    if exc.code == "prompt_closed":
                        return
                else:
                    logger.info("Guest turn's approval answered by the guest's Always allow")
                    pump.feed({"t": "tool", "name": "approval", "state": "completed"})
                    return
            choices = _guest_choices(data, patterns)
            ledger.open_prompt(turn.id, request_id, "approval", patterns, choices)
            ledger.waiting(turn.id)
            self.calls.asked(turn.id)
            pump.prompt(request_id, "approval", _approval_text(data), choices,
                        after=lambda: guest_handlers.push_close(self, guest.id, turn, "approval.needed", ""))
            logger.info("Guest turn waits on its guest's answer to an approval")

        def on_event(name: str, data: dict) -> None:
            if refusal["code"] is not None:
                raise guest_turns.GuestTurnError(refusal["code"])
            try:
                session_id = data.get("session_id")
                if (isinstance(session_id, str) and 0 < len(session_id) <= _MAX_SESSION_ID
                        and session_id not in sessions):
                    # Hermes moved the turn to a new session (a compression): the hooks find it there too.
                    ledger.add_session(turn.id, session_id)
                    sessions.add(session_id)
                if name == "run.started":
                    run_id = data.get("run_id")
                    if isinstance(run_id, str) and run_id and run["id"] is None:
                        run["id"] = run_id
                        ledger.set_run(turn.id, run_id)
                        stop.run_id = run_id
                        if stop.asked.is_set():  # a Stop that came before the run started
                            if stop_the_run() is False:
                                # Hermes refused it: as a refused stop_turn, nothing more of it goes.
                                stop.refused = True
                                let_go()
                                raise guest_turns.GuestTurnError("lost")
                        elif not self.still_theirs(guest, turn.id):
                            # Ended or revoked while Hermes made the run (a revoke in another process).
                            let_go()
                            raise guest_turns.GuestTurnError("lost")
                elif name in _TOOL_STATES:
                    tool = data.get("tool_name")
                    if isinstance(tool, str) and tool:
                        call_id = data.get("tool_call_id")
                        ledger.tool(turn.id, call_id if isinstance(call_id, str) and call_id else None, tool,
                                    _TOOL_STATES[name])
                elif name == "approval.request":
                    on_approval(data)
            except _LEDGER_ERRORS as exc:
                logger.warning("Guest turn's ledger write failed (%s): its run is stopped", type(exc).__name__)
                stop_the_run()
                raise guest_turns.GuestTurnError("ledger_unavailable") from None
            if not self.holding():
                let_go()
                raise guest_turns.GuestTurnError("lost")

        stop.stop_run = stop_the_run
        stop.let_go = let_go
        if stop.asked.is_set():
            stop_the_run()
        author = {"id": guest.id, "name": guest.name, "kind": "guest"}
        try:
            if not stop.asked.is_set() and not self.still_theirs(guest, turn.id):
                # Revoked (or ended by a revoke) after the send's checks: Hermes never hears of it,
                # nothing more of it goes, and a row still running ends lost.
                logger.info("Guest turn not started: its guest was revoked or it had ended")
                let_go()
                result = guest_turns.TurnResult(text="", failed="lost")
            elif stop.asked.is_set():
                # Stopped while queued: Hermes never hears of it, and it closes failed stopped.
                logger.info("Guest turn stopped before it started: no run made")
                result = guest_turns.TurnResult(text="", failed="stopped")
            else:
                try:
                    if callable(message):
                        # A voice message without words: transcribed here, then its digest kept for Recover.
                        message = message()
                        try:
                            ledger.set_prompt_sha(turn.id, guest_turns.prompt_digest(message))
                        except _LEDGER_ERRORS as exc:
                            logger.info("A guest turn's message digest not kept (%s)", type(exc).__name__)
                    clear = self._wait_for_chat(turn, stop, still_granted)
                    if not self.holding():
                        let_go()  # stopped, or another holder's now: neither sent nor closed here
                    if not still_granted():  # transcription or the wait may have outlasted the grant
                        raise guest_turns.GuestTurnError("lost")
                    if clear:
                        result = guest_desk.run_turn(turn, home, endpoint, message, author=author, on_item=on_item,
                                                     on_event=on_event)
                    else:
                        result = guest_turns.TurnResult(text="", failed="busy")
                except Exception as exc:  # noqa: BLE001 - the guest still hears the turn end
                    logger.warning("Guest turn's run raised (%s)", type(exc).__name__)
                    result = guest_turns.TurnResult(text="", failed="turn_failed")
            if not (result.failed and stop.asked.is_set()) and not still_granted():
                result.failed = "lost"
            if result.failed and stop.asked.is_set() and refusal["code"] is None:
                result.failed = "stopped"  # the guest's Stop: Hermes cancelled the run
            if result.failed in _CLIENT_FAILURES:
                stop_the_run()  # this side stopped listening: the run may still be going on Hermes'
                with self._lock:
                    self._recovered = False  # its gateway may have gone: look for what that cut off
            if result.failed:
                outcome.update(state="failed", failure=result.failed)
                pump.fail(result.failed)
            else:
                # What the guest reads: the reply without its file tags, with an offer for each file and its cards.
                text, extras = guest_handlers.close_of(self, guest, turn, result)
                outcome.update(state="done", text=text, usage=result.usage, extras=extras)
                pump.finish(text, result.usage, parts=True, files=extras.get("files", ()), cards=extras.get("cards"))
            if not pump.join(CLOSE_GRACE_S):
                logger.warning("Guest turn's close still sending after %.0f s", CLOSE_GRACE_S)
            if not ended.is_set():
                # The pump gave up before the close: the ledger ends with the n the close would have taken.
                next_n = pump.next_n
                if outcome["state"] == "done":
                    next_n += len(guest_protocol.done_parts(turn.id, 0, outcome["text"], result.usage,
                                                            outcome["extras"].get("files", ()),
                                                            outcome["extras"].get("cards"))) - 1
                end(next_n)
            if not gone.is_set() and refusal["code"] is None:
                # After the close went over the lane, from a worker of its own: a push never holds a close.
                if outcome.get("state") == "done":
                    guest_handlers.push_close(self, guest.id, turn, "response.ready", outcome.get("text") or "")
                elif outcome.get("failure") not in ("stopped", "lost", None):
                    guest_handlers.push_close(self, guest.id, turn, "turn.failed", "")
        finally:
            self.live.pop(turn.id, None)


_MAX_SESSION_ID = 256
# The longest approval text a guest.prompt carries (Hermes' description, already redacted).
MAX_PROMPT_TEXT = 2000


def _approval_patterns(data: dict) -> list[str]:
    """What an Always allow of this approval keeps, and what a later one must
    match: every pattern Hermes flagged, or with none its redacted command."""
    keys = data.get("pattern_keys")
    patterns = [k for k in keys if isinstance(k, str) and k] if isinstance(keys, list) else []
    if not patterns and isinstance(data.get("pattern_key"), str) and data["pattern_key"]:
        patterns = [data["pattern_key"]]
    if not patterns and isinstance(data.get("command"), str) and data["command"]:
        patterns = [data["command"]]
    return list(dict.fromkeys(patterns))


def _offers_always(data: dict) -> bool:
    """Whether Hermes offers Always for this approval (its ``choices`` name
    ``always``). Without it (a one-shot or smart-denied approval, or one with
    ``allow_permanent`` off, such as a memory-write consent) Hermes allows no
    lasting grant, so the guest gets none either. Missing choices offer none."""
    offered = data.get("choices")
    return isinstance(offered, list) and "always" in offered


def _guest_choices(data: dict, patterns: list[str]) -> list[str]:
    """Allow once, Always allow and Deny; without Always allow when Hermes
    doesn't offer always or there's nothing to keep."""
    return ["once", "always", "deny"] if _offers_always(data) and patterns else ["once", "deny"]


def _approval_text(data: dict) -> str:
    for key in ("description", "command"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value[:MAX_PROMPT_TEXT]
    return ""


def _saved_results(tools: tuple[tuple[str, str, str], ...], every: list[tuple[str, str, bool]],
                   own: list[tuple[str, str, bool]]) -> list[tuple[str, str]]:
    """The ledger's started calls whose result the transcript provably holds.
    A call Hermes gave an id is matched by that id in ``every`` (the
    transcript since the turn began) and nothing else. A call with none (the
    stream gives v1.0.4's tool events no id; the ledger keys it by its index)
    is the k-th call of that tool's name in ``own``, the turn's own calls,
    which the caller leaves empty where they can't be told apart."""
    by_id = {call_id: saved for call_id, _, saved in every}
    by_name: dict[str, list[bool]] = collections.defaultdict(list)
    for _, name, saved in own:
        by_name[name].append(saved)
    counted: dict[str, int] = collections.defaultdict(int)
    upgraded = []
    for index, (call_id, name, state) in enumerate(tools):
        k = counted[name]
        counted[name] += 1
        if state != "started":
            continue
        if call_id is not None and call_id != str(index):
            saved = by_id.get(call_id, False)
        else:
            saved = k < len(by_name[name]) and by_name[name][k]
        if saved:
            upgraded.append((call_id, name))
    return upgraded


_loops: dict[str, GuestLoop] = {}
_loops_lock = threading.Lock()


def start(root: Any, home: Any) -> GuestLoop:
    """This process's guest loop for the installation at ``root``, started."""
    key = str(Path(root))
    with _loops_lock:
        loop = _loops.get(key)
        if loop is None:
            loop = _loops[key] = GuestLoop(root, home=home)
    return loop.start()


# --- Revokes handed to the loop by another process -----------------------------------
#
# The CLI can't call the dashboard's routes (they need the dashboard's session
# token), so a revoke made while the dashboard holds the lease is handed to its
# loop as a file: ``conduit-guests/requests/revoke-{id}.json`` (owner only),
# renamed ``.taken`` when the loop claims it, and answered in ``.answer``.


def _requests_dir(root: Any) -> Path:
    return Path(root) / guest_lane.DIRECTORY / REQUESTS


def _delete_chats(path: Path) -> bool:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("delete_chats") is True
    except (OSError, ValueError, AttributeError):
        return False


def _write_private(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(temporary, path)


def _answer_revoke(root: Any, guest_id: str, answer: dict) -> None:
    directory = _requests_dir(root)
    claimed = directory / f"revoke-{guest_id}.taken"
    if not claimed.exists():
        return  # nobody handed this one over: nobody waits for its answer
    try:
        _write_private(directory / f"revoke-{guest_id}.answer", answer)
    except OSError as exc:
        logger.info("A handed-over revoke's answer not written (%s)", type(exc).__name__)
    claimed.unlink(missing_ok=True)


def lease_held(root: Any) -> bool:
    """Whether a guest loop (the dashboard's) holds the lane's lease now."""
    path = Path(root) / guest_lane.DIRECTORY / LEASE_NAME
    if not path.exists():
        return False
    with open(path, "a+b") as handle:
        if room_links._try_lock(handle):
            room_links._unlock(handle)
            return False
        return True


def ask_revoke(root: Any, guest_id: str, *, delete_chats: bool) -> None:
    """Hands a revoke to the loop holding the lease; it runs it within
    ``REQUEST_POLL_S`` and answers (``revoke_answer``)."""
    if not _GUEST_ID.fullmatch(guest_id):
        raise ValueError("not a guest id")
    directory = _requests_dir(root)
    (directory / f"revoke-{guest_id}.answer").unlink(missing_ok=True)
    _write_private(directory / f"revoke-{guest_id}.json", {"delete_chats": bool(delete_chats)})


def revoke_asked(root: Any, guest_id: Optional[str] = None) -> bool:
    """Whether a handed-over revoke (this guest's, or any) waits to be taken."""
    directory = _requests_dir(root)
    if guest_id is not None:
        return (directory / f"revoke-{guest_id}.json").exists()
    return any(directory.glob("revoke-*.json")) if directory.is_dir() else False


def withdraw_revoke(root: Any, guest_id: str) -> bool:
    """Takes back a handed-over revoke the loop hasn't taken: True when it
    was withdrawn, False when the loop has it (or there was none)."""
    try:
        (_requests_dir(root) / f"revoke-{guest_id}.json").unlink()
    except FileNotFoundError:
        return False
    return True


def revoke_answer(root: Any, guest_id: str) -> Optional[dict]:
    """The loop's answer to a handed-over revoke (``{ok, code?}``), read
    once; None while it hasn't answered."""
    path = _requests_dir(root) / f"revoke-{guest_id}.answer"
    try:
        answer = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        answer = {"ok": False, "code": "unreadable"}
    path.unlink(missing_ok=True)
    return answer if isinstance(answer, dict) else {"ok": False, "code": "unreadable"}
