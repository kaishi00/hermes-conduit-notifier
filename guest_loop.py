"""The guest lane's serving loop: the lease, dispatch, dedupe and turns (guest access, stage 2).

One loop per installation reads the guest inbox: whichever process holds
``conduit-guests/loop.lock`` (an ``fcntl`` lock taken without waiting, as
``room_links.LinkLoop.lease`` takes the Links'). Without it the loop reads
nothing. ``start`` runs it in a daemon thread; tests call ``poll_once``.

When it first holds the lease it ends every turn the ledger says is running or
waiting and no thread here owns (a process or Hermes that went away mid-turn)
as ``lost``. A lost turn's tools are what the ledger recorded as they started
and ended: ``done`` and ``failed`` stand, and a call that started and never
ended is reported ``unknown``, since its action may have happened before its
result was saved. The transcript only upgrades such a call to ``done`` when it
holds that call's result; it never downgrades one. Nothing re-runs a turn.

Each envelope is handled in this order:

1. Its kind has a handler (``guest_handlers.HANDLERS``) and its body parses
   (``guest_protocol.parse_request``); anything else is dropped.
2. The guest's record: a device no active guest owns gets ``guest.revoked``
   and nothing else, even for a request answered before.
3. The reply cache (``Ledger.reply``, per guest and ``req``): a request
   answered before gets the same ``guest.reply`` again, and nothing else runs.
4. The handler. A record or ledger that can't be read refuses the request
   ``unavailable`` with nothing read from Hermes.

A send's turn runs on a worker thread, at most ``MAX_CONCURRENT_TURNS`` at once
across all guests; the rest wait in order. The ledger records the run and each
tool before the tool's item goes to the guest. When a tool can't be recorded
the run is stopped and the turn fails ``ledger_unavailable``: an action with no
record would leave an outcome nobody could report. The turn is ended in the
ledger before its close goes out, so Recover has what the guest gets.

Only codes, sizes and timings are logged.
"""

from __future__ import annotations

import collections
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import (guest_chats, guest_handlers, guest_lane, guest_ledger, guest_protocol, guest_records,
               guest_stream, guest_turns, room_envelope, room_links, room_mailbox)

logger = logging.getLogger(__name__)

LEASE_NAME = "loop.lock"
MAX_CONCURRENT_TURNS = 4
BATCH_INTERVAL_S = 0.25
# How long a finished turn waits for its pump to send the close before the ledger is ended without it.
CLOSE_GRACE_S = 300.0
IDLE_S = 2
MAX_BACKOFF_S = 300
_TOOL_STATES = {"tool.started": "started", "tool.completed": "done", "tool.failed": "failed"}
_LEDGER_ERRORS = (sqlite3.Error, guest_ledger.LedgerReadError)


class _TurnPool:
    """Runs jobs on threads, at most ``limit`` at once, the rest in order."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._cond = threading.Condition()
        self._queue: collections.deque = collections.deque()
        self._running = 0
        self._ids: set[str] = set()

    def submit(self, turn_id: str, job: Callable[[], None]) -> None:
        with self._cond:
            self._ids.add(turn_id)
            self._queue.append((turn_id, job))
            self._spawn()

    def alive(self) -> set[str]:
        with self._cond:
            return set(self._ids)

    def wait_idle(self, timeout: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: not self._ids, timeout=timeout)

    def _spawn(self) -> None:
        while self._running < self._limit and self._queue:
            turn_id, job = self._queue.popleft()
            self._running += 1
            threading.Thread(target=self._work, args=(turn_id, job), name="conduit-guest-turn",
                             daemon=True).start()

    def _work(self, turn_id: str, job: Callable[[], None]) -> None:
        try:
            job()
        except Exception as exc:  # noqa: BLE001 - one turn's slip never stops the others
            logger.warning("Guest turn ended on an error (%s)", type(exc).__name__)
        finally:
            with self._cond:
                self._running -= 1
                self._ids.discard(turn_id)
                self._spawn()
                self._cond.notify_all()


def _profile_names(root: Path) -> set[str]:
    names = {"default"}
    try:
        names.update(p.name for p in (root / "profiles").iterdir() if p.is_dir())
    except OSError:
        pass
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
            self.root, profile_names=profile_names or (lambda: _profile_names(self.root)), clock=clock)
        self.ledger = ledger if ledger is not None else guest_ledger.Ledger(self.root, clock=clock)
        # The pumps of the turns this process is running, by turn id (Task 7's Reconnect).
        self.live: dict[str, guest_stream.StreamPump] = {}
        self._pool = _TurnPool(max_turns)
        self._lock = threading.Lock()
        self._lease: Any = None
        self._recovered = False
        self._stopped = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # --- The lease and the thread ------------------------------------------------

    def lease(self) -> bool:
        """Takes the lane's lease, or keeps it: False while another loop, in
        this process or another, has it."""
        with self._lock:
            if self._lease is not None:
                return True
            directory = self.root / guest_lane.DIRECTORY
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = open(directory / LEASE_NAME, "a+b")
            if not room_links._try_lock(handle):
                handle.close()
                return False
            self._lease = handle
            self._recovered = False
            return True

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stopped.is_set()

    def start(self) -> "GuestLoop":
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._stopped.clear()
                self._thread = threading.Thread(target=self._run, name="conduit-guest-loop", daemon=True)
                self._thread.start()
        return self

    def stop(self) -> None:
        """Stops reading and lets the lease go. Turns already running finish."""
        self._stopped.set()
        with self._lock:
            if self._lease is not None:
                room_links._unlock(self._lease)
                self._lease.close()
                self._lease = None

    def wait_idle(self, timeout: float) -> bool:
        """Waits for every turn this loop runs to end and its close to go. For tests."""
        return self._pool.wait_idle(timeout)

    def _run(self) -> None:
        backoff = 0
        while not self._stopped.is_set():
            try:
                if not self.lease():
                    self._stopped.wait(IDLE_S)
                    continue
                self.poll_once(wait=room_mailbox.MAX_WAIT_S)
                backoff = 0
            except Exception as exc:  # noqa: BLE001 - the loop outlives any one pass
                backoff = min(MAX_BACKOFF_S, max(5, backoff * 2))
                logger.warning("The guest lane couldn't finish reading its inbox (%s); trying again in %d s",
                               getattr(exc, "code", type(exc).__name__), backoff)
                self._stopped.wait(backoff)

    # --- One pass ----------------------------------------------------------------

    def poll_once(self, wait: int = 0) -> int:
        """One read of the inbox, each envelope handled in order. Returns how
        many were handled (dropped ones aren't counted); 0 without the lease."""
        if not self.lease():
            return 0
        if not self._recovered:
            self._recover()
        handled = 0
        for peer, opened in self.lane.read_once(wait):
            try:
                if self._handle(peer, opened):
                    handled += 1
            except Exception as exc:  # noqa: BLE001 - one envelope never stops the rest
                logger.warning("The guest lane couldn't answer a %s (%s)", opened.header.kind,
                               getattr(exc, "code", type(exc).__name__))
        return handled

    def _handle(self, peer: guest_lane.GuestPeer, opened: room_envelope.Opened) -> bool:
        kind = opened.header.kind
        handler = guest_handlers.HANDLERS.get(kind)
        if handler is None:
            logger.info("The guest lane dropped a %s: nothing here answers it", kind)
            return False
        try:
            request = guest_protocol.parse_request(kind, opened.body)
        except room_envelope.EnvelopeError as exc:
            logger.info("The guest lane dropped a %s that didn't parse (%s)", kind, exc.code)
            return False
        try:
            guest = self.records.by_device(peer.id)
        except guest_records.GuestRecordError as exc:
            logger.warning("Guest records unreadable (%s): a %s refused", exc.code, kind)
            self._send_reply(None, peer, guest_handlers.refused(request, "unavailable"))
            return True
        if guest is None or not guest.active:
            self.lane.send(peer, guest_protocol.REVOKED, f"v.{request['req']}", guest_protocol.revoked_body())
            return True
        self._seen(peer.id)
        try:
            cached = self.ledger.reply(guest.id, request["req"])
        except guest_ledger.LedgerReadError as exc:
            logger.warning("Guest ledger unreadable (%s): a %s refused", exc, kind)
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
        if reply is not None:
            self._send_reply(guest, peer, reply)
        return True

    def _send_reply(self, guest: Optional[guest_records.Guest], peer: guest_lane.GuestPeer, body: dict) -> None:
        """Keeps the reply for the request's redeliveries (not one that may
        pass), then sends it."""
        if guest is not None and (body.get("ok") or body.get("code") not in guest_handlers.TRANSIENT_CODES):
            try:
                self.ledger.remember_reply(guest.id, body["req"], body)
            except _LEDGER_ERRORS as exc:
                logger.warning("Guest reply not kept (%s)", type(exc).__name__)
        self.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(body["req"]), body)

    def _seen(self, device_id: str) -> None:
        try:
            self.records.seen(device_id)
        except (guest_records.GuestRecordError, OSError) as exc:
            logger.info("Guest device's last seen not noted (%s)", getattr(exc, "code", type(exc).__name__))

    def profile_home(self, profile: str) -> Path:
        return guest_chats._profile_home(self.home, profile)

    # --- Restarts ------------------------------------------------------------------

    def _recover(self) -> None:
        try:
            orphans = self.ledger.orphaned(alive=self._pool.alive())
        except guest_ledger.LedgerReadError as exc:
            logger.warning("Guest ledger unreadable (%s): orphaned turns wait for the next pass", exc)
            return
        for turn in orphans:
            try:
                self._end_lost(turn)
            except Exception as exc:  # noqa: BLE001 - the next orphan still gets its end
                logger.warning("Guest turn not ended as lost (%s)", type(exc).__name__)
        self._recovered = True
        if orphans:
            logger.info("Guest lane ended %d turns a restart left running as lost", len(orphans))

    def _end_lost(self, turn: guest_ledger.Turn) -> None:
        calls: list[tuple[str, str, bool]] = []
        if any(state == "started" for _, _, state in turn.tools):
            try:
                endpoint = guest_turns.api_endpoint(self.profile_home(turn.profile), turn.profile)
                calls = guest_turns.tool_calls_since(*endpoint, turn.chat_id, since=turn.started_at)
            except (guest_turns.GuestTurnError, ValueError, OSError) as exc:
                logger.info("Guest turn's transcript unread (%s): its started tools stay unknown",
                            getattr(exc, "code", type(exc).__name__))
        for call_id, name in _saved_results(turn.tools, calls):
            self.ledger.tool(turn.id, call_id, name, "done")
        batches = self.ledger.batches_after(turn.id, -1)
        # A lost turn's last_n is the n its guest.failed takes, after every batch kept.
        last_n = batches[-1][0] + 1 if batches else turn.last_n
        self.ledger.end(turn.id, "lost", last_n=last_n)

    # --- Turns ---------------------------------------------------------------------

    def start_turn(self, guest: guest_records.Guest, peer: guest_lane.GuestPeer, turn: guest_ledger.Turn,
                   endpoint: tuple[str, str], text: str) -> None:
        """Queues a turn the ledger has just begun."""
        self._pool.submit(turn.id, lambda: self._serve_turn(guest, peer, turn, endpoint, text))

    def _serve_turn(self, guest: guest_records.Guest, peer: guest_lane.GuestPeer, turn: guest_ledger.Turn,
                    endpoint: tuple[str, str], text: str) -> None:
        api_url, api_key = endpoint
        ledger = self.ledger
        outcome: dict = {}
        ended = threading.Event()
        end_lock = threading.Lock()

        def end(last_n: int) -> None:
            with end_lock:
                if ended.is_set():
                    return
                ended.set()
            try:
                ledger.end(turn.id, outcome["state"], text=outcome.get("text"), failure=outcome.get("failure"),
                           usage=outcome.get("usage"), last_n=last_n)
            except _LEDGER_ERRORS as exc:
                logger.warning("Guest turn's end not recorded (%s)", type(exc).__name__)

        def send(kind: str, message_id: str, body: dict) -> None:
            self.lane.send(peer, kind, message_id, body)

        pump = guest_stream.StreamPump(turn.id, send, interval_s=BATCH_INTERVAL_S, on_batch=ledger.batch,
                                       on_close=lambda kind, bodies: end(bodies[-1]["n"]))
        self.live[turn.id] = pump
        run: dict = {"id": None}

        def on_event(name: str, data: dict) -> None:
            try:
                if name == "run.started":
                    run_id = data.get("run_id")
                    if isinstance(run_id, str) and run_id and run["id"] is None:
                        run["id"] = run_id
                        ledger.set_run(turn.id, run_id)
                elif name in _TOOL_STATES:
                    tool = data.get("tool_name")
                    if isinstance(tool, str) and tool:
                        call_id = data.get("tool_call_id")
                        ledger.tool(turn.id, call_id if isinstance(call_id, str) and call_id else None, tool,
                                    _TOOL_STATES[name])
                elif name == "approval.request":
                    logger.info("Guest turn asked for an approval; it waits (approvals are routed in a later stage)")
            except _LEDGER_ERRORS as exc:
                logger.warning("Guest turn's ledger write failed (%s): its run is stopped", type(exc).__name__)
                if run["id"] is not None:
                    guest_turns.stop_run(api_url, api_key, run["id"])
                raise guest_turns.GuestTurnError("ledger_unavailable") from None

        author = {"id": guest.id, "name": guest.name, "kind": "guest"}
        try:
            try:
                result = guest_turns.run_turn(api_url, api_key, turn.chat_id, f"[{guest.name} is writing.]\n{text}",
                                              author=author, on_item=pump.feed, on_event=on_event)
            except Exception as exc:  # noqa: BLE001 - the guest still hears the turn end
                logger.warning("Guest turn's run raised (%s)", type(exc).__name__)
                result = guest_turns.TurnResult(text="", failed="turn_failed")
            if result.failed:
                outcome.update(state="failed", failure=result.failed)
                pump.fail(result.failed)
            else:
                outcome.update(state="done", text=result.text, usage=result.usage)
                pump.finish(result.text, result.usage, parts=True)
            if not pump.join(CLOSE_GRACE_S):
                logger.warning("Guest turn's close still sending after %.0f s", CLOSE_GRACE_S)
            if not ended.is_set():
                # The pump gave up before the close: the ledger ends with the n the close would have taken.
                next_n = pump.next_n
                if outcome["state"] == "done":
                    next_n += len(guest_protocol.done_parts(turn.id, 0, result.text, result.usage)) - 1
                end(next_n)
        finally:
            self.live.pop(turn.id, None)


def _saved_results(tools: tuple[tuple[str, str, str], ...],
                   calls: list[tuple[str, str, bool]]) -> list[tuple[str, str]]:
    """The ledger's started calls whose result the transcript holds: matched by
    call id when Hermes sent one, else as the k-th call of that tool's name in
    the turn (the stream gives v1.0.4's tool events no id)."""
    by_id = {call_id: saved for call_id, _, saved in calls}
    by_name: dict[str, list[bool]] = collections.defaultdict(list)
    for _, name, saved in calls:
        by_name[name].append(saved)
    counted: dict[str, int] = collections.defaultdict(int)
    upgraded = []
    for call_id, name, state in tools:
        index = counted[name]
        counted[name] += 1
        if state != "started":
            continue
        if call_id in by_id:
            saved = by_id[call_id]
        else:
            saved = index < len(by_name[name]) and by_name[name][index]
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
