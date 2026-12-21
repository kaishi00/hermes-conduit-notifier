"""Batches a guest turn's reply into ordered, retried envelopes (guest access, stage 1).

The lane feeds each text delta and tool event as the Hermes stream produces
it. One sender thread turns what has piled up into a ``guest.stream`` body at
most every ``interval_s``, then closes the turn with ``guest.done`` or
``guest.failed``. ``n`` counts every envelope sent, from 0, with no gaps.

A send that fails for a reason that may pass (429, a network blip) is
repeated with the same message id, which the mailbox takes as its
Idempotency-Key, so nothing is lost or doubled. Anything else stops the pump
and sends nothing further. Nothing here logs text; ``stats`` has timings and
sizes only.

Stage 2's loop gives it two hooks: ``on_batch(turn_id, n, kind, body)`` hears
each ``guest.stream`` body before it goes (the ledger keeps it for Reconnect;
a hook that raises is logged and the stream goes on, except ``HookRefused``:
that batch isn't sent, and the turn closes failed with the refusal's code at
the batch's n), and ``on_close(kind, bodies)`` hears the close before its first
envelope goes (the ledger ends the turn there, so Recover has it before the
guest does; an ``on_close`` that returns False sends no close). ``finish(..., parts=True)``
closes with ``guest_protocol.done_parts`` instead of one done that has to fit.

``prompt(...)`` puts a ``guest.prompt`` (an approval) in the stream's order:
what was fed before it goes first, then the prompt with the next n, through
``on_batch`` too (kind ``guest.prompt``), so Reconnect can send it again.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

from . import guest_protocol, room_envelope, room_mailbox

logger = logging.getLogger(__name__)

_BACKOFF_S = (0.25, 0.5, 1.0, 2.0)
# A pending entry that is a guest.prompt, never a stream item.
_PROMPT = "_prompt"


_encoded_len = guest_protocol.encoded_len
_char_cost = guest_protocol.char_cost


class HookRefused(Exception):
    """Raised by ``on_batch`` when a batch must not go (it couldn't be kept):
    the pump sends a ``guest.failed`` with ``code`` at that batch's n instead."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class StreamPump:
    """Sends one turn's reply as ``guest.stream`` batches, then its close.

    ``interval_s`` counts from the end of the previous send, not its start:
    a batch waits until ``interval_s`` has passed since the last send
    returned, so the period between batches is ``interval_s`` plus the
    send's round trip (and any retries). A close never waits for it.
    """

    def __init__(self, turn_id: str, send: Callable[[str, str, dict], None], *, interval_s: float = 0.25,
                 max_item_bytes: int = 180_000, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, retries: int = 4,
                 on_batch: Optional[Callable[[str, int, str, dict], None]] = None,
                 on_close: Optional[Callable[[str, list], None]] = None,
                 on_idle: Optional[Callable[[], bool]] = None) -> None:
        self._turn = turn_id
        self._send = send
        self._interval = interval_s
        self._max = max_item_bytes
        self._clock = clock
        self._sleep = sleep
        self._retries = retries
        self._on_batch = on_batch
        self._on_close = on_close
        self._on_idle = on_idle
        self._cond = threading.Condition()
        self._pending: list[dict] = []
        self._closing: Optional[tuple[str, tuple]] = None
        self._n = 0
        self._last_send = clock()
        self._stats: dict[str, Any] = {"batches": 0, "bytes": 0, "first_send_at": None, "last_send_at": None,
                                       "retries": 0, "failed": False}
        self._thread = threading.Thread(target=self._run, name=f"guest-stream-{turn_id}", daemon=True)
        self._thread.start()

    def feed(self, item: dict) -> None:
        with self._cond:
            if self._closing is not None or self._stats["failed"]:
                return
            try:
                item = guest_protocol.item(item)
            except room_envelope.EnvelopeError:
                return  # stream_body would refuse it and end the turn silent
            if item["t"] == "delta":
                if self._pending and self._pending[-1]["t"] == "delta":
                    self._pending[-1] = {"t": "delta", "text": self._pending[-1]["text"] + item["text"]}
                    self._cond.notify_all()
                    return
            self._pending.append(item)
            self._cond.notify_all()

    def prompt(self, prompt: str, kind: str, text: str, choices: list[str],
               after: Optional[Callable[[], None]] = None) -> None:
        """Sends a ``guest.prompt`` after everything fed so far, with the next n.
        ``after`` runs once it went (e.g. the guest's approval push, which must
        not arrive before the prompt itself)."""
        body = guest_protocol.prompt_body(self._turn, 0, prompt, kind, text, choices)  # refuses a bad one now
        with self._cond:
            if self._closing is not None or self._stats["failed"]:
                return
            self._pending.append({"t": _PROMPT, "body": body, "after": after})
            self._cond.notify_all()

    def finish(self, text: str, usage: dict, *, parts: bool = False, files: Any = (), cards: Any = None) -> None:
        """Closes with ``guest.done``: one envelope (an empty text if it can't
        fit), or with ``parts`` the whole text in ``done_parts``. ``files`` and
        ``cards`` ride on the last part."""
        self._close(guest_protocol.DONE, (text, usage, parts, files, cards))

    def fail(self, code: str) -> None:
        self._close(guest_protocol.FAILED, (code,))

    def join(self, timeout: float) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    @property
    def next_n(self) -> int:
        """The n the next envelope would take."""
        with self._cond:
            return self._n

    def stats(self) -> dict:
        with self._cond:
            return dict(self._stats)

    def _close(self, kind: str, args: tuple) -> None:
        with self._cond:
            if self._closing is None:
                self._closing = (kind, args)
            self._cond.notify_all()

    def _run(self) -> None:
        try:
            while True:
                # Approval requests may park the SSE reader without another event.
                # Check the grant outside the condition, never while blocking feed/close.
                with self._cond:
                    idle = not self._cond.wait_for(lambda: self._pending or self._closing is not None,
                                                   timeout=1.0 if self._on_idle else None)
                if idle and self._on_idle is not None:
                    if not self._on_idle():
                        return
                    continue
                with self._cond:
                    if self._pending and self._closing is None:
                        wait = self._interval - (self._clock() - self._last_send)
                        if wait > 0:
                            # Ends early when finish/fail arrives, so a close is never held back.
                            self._cond.wait_for(lambda: self._closing is not None, timeout=wait)
                    batch = self._take_batch()
                    closing = self._closing
                    if batch is None and closing is None:
                        continue
                if batch is not None:
                    n, kind, body, after = batch
                    try:
                        self._hook(self._on_batch, self._turn, n, kind, body)
                    except HookRefused as refusal:
                        with self._cond:
                            self._n = n  # the batch never went: the close takes its n
                            self._pending.clear()
                            self._closing = (guest_protocol.FAILED, (refusal.code,))
                        self._deliver_closing(guest_protocol.FAILED, (refusal.code,))
                        return
                    if not self._deliver(kind, n, body):
                        return
                    if after is not None:
                        self._hook(after)
                    with self._cond:
                        self._stats["batches"] += 1
                    continue
                kind, args = closing
                self._deliver_closing(kind, args)
                return
        except Exception:
            # Sends are caught in _deliver; this keeps any other slip (a body the
            # protocol refuses) from leaving the thread silent.
            self._mark_failed()

    def _mark_failed(self) -> None:
        with self._cond:
            self._stats["failed"] = True
            self._pending.clear()

    def _take_batch(self) -> Optional[tuple[int, str, dict, Optional[Callable[[], None]]]]:
        """Called with the lock held: the next envelope's ``n``, kind, body and
        (for a prompt) the callback to run once it went; or None."""
        if not self._pending:
            return None
        n = self._n
        if self._pending[0]["t"] == _PROMPT:
            entry = self._pending.pop(0)
            self._n += 1
            return n, guest_protocol.PROMPT, {**entry["body"], "n": n}, entry.get("after")
        base = _encoded_len({"turn": self._turn, "n": n, "items": []})
        budget = self._max - base
        items: list[dict] = []
        while self._pending:
            item = self._pending[0]
            if item["t"] == _PROMPT:
                break  # it goes in an envelope of its own, after this batch
            if item["t"] == "delta":
                fixed = _encoded_len({"t": "delta", "text": ""}) + (1 if items else 0)
                room = budget - fixed
                text = item["text"]
                taken, used = 0, 0
                for char in text:
                    cost = _char_cost(char)
                    if used + cost > room:
                        break
                    used += cost
                    taken += 1
                if taken == 0:
                    if items:
                        break
                    taken, used = 1, _char_cost(text[0])
                items.append({"t": "delta", "text": text[:taken]})
                budget -= fixed + used
                if taken < len(text):
                    self._pending[0] = {"t": "delta", "text": text[taken:]}
                    break
                self._pending.pop(0)
            else:
                cost = _encoded_len(item) + (1 if items else 0)
                if items and cost > budget:
                    break
                items.append(item)
                budget -= cost
                self._pending.pop(0)
        self._n += 1
        return n, guest_protocol.STREAM, guest_protocol.stream_body(self._turn, n, items), None

    def _deliver_closing(self, kind: str, args: tuple) -> None:
        with self._cond:
            n = self._n
            if kind == guest_protocol.DONE:
                text, usage, parts, files, cards = args
                if parts:
                    try:
                        bodies = guest_protocol.done_parts(self._turn, n, text, usage, files, cards)
                    except room_envelope.EnvelopeError:  # extras too big to ride along: the words still go
                        bodies = guest_protocol.done_parts(self._turn, n, text, usage)
                else:
                    body = guest_protocol.done_body(self._turn, n, text, usage, files, cards)
                    if _encoded_len(body) > self._max:
                        body = guest_protocol.done_body(self._turn, n, "", usage)
                    bodies = [body]
            else:
                bodies = [guest_protocol.failed_body(self._turn, n, args[0])]
            self._n += len(bodies)
        if self._hook(self._on_close, kind, bodies) is False:
            return  # the turn is no longer this pump's to close
        for body in bodies:
            if not self._deliver(kind, body["n"], body):
                return

    @staticmethod
    def _hook(hook: Optional[Callable[..., Any]], *args: Any) -> Any:
        if hook is None:
            return None
        try:
            return hook(*args)
        except HookRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - the guest's stream outlives a hook that slipped
            logger.warning("Guest stream hook failed (%s)", type(exc).__name__)
            return None

    def _deliver(self, kind: str, n: int, body: dict) -> bool:
        """Send one envelope, repeating it with the same id while the failure may pass."""
        message_id = guest_protocol.message_id(self._turn, n)
        size = _encoded_len(body)
        attempt = 0
        while True:
            try:
                self._send(kind, message_id, body)
                break
            except room_mailbox.MailboxError as error:
                if not error.retryable or attempt >= self._retries:
                    self._mark_failed()
                    return False
                # The mailbox (or a proxy in front of it) may say how long to wait.
                self._sleep(max(_BACKOFF_S[min(attempt, len(_BACKOFF_S) - 1)], error.retry_after or 0.0))
                attempt += 1
                with self._cond:
                    self._stats["retries"] += 1
            except room_envelope.EnvelopeError:
                self._mark_failed()
                return False
        now = self._clock()
        with self._cond:
            self._last_send = now
            self._stats["bytes"] += size
            if self._stats["first_send_at"] is None:
                self._stats["first_send_at"] = now
            self._stats["last_send_at"] = now
        return True
