"""``hermes conduit-push guests probe``: time guest turns end to end (guest access, stage 1).

The probe plays a throwaway guest against this Hermes. It makes the guest an
identity in a temporary folder and an inbox on the configured rooms mailbox,
admits it to the guest lane, and makes it a chat in the profile. Then, for
each turn, the guest seals a ``guest.send`` to the lane's inbox, the lane
reads it and runs the turn through the API server, a ``StreamPump`` sends the
reply to the guest's inbox, and a reader on the guest's side opens each
envelope as it arrives. Whatever happens, the guest is forgotten, its inbox
deleted and the chat deleted again.

It reports timings and sizes, per turn and as the median, and the most
mailbox sends in any minute against the mailbox's 600 a sender: what stage 2
picks the batch interval and the guest allowance from. No message text is
printed or kept in the report.
"""

from __future__ import annotations

import logging
import math
import os
import secrets
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

from . import (guest_lane, guest_protocol, guest_stream, guest_turns, room_envelope, room_identity, room_links,
               room_mailbox, room_setup, sealing)

logger = logging.getLogger(__name__)

# Many short lines and nothing to look up, so the reply streams in many batches with no tool pauses.
DEFAULT_MESSAGE = "Count from one to sixty in words, one per line."
DEFAULT_PROFILE = "default"
# The mailbox's longest wait (mailbox/src/limits.mjs maxWaitSeconds).
WAIT_S = 25
# How long the lane may take to see the guest's send, and the guest the turn's last envelope.
READ_TIMEOUT_S = 60.0
# Envelopes the guest reads before it acks mid-turn, well under the mailbox's
# 500 pending a sender.
ACK_EVERY = 100
SEND_RETRIES = 4
# How long the pump may take to join once its close has arrived.
CLOSE_GRACE_S = 5.0
SEND_BACKOFF_S = (0.25, 0.5, 1.0, 2.0)
# After the pump gave up, how long the guest may take to see what it did send: no close is coming.
FAILED_GRACE_S = 5.0
# The sender the lane leaves envelopes in the guest's inbox as.
LANE_SENDER = "lane"
# mailbox/src/limits.mjs sendsPerMinutePerSender.
SENDS_PER_MINUTE_LIMIT = 600
GUEST_NAME = "Conduit probe"
# gap_*: between stream arrivals at the guest, host pauses (a model stall, a tool) included. deliver_*: each
# envelope's arrival at the guest minus when the lane started sending it, so the mailbox leg alone.
# multi_envelope_fetches: guest reads that brought more than one of the turn's envelopes at once.
TIMINGS = ("send_to_lane_s", "first_token_host_s", "first_token_guest_s", "gap_p50_s", "gap_p95_s",
           "deliver_p50_s", "deliver_p95_s", "batches", "bytes", "retries", "multi_envelope_fetches", "total_s")
_HINTS = {
    "api_server_off": "nothing answers at this profile's API server, or the profile has no API server key: "
                      "`hermes conduit-push rooms setup` turns it on",
    "api_key_refused": "the API server refused this profile's key",
    "no_profile": "there's no such profile",
    "mailbox_clock_off": "this device's clock is far from the mailbox's: turn on network time and run it again",
    "mailbox_bad_answer": "the mailbox answered something that isn't a rooms mailbox's, or a proxy in front of it did",
}


def probe(root: Any, *, profile: str, message: str, interval_s: float = 0.25, turns: int = 3,
          out: Optional[TextIO] = None) -> dict:
    """Runs ``turns`` guest turns of ``message`` through the lane at ``root``
    (the root Hermes home) in ``profile``, prints a line for each and a
    summary to ``out`` (``sys.stdout`` when None), and returns the report."""
    out = sys.stdout if out is None else out
    if not isinstance(message, str) or not 1 <= len(message) <= guest_protocol.MAX_TEXT:
        raise ValueError(f"message is 1 to {guest_protocol.MAX_TEXT} characters")
    if isinstance(interval_s, bool) or not isinstance(interval_s, (int, float)) or not math.isfinite(interval_s) \
            or interval_s <= 0:
        raise ValueError("interval_s is a positive number of seconds")
    if type(turns) is not int or turns < 1:
        raise ValueError("turns is 1 or more")
    report: dict[str, Any] = {"profile": profile, "interval_s": interval_s, "turns_asked": turns, "turns": [],
                              "median": {}, "guest_sends_per_min_peak": 0,
                              "lane_sends_per_min_peak": 0, "mailbox_sends_per_min_peak": 0,
                              "mailbox_sends_per_min_limit": SENDS_PER_MINUTE_LIMIT, "failed": None}
    root = Path(root)
    home = root if profile == DEFAULT_PROFILE else root / "profiles" / profile
    if not home.is_dir():
        report["failed"] = "no_profile"
        report["median"] = _medians([])
        _print_summary(report, out)
        return report
    sends: dict[str, list[float]] = {"guest": [], "lane": []}
    with tempfile.TemporaryDirectory(prefix="conduit-guest-probe-") as folder:
        run = _Run(root, home, profile, Path(folder), sends, interval_s)
        try:
            run.start()
            for index in range(turns):
                row = run.turn(index + 1, message)
                report["turns"].append(row)
                _print_turn(row, out)
                if row["failed"]:
                    report["failed"] = row["failed"]
                    break
        except guest_turns.GuestTurnError as exc:
            report["failed"] = exc.code
        except room_mailbox.MailboxError as exc:
            report["failed"] = f"mailbox_{exc.code}"
        except (guest_lane.GuestLaneError, room_identity.IdentityError) as exc:
            report["failed"] = exc.code
        except Exception as exc:  # noqa: BLE001 - the probe reports, it doesn't trace back
            logger.info("The guest probe stopped on %s", type(exc).__name__)
            report["failed"] = "unexpected_error"
            report["error"] = type(exc).__name__
        finally:
            run.clean_up()
    report["median"] = _medians(report["turns"])
    # The mailbox counts each sender on its own, so each side is measured on its own.
    report["guest_sends_per_min_peak"] = peak_per_minute(sends["guest"])
    report["lane_sends_per_min_peak"] = peak_per_minute(sends["lane"])
    report["mailbox_sends_per_min_peak"] = max(report["guest_sends_per_min_peak"], report["lane_sends_per_min_peak"])
    _print_summary(report, out)
    return report


class _Run:
    """One probe's guest, lane and chat."""

    def __init__(self, root: Path, home: Path, profile: str, folder: Path, sends: dict[str, list[float]],
                 interval_s: float) -> None:
        self.home = home
        self.profile = profile
        self.folder = folder
        self.sends = sends
        self.interval_s = interval_s
        self.clock: Callable[[], float] = time.monotonic
        self.lane = guest_lane.GuestLane(root)
        self.guest_id = "probe-" + sealing.b64u(secrets.token_bytes(6))
        self.guest: Optional[room_identity.Identity] = None
        self.guest_box: Optional[room_mailbox.Mailbox] = None
        self.registered = False
        self.admitted = False
        self.peer: Optional[guest_lane.GuestPeer] = None
        self.token = ""
        self.endpoint: Optional[tuple[str, str]] = None
        self.session: Optional[str] = None
        self.reader: Optional[_GuestReader] = None

    def start(self) -> None:
        self.guest = room_identity.load_or_create(self.folder)
        self.guest_box = room_mailbox.Mailbox(
            room_links.configured_mailbox_url(), self.guest,
            registration_token=(os.environ.get(room_links.ENV_REGISTRATION) or "").strip() or None)
        self.guest_box.register()
        self.registered = True
        lane_token = room_mailbox.new_token()
        self.guest_box.put_sender(LANE_SENDER, lane_token)
        self.peer = guest_lane.GuestPeer(id=self.guest_id, inbox=self.guest.inbox,
                                         sign_public=self.guest.signing_public,
                                         seal_public=self.guest.sealing_public, mailbox_url=self.guest_box.url,
                                         send_token=lane_token)
        self.admitted = True  # before admit, so a half-made admit is forgotten too
        self.token = self.lane.admit(self.peer)
        self.reader = _GuestReader(self.guest_box, self.guest, self.lane.identity().signing_public, self.clock)
        with room_setup.profile_scope(self.profile):
            self.endpoint = guest_turns.api_endpoint(self.home, self.profile)
        self.session = guest_turns.create_chat(*self.endpoint, guest_id=self.guest_id)

    def turn(self, number: int, message: str) -> dict:
        assert self.guest is not None and self.peer is not None and self.reader is not None
        assert self.endpoint is not None and self.session is not None
        turn_id = sealing.b64u(secrets.token_bytes(12))
        row: dict[str, Any] = {"turn": number, **{key: None for key in TIMINGS}, "chars": 0,
                               "stream_matches_done": None, "failed": None}
        lane_identity = self.lane.identity()
        send_id = f"s.{turn_id}"
        data = room_envelope.seal(self.guest, link=self.guest_id, recipient_sign=lane_identity.signing_public,
                                  recipient_seal=lane_identity.sealing_public, message_id=send_id,
                                  kind=guest_protocol.SEND,
                                  body=guest_protocol.send_body(turn_id, self.session, message))
        sent_at = self.clock()
        self._send_to_lane(lane_identity.inbox, data, send_id)

        found = self._lane_read(turn_id)
        if found is None:
            row["failed"] = "lane_read_timeout"
            return row
        peer, asked = found
        read_at = self.clock()
        row["send_to_lane_s"] = read_at - sent_at

        sent_by_n: dict[int, float] = {}

        def counted_send(kind: str, message_id: str, body: dict) -> None:
            at = self.clock()
            self.sends["lane"].append(at)
            sent_by_n.setdefault(body["n"], at)  # a retry keeps the first attempt's time
            self.lane.send(peer, kind, message_id, body)

        pump = guest_stream.StreamPump(turn_id, counted_send, interval_s=self.interval_s)
        try:
            result = guest_turns.run_turn(*self.endpoint, self.session, asked.text,
                                          author={"id": f"guest:{self.guest_id}", "name": GUEST_NAME,
                                                  "is_bot": False},
                                          on_item=pump.feed, clock=self.clock)
        except BaseException:
            pump.fail("turn_failed")
            pump.join(5)
            raise
        if result.failed:
            pump.fail(result.failed)
        else:
            pump.finish(result.text, result.usage)
        if not pump.join(READ_TIMEOUT_S):
            # Still sending: its counters aren't final, so the turn says so.
            row["failed"] = "pump_timeout"
        stats = pump.stats()
        row["batches"], row["bytes"], row["retries"] = stats["batches"], stats["bytes"], stats["retries"]
        if result.first_delta_at is not None:
            row["first_token_host_s"] = result.first_delta_at - read_at

        if stats["failed"]:
            # Nothing closes this turn: wait only for what the pump did send.
            arrivals = self.reader.wait_for(turn_id, set(sent_by_n), FAILED_GRACE_S)
        else:
            arrivals = self.reader.wait_for_close(turn_id, READ_TIMEOUT_S)
        closed = any(kind in (guest_protocol.DONE, guest_protocol.FAILED) for _, kind, _ in arrivals)
        # The guest having the close doesn't make the counters final: the close's own send may still be
        # waiting on its answer. Give it a moment once the close is in, then judge by the pump alone.
        if row["failed"] == "pump_timeout" and pump.join(CLOSE_GRACE_S if closed else 0):
            # It finished while the guest read (long Retry-After waits): its counters are final now.
            row["failed"] = None
            stats = pump.stats()
            row["batches"], row["bytes"], row["retries"] = stats["batches"], stats["bytes"], stats["retries"]
        row["multi_envelope_fetches"] = self.reader.multi_envelope_fetches(turn_id)
        streams = [at for at, kind, _ in arrivals if kind == guest_protocol.STREAM]
        with_delta = [at for at, kind, body in arrivals if kind == guest_protocol.STREAM and _has_delta(body)]
        if with_delta:
            row["first_token_guest_s"] = with_delta[0] - sent_at
        gaps = [later - earlier for earlier, later in zip(streams, streams[1:])]
        if gaps:
            row["gap_p50_s"] = statistics.median(gaps)
            row["gap_p95_s"] = _percentile(gaps, 0.95)
        delivered = [at - sent_by_n[body["n"]] for at, _, body in arrivals if body.get("n") in sent_by_n]
        if delivered:
            row["deliver_p50_s"] = statistics.median(delivered)
            row["deliver_p95_s"] = _percentile(delivered, 0.95)
        closing = [(at, kind, body) for at, kind, body in arrivals
                   if kind in (guest_protocol.DONE, guest_protocol.FAILED)]
        text = _stream_text(arrivals)
        row["chars"] = len(text)
        if closing:
            at, kind, body = closing[0]
            row["total_s"] = at - sent_at
            if kind == guest_protocol.DONE:
                row["stream_matches_done"] = text == body.get("text")
            else:
                row["failed"] = str(body.get("code") or "turn_failed")
        else:
            # A pump still sending keeps its pump_timeout: that is why nothing closed.
            row["failed"] = row["failed"] or self.reader.error \
                or ("send_failed" if stats["failed"] else "guest_read_timeout")
        if result.failed:
            row["failed"] = result.failed
        return row

    def _lane_read(self, turn_id: str) -> Optional[tuple[guest_lane.GuestPeer, guest_protocol.GuestSend]]:
        deadline = self.clock() + READ_TIMEOUT_S
        while self.clock() < deadline:
            # The last wait ends within a second of the deadline, not a whole long poll past it.
            wait = min(WAIT_S, max(1, math.ceil(deadline - self.clock())))
            try:
                read = self.lane.read_once(wait=wait)
            except room_mailbox.MailboxError as exc:
                # A busy, unreachable or briefly down mailbox (a proxy's 502-504) passes by waiting; a skewed
                # clock is named, and the lane has already refused an odd answer (GuestLaneError).
                if not exc.retryable or exc.code == "clock_off":
                    raise
                time.sleep(min(max(exc.retry_after or 0.5, 0.5), max(0.0, deadline - self.clock())))
                continue
            for peer, opened in read:
                if peer.id != self.guest_id or opened.header.kind != guest_protocol.SEND:
                    continue
                try:
                    asked = guest_protocol.parse_send(opened.body)
                except room_envelope.EnvelopeError:
                    continue
                if asked.turn_id == turn_id:
                    return peer, asked
        return None

    def _send_to_lane(self, inbox: str, data: bytes, send_id: str) -> None:
        """The guest's message, sent again with the same id while the refusal may pass,
        so the lane never sees it twice (the mailbox keeps one copy per id)."""
        assert self.guest_box is not None
        for attempt in range(SEND_RETRIES + 1):
            # Every attempt counts toward the mailbox's rate, a duplicate one included.
            self.sends["guest"].append(self.clock())
            try:
                room_mailbox.send(self.lane.mailbox().url, inbox, self.token, data, idempotency_key=send_id,
                                  own=self.guest_box.url)
                return
            except room_mailbox.MailboxError as exc:
                if not exc.retryable or attempt >= SEND_RETRIES:
                    raise
                time.sleep(max(SEND_BACKOFF_S[min(attempt, len(SEND_BACKOFF_S) - 1)], exc.retry_after or 0.0))

    def clean_up(self) -> None:
        if self.reader is not None:
            self.reader.stop()
        if self.session is not None and self.endpoint is not None:
            _quietly("delete the chat", guest_turns.delete_chat, *self.endpoint, self.session)
        if self.admitted:
            _quietly("forget the guest", self.lane.forget, self.guest_id)
        if self.registered and self.guest_box is not None:
            _quietly("delete the guest's inbox", self.guest_box.delete)


class _GuestReader:
    """The guest's side: long-polls its inbox, opens what the lane sent and
    notes when each envelope arrived, by turn. It reads on from the cursor
    the mailbox gives and acks only once a fetch brings a turn's close, so no
    ack's round trip sits between a turn's reads."""

    def __init__(self, mailbox: room_mailbox.Mailbox, identity: room_identity.Identity, lane_sign: bytes,
                 clock: Callable[[], float]) -> None:
        self.mailbox = mailbox
        self.identity = identity
        self.lane_sign = lane_sign
        self.clock = clock
        self._cond = threading.Condition()
        self._arrivals: dict[str, list[tuple[float, str, dict]]] = {}
        self._multi: dict[str, int] = {}
        self._stopped = threading.Event()
        # The mailbox's code when it refused the reader for good, so the turn says why.
        self.error: Optional[str] = None
        self._thread = threading.Thread(target=self._run, name="guest-probe-reader", daemon=True)
        self._thread.start()

    def wait_for_close(self, turn_id: str, timeout: float) -> list[tuple[float, str, dict]]:
        """What arrived for ``turn_id``, ordered by ``n``, once its done or
        failed has, or the timeout passes."""
        with self._cond:
            self._cond.wait_for(lambda: self._closed(turn_id) or self._stopped.is_set(), timeout=timeout)
            arrived = list(self._arrivals.get(turn_id, []))
        return sorted(arrived, key=lambda row: row[2].get("n", 0))

    def wait_for(self, turn_id: str, ns: set, timeout: float) -> list[tuple[float, str, dict]]:
        """What arrived for ``turn_id``, ordered by ``n``, once every ``n`` in
        ``ns`` has, or the turn closed, or the timeout passes."""
        def arrived_all() -> bool:
            seen = {row[2].get("n") for row in self._arrivals.get(turn_id, [])}
            return ns <= seen or self._closed(turn_id) or self._stopped.is_set()

        with self._cond:
            self._cond.wait_for(arrived_all, timeout=timeout)
            arrived = list(self._arrivals.get(turn_id, []))
        return sorted(arrived, key=lambda row: row[2].get("n", 0))

    def multi_envelope_fetches(self, turn_id: str) -> int:
        with self._cond:
            return self._multi.get(turn_id, 0)

    def stop(self) -> None:
        self._stopped.set()
        with self._cond:
            self._cond.notify_all()

    def _closed(self, turn_id: str) -> bool:
        return any(kind in (guest_protocol.DONE, guest_protocol.FAILED)
                   for _, kind, _ in self._arrivals.get(turn_id, []))

    def _run(self) -> None:
        after = 0
        unacked = 0
        while not self._stopped.is_set():
            try:
                delivered, following = self.mailbox.fetch(after=after, limit=guest_lane.READ_LIMIT, wait=WAIT_S)
            except room_mailbox.MailboxError as exc:
                if self._stopped.is_set() or not exc.retryable:
                    if not self._stopped.is_set():
                        self.error = f"mailbox_{exc.code}"
                        logger.info("The guest probe's reader stopped: the mailbox refused it (%s)", exc.code)
                    self.stop()
                    return
                self._stopped.wait(0.5)
                continue
            after = max(after, following)
            if not delivered:
                continue
            now = self.clock()
            taken = [self._take(now, item) for item in delivered]
            turns = [found[0] for found in taken if found is not None]
            with self._cond:
                for turn_id in set(turns):
                    if turns.count(turn_id) > 1:
                        self._multi[turn_id] = self._multi.get(turn_id, 0) + 1
            unacked += len(delivered)
            # The mailbox holds a sender to 500 pending, fetched or not: a long
            # turn acks as it goes, not only at its close.
            if unacked >= ACK_EVERY or any(found is not None and found[1] for found in taken):
                try:
                    self.mailbox.ack(through=delivered[-1].seq)
                    unacked = 0
                except room_mailbox.MailboxError:
                    pass  # acked with the next close; the cursor and the n keep them apart

    def _take(self, at: float, item: room_mailbox.Delivered) -> Optional[tuple[str, bool]]:
        """Notes one envelope; its turn and whether it closes it, or None when it isn't the lane's."""
        if item.sender != LANE_SENDER:
            return None
        try:
            opened = room_envelope.open_envelope(self.identity, item.body, self.lane_sign)
        except room_envelope.EnvelopeError:
            return None
        body = opened.body
        turn_id = body.get("turn") if isinstance(body, dict) else None
        if not isinstance(turn_id, str):
            return None
        with self._cond:
            rows = self._arrivals.setdefault(turn_id, [])
            if all(row[2].get("n") != body.get("n") for row in rows):
                rows.append((at, opened.header.kind, body))
            self._cond.notify_all()
        return turn_id, opened.header.kind in (guest_protocol.DONE, guest_protocol.FAILED)


def _has_delta(body: dict) -> bool:
    return any(isinstance(item, dict) and item.get("t") == "delta" for item in body.get("items", []))


def _stream_text(arrivals: list[tuple[float, str, dict]]) -> str:
    """The reply as the guest reads it: the deltas of its stream envelopes, in order."""
    return "".join(item["text"] for _, kind, body in arrivals if kind == guest_protocol.STREAM
                   for item in body.get("items", []) if isinstance(item, dict) and item.get("t") == "delta")


def peak_per_minute(times: list[float]) -> int:
    """The most of ``times`` inside any 60 s."""
    ordered = sorted(times)
    peak, start = 0, 0
    for end, at in enumerate(ordered):
        while at - ordered[start] >= 60:
            start += 1
        peak = max(peak, end - start + 1)
    return peak


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _medians(rows: list[dict]) -> dict:
    medians = {}
    for key in TIMINGS:
        values = [row[key] for row in rows if row.get(key) is not None]
        medians[key] = statistics.median(values) if values else None
    return medians


def _quietly(what: str, step: Callable[..., Any], *args: Any) -> None:
    try:
        step(*args)
    except Exception as exc:  # noqa: BLE001 - one step failing mustn't stop the rest
        logger.info("The guest probe couldn't %s (%s)", what, type(exc).__name__)


# --- Printing ----------------------------------------------------------------------


def _seconds(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.2f} s"


def _line(values: dict) -> str:
    return (f"lane read {_seconds(values['send_to_lane_s'])}, first token {_seconds(values['first_token_host_s'])} "
            f"on the host and {_seconds(values['first_token_guest_s'])} at the guest, gaps "
            f"{_seconds(values['gap_p50_s'])} (p50) {_seconds(values['gap_p95_s'])} (p95), delivery "
            f"{_seconds(values['deliver_p50_s'])} (p50) {_seconds(values['deliver_p95_s'])} (p95), "
            f"{_count(values['batches'])} batches, {_count(values['bytes'])} bytes, "
            f"{_count(values['retries'])} retries, {_count(values['multi_envelope_fetches'])} reads with more than "
            f"one envelope, {_seconds(values['total_s'])} in all")


def _count(value: Any) -> str:
    if value is None:
        return "-"
    return f"{value:,}" if isinstance(value, int) else f"{value:,.1f}"


def _print_turn(row: dict, out: TextIO) -> None:
    ending = f" (failed: {row['failed']})" if row["failed"] else ""
    print(f"Turn {row['turn']}: {_line(row)}{ending}", file=out, flush=True)


def _print_summary(report: dict, out: TextIO) -> None:
    if report["turns"]:
        print(f"Median of {len(report['turns'])} turn{'s' if len(report['turns']) != 1 else ''}: "
              f"{_line(report['median'])}", file=out)
        print(f"Mailbox sends: at most {report['mailbox_sends_per_min_peak']} in a minute "
              f"(a sender may make {SENDS_PER_MINUTE_LIMIT})", file=out)
    if report["failed"]:
        hint = _HINTS.get(report["failed"])
        print(f"The probe stopped: {report['failed']}" + (f" ({hint})" if hint else ""), file=out)
    out.flush()
