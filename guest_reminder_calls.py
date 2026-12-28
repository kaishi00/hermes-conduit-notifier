"""A reminder that calls its guest (guest access, stage 5): one ring per time it comes round.

It isn't a phone call: nothing is on the other end, and what it says is the
reminder's fixed words. So it never goes as a VoIP push, which Apple keeps for
real calls. Each device gets the reminder it would get anyway, with ``ring``
beside it (until when it rings). An app that knows ``ring`` rings with Answer
and Decline, and an older one shows the notification.

A ring is kept in ``reminders.db`` from just before the first device is told,
so a restart neither rings again nor loses who answered. The first device to
answer or decline settles it (``settle``), and only the one that was told so
speaks the words. Nobody does within ``RING_S``: it's missed. Paused, deleted
or moved while it rings, or the bot taken away: withdrawn. Whichever it is,
the other devices are told (``guest.ring_over``), and a phone also by a silent
push in the place of the one that rang.

No turn, microphone, provider or chat is part of it. Only codes are logged.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

from . import guest_protocol, guest_push, guest_records

logger = logging.getLogger(__name__)

RING_S = 60
# An answer given in the last second is still on its way when the ring ends.
GRACE_S = 10
# How long the devices are told that it's over, and how long it's remembered for one that asks later.
TELL_S = 600
KEEP_S = 86400
# A ringing push without an answer can still reach the phone this much later, over an end that went before it.
LATE_S = 30
ANSWERED, DECLINED, MISSED, WITHDRAWN = "answered", "declined", "missed", "withdrawn"
_DID = {"answer": ANSWERED, "decline": DECLINED}
_COLUMNS = "id, reminder, guest, profile, identity, epoch, text, due, until, outcome, device, told, over_at"

SCHEMA = (
    "CREATE TABLE calls (id TEXT PRIMARY KEY, reminder TEXT NOT NULL, guest TEXT NOT NULL, profile TEXT NOT NULL, "
    "identity TEXT, epoch TEXT, text TEXT NOT NULL, due INTEGER NOT NULL, until INTEGER NOT NULL, outcome TEXT, "
    "device TEXT, told TEXT NOT NULL DEFAULT '{}', over_at INTEGER)",
    "CREATE INDEX calls_guest ON calls (guest)",
    "CREATE INDEX calls_reminder ON calls (reminder)",
    # The newest time of a reminder whose push may be on each phone: every push of one takes the same place there.
    "CREATE TABLE places (reminder TEXT NOT NULL, device TEXT NOT NULL, guest TEXT NOT NULL, due INTEGER NOT NULL, "
    "PRIMARY KEY (reminder, device))",
)


@dataclass(frozen=True)
class Call:
    id: str
    reminder: str
    guest: str
    profile: str
    identity: Optional[str]
    epoch: Optional[str]
    text: str
    due: int
    until: int
    outcome: Optional[str]
    device: Optional[str]
    told: dict
    over_at: Optional[int]


def _call(row: tuple) -> Call:
    fields = list(row)
    fields[11] = json.loads(fields[11])
    return Call(*fields)


# --- Kept, inside the reminders' own writes --------------------------------------------------


def begin(connection: sqlite3.Connection, delivery: Any, text: str, until: int) -> None:
    """Rings from now: in the write that marks the delivery as going out."""
    connection.execute(
        "INSERT OR IGNORE INTO calls (id, reminder, guest, profile, identity, epoch, text, due, until) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (delivery.id, delivery.reminder, delivery.guest, delivery.profile, delivery.identity, delivery.epoch, text,
         delivery.due, until))


def unbegin(connection: sqlite3.Connection, call_id: str) -> None:
    """Nobody was told after all: its next try rings anew, with what it says then."""
    connection.execute("DELETE FROM calls WHERE id=? AND outcome IS NULL", (call_id,))


def withdraw(connection: sqlite3.Connection, reminder: str, guest: str, now: int) -> bool:
    """Paused, deleted or moved: what rings for it stops. False when nothing rang."""
    changed = connection.execute("UPDATE calls SET outcome=?, over_at=? WHERE reminder=? AND guest=? AND outcome IS NULL",
                                 (WITHDRAWN, now, reminder, guest))
    return changed.rowcount > 0


def sweep(connection: sqlite3.Connection, now: int) -> None:
    connection.execute("DELETE FROM calls WHERE until<?", (now - KEEP_S,))
    connection.execute("DELETE FROM places WHERE due<?", (now - KEEP_S,))


class Calls:
    """The rings of one ``guest_reminders.Store``. ``granted`` is its rule for whose a reminder still is."""

    def __init__(self, store: Any, granted: Callable[[Optional[guest_records.Guest], Any], bool]) -> None:
        self.store = store
        self.granted = granted
        self._turn = threading.Condition()
        self._busy: set[tuple[str, str]] = set()

    @contextlib.contextmanager
    def slot(self, reminder: str, device: str, *, wait: bool = True) -> Iterator[bool]:
        """One push at a time for a reminder's place on a phone, where the last to come stays: an end never goes
        while its ring is on the way, nor a ring after its end. False without ``wait`` when another is at it."""
        key = (reminder, device)
        with self._turn:
            while wait and key in self._busy:
                self._turn.wait()
            mine = key not in self._busy
            if mine:
                self._busy.add(key)
        try:
            yield mine
        finally:
            if mine:
                with self._turn:
                    self._busy.discard(key)
                    self._turn.notify_all()

    def get(self, call_id: str) -> Optional[Call]:
        with self.store._read() as connection:
            row = None if connection is None else connection.execute(
                f"SELECT {_COLUMNS} FROM calls WHERE id=?", (call_id,)).fetchone()
        return _call(row) if row else None

    def outcome(self, call_id: str) -> Optional[str]:
        """How it stands: None while an answer still counts, which is a little longer than it rings."""
        call = self.get(call_id)
        if call is None or call.outcome is not None:
            return call and call.outcome
        return MISSED if self.store._now() > call.until + GRACE_S else None

    def passed(self, reminder: str, due: int, device: str, *, coming: bool = False) -> bool:
        """Whether a later time of the reminder has the place on this phone, so nothing of this one goes there any
        more. ``coming``: or is on its way to it."""
        with self.store._read() as connection:
            return connection is not None and any(connection.execute(query, values).fetchone() for query, values in (
                ("SELECT 1 FROM places WHERE reminder=? AND device=? AND due>?", (reminder, device, due)),
                *((("SELECT 1 FROM deliveries WHERE reminder=? AND due>?", (reminder, due)),) if coming else ())))

    def start_push(self, delivery: Any, device: str, *, rings: bool, can_ring: bool) -> tuple[Optional[int], dict]:
        """Notes that a reminder's push may be on this phone, before it goes: a restart while it does finds it. What
        it said before is for ``undo_push``, when the push certainly didn't go."""
        marks: dict = {f"plain:{device}": 1} if can_ring else {}
        if rings:
            # "all": settled and told a moment ago, when there was no ring here to end.
            marks = {f"rang:{device}": 1, f"late:{device}": self.store._now(), "all": None}
        with self.store._write() as connection:
            place = connection.execute("SELECT due FROM places WHERE reminder=? AND device=?",
                                       (delivery.reminder, device)).fetchone()
            call = connection.execute("SELECT told FROM calls WHERE id=?", (delivery.id,)).fetchone()
            told = json.loads(call[0]) if call else {}
            self._place(connection, delivery, device, delivery.due)
            self._merge(connection, delivery.id, marks)
        return place[0] if place else None, {key: told.get(key) for key in marks}

    def undo_push(self, delivery: Any, device: str, before: tuple[Optional[int], dict]) -> None:
        with self.store._write() as connection:
            self._place(connection, delivery, device, before[0])
            self._merge(connection, delivery.id, before[1])

    @staticmethod
    def _place(connection: sqlite3.Connection, delivery: Any, device: str, due: Optional[int]) -> None:
        if due is None:
            connection.execute("DELETE FROM places WHERE reminder=? AND device=?", (delivery.reminder, device))
        else:
            connection.execute("INSERT OR REPLACE INTO places (reminder, device, guest, due) VALUES (?,?,?,?)",
                               (delivery.reminder, device, delivery.guest, due))

    def settle(self, guest: guest_records.Guest, device: str, call_id: str, did: str) -> tuple[str, Optional[Call]]:
        """The first device's answer or decline. ``ok`` with the call for that device, also when it asks again
        or declines what it answered;
        else why not: ``taken`` by another, ``over``, or ``gone``."""
        now = self.store._now()
        if self.get(call_id) is None or device not in self.store.rings_on(guest):
            return "gone", None
        with self.store._write() as connection:
            row = connection.execute(f"SELECT {_COLUMNS} FROM calls WHERE id=? AND guest=?",
                                     (call_id, guest.id)).fetchone()
            call = _call(row) if row else None
            if call is None or not self.granted(guest, call) or call.outcome == WITHDRAWN:
                return "gone", None
            if call.outcome is None:
                outcome, by = (MISSED, None) if now > call.until + GRACE_S else (_DID[did], device)
                connection.execute("UPDATE calls SET outcome=?, device=?, over_at=? WHERE id=?",
                                   (outcome, by, now, call_id))
                return ("over", None) if by is None else ("ok", call)
            if call.outcome == MISSED:
                return "over", None
            mine = call.device == device and (call.outcome == _DID[did] or did == "decline")
            return ("ok", call) if mine else ("taken", None)

    def end_due(self, guests: Callable[[str], Optional[guest_records.Guest]]) -> None:
        """Ends what rang out, and what's no longer its guest's."""
        now = self.store._now()
        with self.store._read() as connection:
            ringing = [] if connection is None else [_call(row) for row in connection.execute(
                f"SELECT {_COLUMNS} FROM calls WHERE outcome IS NULL")]
        for call in ringing:
            outcome = WITHDRAWN if not self.granted(guests(call.guest), call) else \
                MISSED if now > call.until + GRACE_S else None
            if outcome is not None:
                with self.store._write() as connection:
                    connection.execute("UPDATE calls SET outcome=?, over_at=? WHERE id=? AND outcome IS NULL",
                                       (outcome, now, call.id))

    def to_tell(self) -> list[Call]:
        """The ended ones some device hasn't heard about yet."""
        with self.store._read() as connection:
            rows = [] if connection is None else connection.execute(
                f"SELECT {_COLUMNS} FROM calls WHERE outcome IS NOT NULL AND over_at>? AND told NOT LIKE '%\"all\"%' "
                "ORDER BY over_at LIMIT 50", (self.store._now() - TELL_S,)).fetchall()
        return [_call(row) for row in rows]

    def note(self, call_id: str, changes: dict, every: Optional[list[str]] = None) -> None:
        """Notes what a device was told, beside what another thread notes (None takes one out). With ``every``, all
        that had to go, it's done once each is there."""
        with self.store._write() as connection:
            self._merge(connection, call_id, changes, every)

    @staticmethod
    def _merge(connection: sqlite3.Connection, call_id: str, changes: dict, every: Optional[list[str]] = None) -> None:
        row = connection.execute("SELECT told FROM calls WHERE id=?", (call_id,)).fetchone()
        if row is None:
            return
        told = {key: value for key, value in {**json.loads(row[0]), **changes}.items() if value is not None}
        if every is not None and all(key in told for key in every):
            told["all"] = 1
        connection.execute("UPDATE calls SET told=? WHERE id=?", (json.dumps(told), call_id))


def push_event(*, delivery_id: str, reminder: str, profile: str, bot_name: str, body: str, inbox: str, until: int,
               chat: str = "", over: Optional[str] = None, again: bool = False) -> dict:
    """The push that rings, or the silent one that takes its place once it's over. The same slot, so one replaces
    the other. The relay sends each id once: an end that has to come a second time needs its own (``again``)."""
    turn = f"ring-over:{delivery_id}{':again' if again else ''}" if over else f"reminder:{delivery_id}"
    event = guest_push.event_for("response.ready", turn_id=turn, chat_id=chat, bot=profile, bot_name=bot_name,
                                 title=bot_name, body=body, inbox=inbox,
                                 level="passive" if over else "time-sensitive", slot=f"guest-reminder:{reminder}")
    event["ring"] = {"id": delivery_id, "until": until, **({"over": over} if over else {})}
    return event


def end_event(loop: Any, calls: Calls, call: Call, bot_name: str, *, again: bool = False) -> dict:
    """The silent push that takes a ringing one's place. Its words only while the guest still has the bot."""
    over = (call.outcome or MISSED) if calls.granted(loop.records.get(call.guest), call) else WITHDRAWN
    return push_event(delivery_id=call.id, reminder=call.reminder, profile=call.profile, bot_name=bot_name,
                      body="This reminder was taken back." if over == WITHDRAWN else call.text,
                      inbox=loop.lane.identity().inbox, until=call.until, over=over, again=again)


def push_end(loop: Any, calls: Calls, call: Call, device: guest_records.Device, bot_name: str, *, wait: bool = True) -> None:
    """Takes a ring that's over off one phone. Nothing to do while it rings, or for the phone that settled it."""
    done = f"push:{device.id}"
    with calls.slot(call.reminder, device.id, wait=wait) as mine:
        now = calls.store._now()
        found = calls.get(call.id) if mine else None
        if found is None or found.outcome is None or found.device == device.id or done in found.told:
            return
        rang, plain = f"rang:{device.id}" in found.told, f"plain:{device.id}" in found.told
        # A later time has the place, no ring went there, or the reminder came as one that doesn't ring: that's the
        # only thing that told them, and a silent "missed" would cover it.
        if calls.passed(call.reminder, call.due, device.id) or not (rang or plain) or (plain and found.outcome == MISSED):
            calls.note(call.id, {done: 1})
            return
        # Its ring went without an answer: it may come after this end, so another goes once it can't any more. The
        # relay sends each id once, so that one has its own.
        late = found.told.get(f"late:{device.id}")
        last = late is None or now >= late + LATE_S
        if not last and f"end:{device.id}" in found.told:
            return
        if guest_push.send_one(loop, call.guest, device,
                               end_event(loop, calls, found, bot_name, again=late is not None and last)):
            calls.note(call.id, {done if last else f"end:{device.id}": 1})


def tell(loop: Any, calls: Calls, call: Call, bot_name: str) -> None:
    """Tells every device but the one that settled it. What went is noted, so another try sends only the rest."""
    guest = loop.records.get(call.guest)
    if guest is None or not guest.active:
        calls.note(call.id, {"all": 1})  # a guest who's gone has no devices to tell
        return
    rings = calls.store.rings_on(guest)
    body = guest_protocol.ring_over_body(call.id, end_event(loop, calls, call, bot_name)["ring"]["over"])
    every = []
    others = [device for device in guest.devices if device.id != call.device and device.id in rings]
    # Every open app first: a push can wait on its relay, and they'd ring on meanwhile.
    for device in others:
        if f"lane:{device.id}" not in call.told and (peer := loop.lane.peer(device.id)) is not None:
            every.append(f"lane:{device.id}")
            try:
                loop.lane.send(peer, guest_protocol.RING_OVER, f"o.{call.id}", body)
                calls.note(call.id, {f"lane:{device.id}": 1})
            except Exception as exc:  # noqa: BLE001 - the others still hear; this one is tried again
                logger.info("A reminder call's end not sent (%s)", getattr(exc, "code", type(exc).__name__))
    rung = calls.get(call.id) or call
    for device in guest.devices:
        if device.id != call.device and isinstance(device.push, dict) and device.push.get("e2e") \
                and any(f"{mark}:{device.id}" in rung.told for mark in ("rang", "plain")):
            every.append(f"push:{device.id}")
            # Its ring still on the way keeps only this phone waiting: whoever sends that ends it right after.
            push_end(loop, calls, call, device, bot_name, wait=False)
    calls.note(call.id, {}, every)
