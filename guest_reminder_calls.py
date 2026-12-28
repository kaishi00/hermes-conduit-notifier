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

import json
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Optional

from . import guest_protocol, guest_push, guest_records

logger = logging.getLogger(__name__)

RING_S = 60
# An answer given in the last second is still on its way when the ring ends.
GRACE_S = 10
# How long the devices are told that it's over, and how long it's remembered for one that asks later.
TELL_S = 600
KEEP_S = 86400
ANSWERED, DECLINED, MISSED, WITHDRAWN = "answered", "declined", "missed", "withdrawn"
_DID = {"answer": ANSWERED, "decline": DECLINED}
_COLUMNS = "id, reminder, guest, profile, identity, epoch, text, due, until, outcome, device, told, over_at"

SCHEMA = (
    "CREATE TABLE calls (id TEXT PRIMARY KEY, reminder TEXT NOT NULL, guest TEXT NOT NULL, profile TEXT NOT NULL, "
    "identity TEXT, epoch TEXT, text TEXT NOT NULL, due INTEGER NOT NULL, until INTEGER NOT NULL, outcome TEXT, "
    "device TEXT, told TEXT NOT NULL DEFAULT '{}', over_at INTEGER)",
    "CREATE INDEX calls_guest ON calls (guest)",
    "CREATE INDEX calls_reminder ON calls (reminder)",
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


class Calls:
    """The rings of one ``guest_reminders.Store``. ``granted`` is its rule for whose a reminder still is."""

    def __init__(self, store: Any, granted: Callable[[Optional[guest_records.Guest], Any], bool]) -> None:
        self.store = store
        self.granted = granted

    def get(self, call_id: str) -> Optional[Call]:
        with self.store._read() as connection:
            row = None if connection is None else connection.execute(
                f"SELECT {_COLUMNS} FROM calls WHERE id=?", (call_id,)).fetchone()
        return _call(row) if row else None

    def outcome(self, call_id: str) -> Optional[str]:
        """How it stands now: None while it rings, also for one whose minute is over but isn't marked yet: missed."""
        call = self.get(call_id)
        if call is None or call.outcome is not None:
            return call and call.outcome
        return MISSED if self.store._now() >= call.until else None

    def followed(self, call: Call) -> bool:
        """Whether the same reminder rang again since: its push is in the place of this one's."""
        with self.store._read() as connection:
            return connection is not None and connection.execute(
                "SELECT 1 FROM calls WHERE reminder=? AND due>?", (call.reminder, call.due)).fetchone() is not None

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

    def note_told(self, call_id: str, told: dict) -> None:
        with self.store._write() as connection:
            connection.execute("UPDATE calls SET told=? WHERE id=?", (json.dumps(told), call_id))


def push_event(*, delivery_id: str, reminder: str, profile: str, bot_name: str, body: str, inbox: str, until: int,
               chat: str = "", over: Optional[str] = None) -> dict:
    """The push that rings, or the silent one that takes its place once it's over. The same slot, so one replaces
    the other."""
    turn = f"ring-over:{delivery_id}" if over else f"reminder:{delivery_id}"
    event = guest_push.event_for("response.ready", turn_id=turn, chat_id=chat, bot=profile, bot_name=bot_name,
                                 title=bot_name, body=body, inbox=inbox,
                                 level="passive" if over else "time-sensitive", slot=f"guest-reminder:{reminder}")
    event["ring"] = {"id": delivery_id, "until": until, **({"over": over} if over else {})}
    return event


def end_event(loop: Any, calls: Calls, call: Call, bot_name: str) -> dict:
    """The silent push that takes a ringing one's place. Its words only while the guest still has the bot."""
    over = (call.outcome or MISSED) if calls.granted(loop.records.get(call.guest), call) else WITHDRAWN
    return push_event(delivery_id=call.id, reminder=call.reminder, profile=call.profile, bot_name=bot_name,
                      body="This reminder was taken back." if over == WITHDRAWN else call.text,
                      inbox=loop.lane.identity().inbox, until=call.until, over=over)


def tell(loop: Any, calls: Calls, call: Call, bot_name: str) -> None:
    """Tells every device but the one that settled it. What went is noted, so another try sends only the rest."""
    guest = loop.records.get(call.guest)
    told = dict(call.told)
    if guest is None or not guest.active:
        calls.note_told(call.id, {**told, "all": 1})  # a guest who's gone has no devices to tell
        return
    rings = calls.store.rings_on(guest)
    event = end_event(loop, calls, call, bot_name)
    body = guest_protocol.ring_over_body(call.id, event["ring"]["over"])
    whole = True
    others = [device for device in guest.devices if device.id != call.device and device.id in rings]
    # Every open app first: a push can wait on its relay, and they'd ring on meanwhile.
    for device in others:
        if f"lane:{device.id}" not in told and (peer := loop.lane.peer(device.id)) is not None:
            try:
                loop.lane.send(peer, guest_protocol.RING_OVER, f"o.{call.id}", body)
                told[f"lane:{device.id}"] = 1
            except Exception as exc:  # noqa: BLE001 - the others still hear; this one is tried again
                whole = False
                logger.info("A reminder call's end not sent (%s)", getattr(exc, "code", type(exc).__name__))
    for device in others:
        if f"push:{device.id}" not in told and isinstance(device.push, dict) and device.push.get("e2e"):
            # One that rings since has taken this one's place on the phone, and stays.
            if calls.followed(call) or guest_push.send_one(loop, guest.id, device, event):
                told[f"push:{device.id}"] = 1
            else:
                whole = False
    calls.note_told(call.id, {**told, **({"all": 1} if whole else {})})
