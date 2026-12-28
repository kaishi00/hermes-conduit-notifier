"""A guest's reminders (guest access, stage 5): kept, fired and brought to their guest.

"Remind me to pick up the kids at five" is kept here, by the guest lane, and
never as a Hermes scheduled job. A job runs as the owner, with none of the
guest's rules, shows in the owner's Scheduled list, and what it can't deliver
goes to the owner. A reminder is only words with a time: no turn runs when it
comes round, nothing of it is ever the owner's, and with the plugin off it
stays silent.

``conduit-guests/reminders.db`` (owner only) holds them, each with the guest,
the bot and the grant it was made under. A reminder whose guest is gone or
revoked, or whose bot was taken away, goes, and giving the bot back later
doesn't bring it back (``granted``, the rule a queued turn keeps).

The process with the lane's lease fires them (``tick``, from the loop's
watcher). A due reminder becomes a delivery in one write, with the next time
it comes round, so a restart in between neither loses it nor sends it twice:
each way it goes carries an id made from the reminder and its time, which the
mailbox, the push relay and Hermes' chat note each take once. A delivery that
didn't reach every way is tried again for a day.

It reaches its guest's devices only (``deliver``):

- an envelope (``guest.reminder``) to each device, which its app shows;
- a sealed push to each device that turned notifications on;
- asked for as a message, a note in the guest's own chat with the bot, with no
  turn. Never in a chat the owner started: a chat of the guest's is made
  instead, once, and later ones go there too;
- asked for as a call, both of those ring on an app that can
  (``guest_reminder_calls``), if it's on time. Later than ``SAY_LATE_S`` it
  comes as a notification does;
- with no device that could be told, the same note, but only in the guest's own
  chat it was asked for in: whoever can read that one read the asking. No chat
  is made for it.

A host that was off sends one late: what happens once always, with the time it
was for, and what repeats only within ``REPEAT_LATE_S``.

Only codes and counts are logged, never a reminder's words.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import (cron_bot_chat, guest_chats, guest_lane, guest_ledger, guest_protocol, guest_push, guest_records,
               guest_reminder_calls as rings, guest_reminder_times as times, guest_turns, hermes_store, session_titles, sqlite_journal)

logger = logging.getLogger(__name__)

FILE_NAME = "reminders.db"
SCHEMA_VERSION = 2
MAX_PER_GUEST = 50
MAX_TEXT = 500
HOWS = ("notification", "message", "call")
# A repeating reminder later than this is skipped: the next one is on its way.
REPEAT_LATE_S = 3 * 3600
# A delivery later than this says the time it was for.
SAY_LATE_S = 5 * 60
GIVE_UP_S = 24 * 3600
RETRY_S = (15, 30, 60, 120, 300, 600)
SWEEP_S = 600.0
# How long a request already done, and a turn's time zone, are remembered.
REMEMBER_S = 2 * 86400
# How long the note waits for a turn running in the chat before the rest goes without it.
NOTE_WAIT_S = 8.0
NOTE_STEP_S = 1.0
# In a delivery's ``sent`` from just before a device is told: the app reads its list again as one arrives.
OUT = "out"
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")  # every one but a new line
_CLAIM = 50
_COLUMNS = "id, guest, profile, identity, epoch, chat, text, how, zone, start, repeat, next_at, paused, created_at, going"

_SCHEMA = """
CREATE TABLE reminders (
    id TEXT PRIMARY KEY, guest TEXT NOT NULL, profile TEXT NOT NULL, identity TEXT, epoch TEXT,
    chat TEXT NOT NULL, text TEXT NOT NULL, how TEXT NOT NULL, zone TEXT NOT NULL, start TEXT NOT NULL,
    repeat TEXT, next_at INTEGER, paused INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL,
    going INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX reminders_guest ON reminders (guest);
CREATE INDEX reminders_due ON reminders (paused, next_at);
CREATE TABLE deliveries (
    id TEXT PRIMARY KEY, reminder TEXT NOT NULL, guest TEXT NOT NULL, profile TEXT NOT NULL, identity TEXT,
    epoch TEXT, chat TEXT NOT NULL, text TEXT NOT NULL, how TEXT NOT NULL, zone TEXT NOT NULL,
    due INTEGER NOT NULL, made_at INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
    next_try INTEGER NOT NULL, sent TEXT NOT NULL DEFAULT '{}', repeats INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX deliveries_reminder ON deliveries (reminder);
CREATE INDEX deliveries_guest ON deliveries (guest);
CREATE TABLE devices (
    device TEXT PRIMARY KEY, guest TEXT NOT NULL, zone TEXT, shows INTEGER NOT NULL DEFAULT 0, at INTEGER NOT NULL
);
CREATE INDEX devices_guest ON devices (guest, at);
CREATE TABLE asked (guest TEXT NOT NULL, req TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (guest, req));
CREATE TABLE turn_zones (turn TEXT PRIMARY KEY, guest TEXT NOT NULL, zone TEXT NOT NULL, at INTEGER NOT NULL);
"""


# From 1: which devices ring, and the calls.
_FROM_1 = ("ALTER TABLE devices ADD COLUMN rings INTEGER NOT NULL DEFAULT 0", *rings.SCHEMA)


class ReminderError(Exception):
    """A reminder that can't be kept or changed: ``full``, ``gone``, ``past``, ``bad_*``, ``not_yours``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Reminder:
    id: str
    guest: str
    profile: str
    identity: Optional[str]
    epoch: Optional[str]
    chat: str
    text: str
    how: str
    zone: str
    start: str
    repeat: Optional[dict]
    next_at: Optional[int]
    paused: bool
    created_at: int
    going: bool = False  # it happens once, came due, and is on its way


@dataclass(frozen=True)
class Delivery:
    id: str
    reminder: str
    guest: str
    profile: str
    identity: Optional[str]
    epoch: Optional[str]
    chat: str
    text: str
    how: str
    zone: str
    due: int
    made_at: int
    tries: int
    sent: dict
    repeats: bool = False


def grant_of(guest: guest_records.Guest, profile: str) -> tuple[Optional[str], Optional[str]]:
    """What ties a reminder to the grant it was made under: the bot's own marker and the grant's epoch."""
    return dict(guest.identities).get(profile), dict(guest.grant_epochs).get(profile)


def granted(guest: Optional[guest_records.Guest], item: Any) -> bool:
    """Whether the guest still has the bot the reminder was made with, under the same grant."""
    return (guest is not None and guest.active and guest.id == item.guest and item.profile in guest.bots
            and item.profile not in guest.stale_bots and grant_of(guest, item.profile) == (item.identity, item.epoch))


def clean_text(value: Any) -> str:
    words = _CONTROL.sub(" ", value).strip() if isinstance(value, str) else ""
    if not words or len(words) > MAX_TEXT:
        raise ReminderError("bad_text")
    return words


def _reminder(row: tuple) -> Reminder:
    fields = list(row)
    fields[10] = json.loads(fields[10]) if fields[10] else None
    fields[12], fields[14] = bool(fields[12]), bool(fields[14])
    return Reminder(*fields)


class Store:
    def __init__(self, root: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(root) / guest_lane.DIRECTORY / FILE_NAME
        self.clock = clock
        self._lock = threading.RLock()

    def _now(self) -> int:
        return int(self.clock())

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self.path.exists():
                os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            try:
                sqlite_journal.apply(connection, self.path)
                connection.execute("BEGIN IMMEDIATE")
                try:
                    made = connection.execute("PRAGMA user_version").fetchone()[0]
                    if made < SCHEMA_VERSION:
                        for statement in (*(_SCHEMA.split(";") if made < 1 else ()), *_FROM_1):
                            if statement.strip():
                                connection.execute(statement)
                        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    yield connection
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
            finally:
                connection.close()

    @contextlib.contextmanager
    def _read(self) -> Iterator[Optional[sqlite3.Connection]]:
        """None with no reminder ever kept here. Raises sqlite3.Error when it can't be read."""
        if not self.path.exists():
            yield None
            return
        connection = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            made = connection.execute("PRAGMA user_version").fetchone()[0]
            if 0 < made < SCHEMA_VERSION:  # kept by an older plugin
                with self._write():
                    pass
            yield connection if made else None
        finally:
            connection.close()

    # Reminders ------------------------------------------------------------------------

    def add(self, guest: guest_records.Guest, profile: str, chat: str, *, text: Any, start: Any, zone: str,
            repeat: Any = None, how: Any = "notification", exact: Optional[int] = None) -> Reminder:
        """``exact``: the instant of one that happens once, when it's known better than its wall clock
        says ("in 20 minutes", in the hour the clocks repeat)."""
        text, start, repeat, how = self._checked(text, start, repeat, how)
        now = self._now()
        following = exact if exact is not None and repeat is None else self._following(start, zone, repeat, now)
        identity, epoch = grant_of(guest, profile)
        made = Reminder(secrets.token_hex(8), guest.id, profile, identity, epoch, chat, text, how, zone, start, repeat,
                        following, False, now)
        with self._write() as connection:
            held = [_reminder(row) for row in connection.execute(
                f"SELECT {_COLUMNS} FROM reminders WHERE guest=?", (guest.id,))]
            # One of a bot since taken away isn't theirs any more, swept yet or not.
            if sum(granted(guest, r) for r in held) >= MAX_PER_GUEST:
                raise ReminderError("full")
            self._put(connection, made)
        return made

    @staticmethod
    def _checked(text: Any, start: Any, repeat: Any, how: Any) -> tuple[str, str, Optional[dict], str]:
        if how not in HOWS:
            raise ReminderError("bad_how")
        try:
            start = times.check_start(start)
            return clean_text(text), start, times.check_repeat(repeat, start), how
        except times.TimeError as exc:
            raise ReminderError(exc.code) from None

    @staticmethod
    def _following(start: str, zone: str, repeat: Optional[dict], now: int, *, far: bool = False) -> int:
        following = times.next_after(start, zone, repeat, now)
        if following is None:
            raise ReminderError("past")
        if not far and following > now + times.MAX_YEARS * 366 * 86400:
            raise ReminderError("too_far")
        return following

    @staticmethod
    def _put(connection: sqlite3.Connection, r: Reminder) -> None:
        connection.execute(
            f"INSERT OR REPLACE INTO reminders ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r.id, r.guest, r.profile, r.identity, r.epoch, r.chat, r.text, r.how, r.zone, r.start,
             json.dumps(r.repeat) if r.repeat else None, r.next_at, int(r.paused), r.created_at,
             int(r.going)))

    def of(self, guest: guest_records.Guest) -> list[Reminder]:
        """The guest's reminders on the bots they still have, the soonest first and the paused last.
        One that happens once is left out as soon as it's going out (``OUT``)."""
        with self._read() as connection:
            rows = [] if connection is None else connection.execute(
                f"SELECT {_COLUMNS} FROM reminders WHERE guest=? ORDER BY paused, next_at, created_at",
                (guest.id,)).fetchall()
            going = set() if connection is None else {row[0] for row in connection.execute(
                "SELECT reminder, sent FROM deliveries WHERE guest=?", (guest.id,)) if json.loads(row[1]).get(OUT)}
        return [r for r in map(_reminder, rows)
                if granted(guest, r) and not (r.going and r.id in going)]

    def _edit(self, guest: guest_records.Guest, reminder_id: Any,
              change: Callable[[Reminder], Optional[Reminder]], req: Optional[str] = None,
              *, stops: bool = False) -> Optional[Reminder]:
        """``change`` on the guest's own reminder, in one write; another's, or one that's gone, is ``gone``.
        A request (``req``) that comes again changes nothing: what was done since on another device stands."""
        with self._write() as connection:
            if req is not None:
                if connection.execute("SELECT 1 FROM asked WHERE guest=? AND req=?", (guest.id, req)).fetchone():
                    return None
                connection.execute("INSERT INTO asked (guest, req, at) VALUES (?,?,?)", (guest.id, req, self._now()))
            row = connection.execute(f"SELECT {_COLUMNS} FROM reminders WHERE id=? AND guest=?",
                                     (str(reminder_id), guest.id)).fetchone()
            found = _reminder(row) if row else None
            if found is None and stops and rings.withdraw(connection, str(reminder_id), guest.id, self._now()):
                return None  # one that happens once is gone as soon as it went out, and its ring stops
            if found is None or not granted(guest, found):
                raise ReminderError("gone")
            changed = change(found)
            if changed is not None and (changed.paused or changed.next_at != found.next_at):
                changed = replace(changed, going=False)
            elif changed is not None and (changed.text, changed.how) != (found.text, found.how):
                # What's still to go says it the new way. What its chat or a device already has stays as it was.
                for out, sent in connection.execute("SELECT id, sent FROM deliveries WHERE reminder=? AND guest=?",
                                                    (found.id, guest.id)).fetchall():
                    gone = json.loads(sent)
                    if not gone.get(OUT) and "chat" not in gone:
                        connection.execute("UPDATE deliveries SET text=?, how=? WHERE id=?",
                                           (changed.text, changed.how, out))
                    elif found.going:
                        raise ReminderError("going")  # it goes once this has: the change would be lost
            if changed is None or changed.paused or changed.next_at != found.next_at:
                # What's on its way and hasn't reached them yet goes with it.
                connection.execute("DELETE FROM deliveries WHERE reminder=? AND guest=?", (found.id, guest.id))
                rings.withdraw(connection, found.id, guest.id, self._now())
            if changed is None:
                connection.execute("DELETE FROM reminders WHERE id=?", (found.id,))
            else:
                self._put(connection, changed)
            return changed

    def update(self, guest: guest_records.Guest, reminder_id: Any, *, text: Any = None, start: Any = None,
               repeat: Any = ..., how: Any = None, zone: Optional[str] = None,
               exact: Optional[int] = None) -> Reminder:
        now = self._now()

        def change(old: Reminder) -> Reminder:
            words, begins, again, way = self._checked(
                old.text if text is None else text, old.start if start is None else start,
                old.repeat if repeat is ... else repeat, old.how if how is None else how)
            where = zone if zone and start is not None else old.zone
            if (begins, again, where) == (old.start, old.repeat, old.zone):
                return replace(old, text=words, how=way)
            following = exact if exact is not None and again is None else self._following(begins, where, again, now)
            return replace(old, text=words, how=way, start=begins, repeat=again, zone=where, next_at=following)

        return self._edit(guest, reminder_id, change)  # type: ignore[return-value]

    def pause(self, guest: guest_records.Guest, reminder_id: Any, *, req: Optional[str] = None) -> Reminder:
        return self._edit(guest, reminder_id, lambda old: replace(old, paused=True), req)  # type: ignore[return-value]

    def resume(self, guest: guest_records.Guest, reminder_id: Any, *, req: Optional[str] = None) -> Reminder:
        """On again from its next time; ``past`` for one whose only time went by while it was paused."""
        now = self._now()

        def change(old: Reminder) -> Reminder:
            if not old.paused:
                return old
            if old.repeat is None and old.next_at is not None and old.next_at > now:
                return replace(old, paused=False)
            # However far off: it was kept before, and a repeat of many years goes on as it was.
            return replace(old, paused=False, next_at=self._following(old.start, old.zone, old.repeat, now, far=True))

        return self._edit(guest, reminder_id, change, req)  # type: ignore[return-value]

    def delete(self, guest: guest_records.Guest, reminder_id: Any, *, req: Optional[str] = None) -> None:
        self._edit(guest, reminder_id, lambda _old: None, req, stops=True)

    def moved(self, reminder_id: str, chat: str) -> None:
        """The chat of the guest's its messages go in from now on."""
        with self._write() as connection:
            connection.execute("UPDATE reminders SET chat=? WHERE id=?", (chat, reminder_id))

    def drop(self, reminder_id: str) -> None:
        with self._write() as connection:
            connection.execute("DELETE FROM reminders WHERE id=?", (reminder_id,))
            connection.execute("DELETE FROM deliveries WHERE reminder=?", (reminder_id,))
            connection.execute("DELETE FROM calls WHERE reminder=?", (reminder_id,))
            connection.execute("DELETE FROM places WHERE reminder=?", (reminder_id,))

    def forget_guest(self, guest_id: str) -> None:
        if not self.path.exists():
            return
        with self._write() as connection:
            for table in ("reminders", "deliveries", "devices", "asked", "turn_zones", "calls", "places"):
                connection.execute(f"DELETE FROM {table} WHERE guest=?", (guest_id,))

    def drop_ungranted(self, guests: dict[str, guest_records.Guest]) -> int:
        """Deletes what no grant holds any more: a guest gone or revoked, a bot taken away. Returns how many."""
        if not self.path.exists():
            return 0
        with self._write() as connection:
            rows = [_reminder(row) for row in connection.execute(f"SELECT {_COLUMNS} FROM reminders")]
            gone = [r.id for r in rows if not granted(guests.get(r.guest), r)]
            connection.executemany("DELETE FROM reminders WHERE id=?", [(i,) for i in gone])
            for table in ("asked", "turn_zones"):
                connection.execute(f"DELETE FROM {table} WHERE at<?", (self._now() - REMEMBER_S,))
            rings.sweep(connection, self._now())
            known = {row[0] for row in connection.execute("SELECT DISTINCT guest FROM devices")}
            connection.executemany("DELETE FROM devices WHERE guest=?", [(g,) for g in known - set(guests)])
        return len(gone)

    # Devices --------------------------------------------------------------------------

    def note_device(self, guest_id: str, device_id: str, zone: Any = None, *, shows: bool = False,
                    can_ring: bool = False) -> None:
        """The time zone a device says it's in, and whether its app shows reminders and rings for one.
        Written when any changes; an app put back to an older version stops ringing."""
        zone = times.zone_name(zone)
        if zone is None and not shows:
            return
        with self._read() as connection:
            row = None if connection is None else connection.execute(
                "SELECT zone, shows, rings FROM devices WHERE device=? AND guest=?", (device_id, guest_id)).fetchone()
            newest = None if connection is None else connection.execute(
                "SELECT device FROM devices WHERE guest=? AND zone IS NOT NULL ORDER BY at DESC, rowid DESC LIMIT 1",
                (guest_id,)).fetchone()
        old_zone, old_shows, old_rings = row or (None, 0, 0)
        if row and (zone or old_zone) == old_zone and bool(old_shows) >= shows and bool(old_rings) == can_ring \
                and newest == (device_id,):
            return
        with self._write() as connection:
            connection.execute("INSERT OR REPLACE INTO devices (device, guest, zone, shows, at, rings) VALUES (?,?,?,?,?,?)",
                               (device_id, guest_id, zone or old_zone, int(shows or bool(old_shows)), self._now(),
                                int(can_ring)))

    def zone_of(self, guest_id: str) -> Optional[str]:
        """The time zone of the device the guest last wrote from."""
        with self._read() as connection:
            row = None if connection is None else connection.execute(
                "SELECT zone FROM devices WHERE guest=? AND zone IS NOT NULL ORDER BY at DESC, rowid DESC LIMIT 1",
                (guest_id,)).fetchone()
        return row[0] if row else None

    def note_turn_zone(self, turn_id: str, guest_id: str, zone: Any) -> None:
        """Where the message a turn answers was written from: what "at five" in it means, whatever another
        device of theirs says before the bot gets to it. A turn sent again keeps the first."""
        zone = times.zone_name(zone)
        if zone is not None:
            with self._write() as connection:
                connection.execute("INSERT OR IGNORE INTO turn_zones (turn, guest, zone, at) VALUES (?,?,?,?)",
                                   (turn_id, guest_id, zone, self._now()))

    def zone_for(self, guest_id: str, turn_id: str) -> Optional[str]:
        with self._read() as connection:
            row = None if connection is None else connection.execute(
                "SELECT zone FROM turn_zones WHERE turn=? AND guest=?", (turn_id, guest_id)).fetchone()
        return row[0] if row else self.zone_of(guest_id)

    def shows_on(self, guest_id: str) -> frozenset[str]:
        with self._read() as connection:
            return frozenset() if connection is None else frozenset(row[0] for row in connection.execute(
                "SELECT device FROM devices WHERE guest=? AND shows=1", (guest_id,)))

    def rings_on(self, guest: guest_records.Guest) -> frozenset[str]:
        """Their devices whose app rings. Never one another device let in (their Watch): iOS shows it the
        iPhone's notification, and an answer there would speak on neither."""
        own = {d.id for d in guest.devices if d.parent is None}
        with self._read() as connection:
            return frozenset() if connection is None else frozenset(row[0] for row in connection.execute(
                "SELECT device FROM devices WHERE guest=? AND rings=1", (guest.id,)) if row[0] in own)

    # Firing ---------------------------------------------------------------------------

    def claim_due(self) -> int:
        """Turns every due reminder into a delivery and moves it on to its next
        time, in one write. One that happens once stays, marked ``going``, until
        it's delivered: its guest can still see and stop it. Returns how many."""
        now = self._now()
        with self._read() as connection:
            if connection is None or connection.execute(
                    "SELECT 1 FROM reminders WHERE paused=0 AND going=0 AND next_at<=? LIMIT 1", (now,)).fetchone() is None:
                return 0
        claimed = 0
        with self._write() as connection:
            for row in connection.execute(
                    f"SELECT {_COLUMNS} FROM reminders WHERE paused=0 AND going=0 AND next_at<=? ORDER BY next_at LIMIT ?",
                    (now, _CLAIM)).fetchall():
                r = _reminder(row)
                due = times.last_until(r.start, r.zone, r.repeat, r.next_at or now, now)
                if r.repeat is None or now - due <= REPEAT_LATE_S:
                    connection.execute(
                        "INSERT OR IGNORE INTO deliveries (id, reminder, guest, profile, identity, epoch, chat, text, "
                        "how, zone, due, made_at, next_try, repeats) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"{r.id}.{due}", r.id, r.guest, r.profile, r.identity, r.epoch, r.chat, r.text, r.how, r.zone,
                         due, now, now, int(r.repeat is not None)))
                    claimed += 1
                if r.repeat is None:
                    connection.execute("UPDATE reminders SET going=1 WHERE id=?", (r.id,))
                else:
                    connection.execute("UPDATE reminders SET next_at=? WHERE id=?",
                                       (times.next_after(r.start, r.zone, r.repeat, now), r.id))
        return claimed

    def waiting(self) -> list[Delivery]:
        """The deliveries whose turn it is to be tried."""
        with self._read() as connection:
            rows = [] if connection is None else connection.execute(
                "SELECT id, reminder, guest, profile, identity, epoch, chat, text, how, zone, due, made_at, tries, sent, repeats "
                "FROM deliveries WHERE next_try<=? ORDER BY due LIMIT ?", (self._now(), _CLAIM)).fetchall()
        return [Delivery(*row[:13], json.loads(row[13]), bool(row[14])) for row in rows]

    def words_of(self, delivery_id: str) -> Optional[str]:
        """What a delivery says now, None once its guest deleted the reminder or left."""
        with self._read() as connection:
            found = None if connection is None else connection.execute(
                "SELECT text FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
        return found[0] if found else None

    def going_out(self, delivery_id: str, sent: dict) -> Optional[str]:
        """Marks a delivery ``OUT`` and answers its words, in one write: none can change between the two.
        None once it's no longer to go. One that rings (``ring`` in ``sent``) starts to in the same write."""
        sent[OUT] = 1
        with self._write() as connection:
            found = connection.execute(
                "SELECT id, reminder, guest, profile, identity, epoch, chat, text, how, zone, due, made_at, tries "
                "FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
            connection.execute("UPDATE deliveries SET sent=? WHERE id=?", (json.dumps(sent), delivery_id))
            if found and sent.get("ring"):
                rings.begin(connection, Delivery(*found, sent), found[7], sent["ring"])
        return found[7] if found else None

    def not_out(self, delivery_id: str, sent: dict) -> None:
        """Nothing that could show it was told: theirs to see and change again, so a ring is set anew too."""
        sent[OUT] = 0
        sent.pop("ring", None)
        with self._write() as connection:
            connection.execute("UPDATE deliveries SET sent=? WHERE id=?", (json.dumps(sent), delivery_id))
            rings.unbegin(connection, delivery_id)

    def note_sent(self, delivery_id: str, sent: dict) -> None:
        with self._write() as connection:
            connection.execute("UPDATE deliveries SET sent=? WHERE id=?", (json.dumps(sent), delivery_id))

    def settle(self, delivery: Delivery, *, done: bool) -> None:
        """Drops a delivery that's done or a day old, else sets its next try."""
        now = self._now()
        with self._write() as connection:
            if done or now - delivery.made_at >= GIVE_UP_S:
                connection.execute("DELETE FROM deliveries WHERE id=?", (delivery.id,))
                # One that happens once was only waiting for this. Paused or moved meanwhile, it stays.
                connection.execute("DELETE FROM reminders WHERE id=? AND going=1", (delivery.reminder,))
            else:
                wait = RETRY_S[min(delivery.tries, len(RETRY_S) - 1)]
                connection.execute("UPDATE deliveries SET tries=tries+1, next_try=? WHERE id=?",
                                   (now + wait, delivery.id))


# --- On the wire ------------------------------------------------------------------------


def row(r: Reminder) -> dict:
    """A reminder as its guest's Reminders screen reads it."""
    return {"id": r.id, "bot": r.profile, "text": r.text, "how": r.how, "at": None if r.paused else r.next_at,
            "zone": r.zone, "start": r.start, "repeat": r.repeat, "paused": r.paused}


def owner_jobs(home: Any, guest: guest_records.Guest) -> list[dict]:
    """The bot's own scheduled jobs, which a Shared guest sees by name and next
    time only: never what a job says or does, and nothing at all for a Private guest."""
    if guest.mode != "shared":
        return []
    found: list[dict] = []
    for bot in guest.live_bots:
        for job in _jobs(guest_chats._profile_home(home, bot)):
            name, paused = job.get("name"), job.get("state") == "paused"
            at = _instant(job.get("next_run_at"))
            if not isinstance(name, str) or not name.strip() or (at is None and not paused) \
                    or (not paused and (not job.get("enabled", True) or job.get("state") == "completed")):
                continue
            found.append({"bot": bot, "name": " ".join(name.split())[:80], "at": None if paused else at,
                          "paused": paused})
    found.sort(key=lambda job: (job["paused"], job["at"] or 0, job["name"]))
    return found[:MAX_PER_GUEST]


def _jobs(home: Path) -> list[dict]:
    try:
        data = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    return [job for job in jobs if isinstance(job, dict)] if isinstance(jobs, list) else []


def _instant(value: Any) -> Optional[int]:
    from datetime import datetime

    try:
        return int(datetime.fromisoformat(str(value)).timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


# --- Firing -----------------------------------------------------------------------------


class Clockwork:
    """One loop's reminders: ``tick`` from its watcher while it holds the lease."""

    def __init__(self, loop: Any) -> None:
        self.loop = loop
        self.store = Store(loop.root, clock=loop.clock)
        self.calls = rings.Calls(self.store, granted)
        self._out: set[str] = set()
        self._guard = threading.Lock()
        self._told_at: dict[str, float] = {}
        self._swept_at: Optional[float] = None

    def tick(self) -> int:
        """Claims what's due and starts what waits, off this thread. Returns how many started."""
        if not self.loop.holding() or not self.store.path.exists():
            return 0
        if self._swept_at is None or time.monotonic() - self._swept_at >= SWEEP_S:
            self._swept_at = time.monotonic()
            self.store.drop_ungranted({guest.id: guest for guest in self.loop.records.all()})
        self.store.claim_due()
        started = 0
        for delivery in self.store.waiting():
            with self._guard:
                if delivery.id in self._out:
                    continue
                self._out.add(delivery.id)
            started += 1
            self.loop.run_reminder(f"reminder-{delivery.id}", lambda d=delivery: self._deliver(d))
        self.calls.end_due(self.loop.records.get)
        self.tell_ended()
        return started

    def tell_ended(self) -> None:
        """Tells the other devices of each call that's over, off this thread and one try at a time."""
        for call in self.calls.to_tell():
            key = f"ring-over:{call.id}"
            with self._guard:
                if key in self._out or time.monotonic() < self._told_at.get(key, 0.0):
                    continue
                self._out.add(key)
            self.loop.run_reminder(key, lambda c=call, k=key: self._tell(c, k))

    def _tell(self, call: rings.Call, key: str) -> None:
        try:
            if self.loop.holding():
                rings.tell(self.loop, self.calls, call,
                           session_titles._bot_name(guest_chats._profile_home(self.loop.home, call.profile)))
        except Exception as exc:  # noqa: BLE001 - tried again at a later look
            logger.warning("A reminder call's end wasn't told (%s)", getattr(exc, "code", type(exc).__name__))
        finally:
            with self._guard:
                self._out.discard(key)
                self._told_at = {k: at for k, at in self._told_at.items() if at > time.monotonic()}
                self._told_at[key] = time.monotonic() + RETRY_S[0]

    def _deliver(self, delivery: Delivery) -> None:
        try:
            if self.loop.holding():
                self.store.settle(delivery, done=deliver(self.loop, self.store, delivery))
        except Exception as exc:  # noqa: BLE001 - tried again later, or by the next holder
            logger.warning("A guest's reminder didn't go (%s)", getattr(exc, "code", type(exc).__name__))
            with contextlib.suppress(Exception):
                self.store.settle(delivery, done=False)
        finally:
            with self._guard:
                self._out.discard(delivery.id)


def deliver(loop: Any, store: Store, delivery: Delivery) -> bool:
    """Brings one due reminder to its guest's devices. True when there's
    nothing left to do for it: it went every way it should, or it's no longer
    the guest's to get. What went is noted as it goes, so a try after a restart
    sends only the rest."""
    guest = loop.records.get(delivery.guest)
    if not granted(guest, delivery):
        logger.info("A due reminder dropped: its guest no longer has the bot")
        return True
    if delivery.repeats and loop.clock() - delivery.due > REPEAT_LATE_S:
        return True  # the next one is on its way
    if delivery.profile in guest.unavailable_bots:
        return False
    sent = dict(delivery.sent)

    def note(**more: Any) -> None:
        sent.update(more)
        store.note_sent(delivery.id, sent)

    pushes = [d for d in guest.devices if isinstance(d.push, dict) and d.push.get("e2e")]
    reached = bool(pushes) or any(d.id in store.shows_on(guest.id) for d in guest.devices)
    written = delivery.how == "message" or not reached
    if "chat" not in sent and written:
        try:
            chat = _post(loop, store, guest, delivery, sent, note)
        except Exception as exc:  # noqa: BLE001 - the devices still hear now; the message is tried again
            logger.info("A guest's reminder not written into a chat (%s)", getattr(exc, "code", type(exc).__name__))
            chat = None
        if chat:
            note(chat=chat)
    if not _still(loop, store, delivery):  # posting may have outlasted the grant, or the guest stopped it
        return True
    # Fixed at the first send: an envelope sent again under its id has to say the same.
    if "told" not in sent:
        note(told=sent.get("chat") or "")
    now = loop.clock()
    bot_name = session_titles._bot_name(guest_chats._profile_home(loop.home, delivery.profile))
    # Rings only on time, and only once: a try after a restart keeps the ring the first one set.
    if "ring" not in sent:
        on_time = delivery.how == "call" and now - delivery.due <= SAY_LATE_S and bool(store.rings_on(guest))
        sent["ring"] = int(now) + rings.RING_S if on_time else 0
    # A Hermes that can't take the message is no reason to wait, once a device was told.
    finished = "chat" in sent or not written or (reached and not can_post())
    words = store.going_out(delivery.id, sent)
    if words is None:
        return True
    delivery = replace(delivery, text=words)
    ring, calls = sent["ring"], loop.reminders.calls
    over = calls.outcome(delivery.id) if ring else None  # settled on one device while another still waited to be told
    body = guest_protocol.reminder_body(delivery.id, delivery.profile, delivery.text, delivery.due, sent["told"] or None,
                                        ring=ring or None, over=over)
    # One that doesn't ring gets the reminder as it always came.
    ringing = store.rings_on(guest) if ring else frozenset()
    plain = {key: value for key, value in body.items() if key != "ring"}
    for device in guest.devices:
        if device.parent is not None:
            continue  # a Watch: its iPhone is told, and one opened later would show it a second time
        if f"lane:{device.id}" in sent:
            continue
        peer = loop.lane.peer(device.id)
        if peer is None:
            continue
        try:
            loop.lane.send(peer, guest_protocol.REMINDER, guest_protocol.reminder_id(delivery.id),
                           body if device.id in ringing else plain)
            note(**{f"lane:{device.id}": 1})
        except Exception as exc:  # noqa: BLE001 - the others still hear; this one is tried again
            finished = False
            logger.info("A reminder's envelope not sent (%s)", getattr(exc, "code", type(exc).__name__))
    said = _said(delivery, now)
    event = guest_push.event_for("response.ready", turn_id=f"reminder:{delivery.id}", chat_id=sent["told"],
                                 bot=delivery.profile, bot_name=bot_name, title=bot_name, body=said,
                                 inbox=loop.lane.identity().inbox, level="time-sensitive",
                                 slot=f"guest-reminder:{delivery.reminder}")
    ring_event = event
    if ring:
        ring_event = rings.push_event(delivery_id=delivery.id, reminder=delivery.reminder, profile=delivery.profile,
                                      bot_name=bot_name, body=said, inbox=loop.lane.identity().inbox, until=ring,
                                      chat=sent["told"])
    for device in pushes:
        if f"push:{device.id}" in sent:
            continue
        with calls.slot(delivery.reminder, device.id):
            # As it stands for each: a push before this one can take a while, and someone answers meanwhile.
            over = calls.outcome(delivery.id) if ring else None
            if over == rings.WITHDRAWN or (device.id in ringing and over in (rings.ANSWERED, rings.DECLINED)) \
                    or calls.passed(delivery.reminder, delivery.due, device.id, coming=True):
                # Nothing left to say, or its next time says it. A phone that can't ring still gets its reminder.
                note(**{f"push:{device.id}": 1})
                continue
            # Its minute is over: the reminder it is anyway, never a ring.
            rang = device.id in ringing and over is None and loop.clock() < ring
            # Before it goes, for a restart meanwhile: it may ring there, to be answered and ended like any other.
            first = rang and f"maybe:{device.id}" not in sent
            if first:
                note(**{f"maybe:{device.id}": 1})
            before = calls.start_push(delivery, device.id, rings=rang, can_ring=device.id in ringing)
            went = guest_push.send_one(loop, guest.id, device, ring_event if rang else event)
            if went:
                note(**{f"push:{device.id}": 1})
            else:
                finished = False
            if went is False:
                calls.undo_push(delivery, device.id, before)
                if first:
                    del sent[f"maybe:{device.id}"]
                    note()
            elif rang:
                calls.note(delivery.id, {f"late:{device.id}": None if went else int(loop.clock())})
        if rang and (call := calls.get(delivery.id)) is not None:
            rings.push_end(loop, calls, call, device, bot_name)  # settled while this was on its way
    showing = store.shows_on(guest.id)
    if not finished and "chat" not in sent and not any(
            f"push:{d.id}" in sent or f"maybe:{d.id}" in sent or (d.id in showing and f"lane:{d.id}" in sent) for d in guest.devices):
        store.not_out(delivery.id, sent)
    if finished:
        logger.info("A guest's reminder went to %d devices (%d by push)", len(guest.devices), len(pushes))
    return finished


def _said(delivery: Delivery, now: float) -> str:
    """The words, with the time they were for when that's a while ago, and the day when it was another."""
    if now - delivery.due <= SAY_LATE_S:
        return delivery.text
    today = times.local(now, delivery.zone).date() == times.local(delivery.due, delivery.zone).date()
    return f"{delivery.text} ({(times.clock if today else times.words)(delivery.due, delivery.zone)})"


def _still(loop: Any, store: Store, delivery: Delivery) -> bool:
    return store.words_of(delivery.id) is not None and granted(loop.records.get(delivery.guest), delivery)


# --- The note in the chat -----------------------------------------------------------------


def can_post() -> bool:
    return hermes_store.can("append_completion_note")


def _post(loop: Any, store: Store, guest: guest_records.Guest, delivery: Delivery, sent: dict,
          note: Callable[..., None]) -> Optional[str]:
    """The reminder as a note in the guest's own chat with the bot, no turn.
    The chat's id, None when it couldn't be written now."""
    if not can_post() or not _still(loop, store, delivery):
        return None
    home = loop.profile_home(delivery.profile)
    chat_id = sent.get("made") or delivery.chat
    if not _own_chat(loop, guest, delivery.profile, chat_id):
        if delivery.how != "message":
            return None  # nobody asked for a message: no chat is made to put their words in
        endpoint = guest_turns.api_endpoint(home, delivery.profile)
        asked_in = loop.ledger.chat(delivery.chat)
        # What was asked for in private stays private, whatever the guest's chats are now.
        private = asked_in is not None and asked_in.started_by == guest.id and asked_in.mode == "private"
        chat_id = guest_turns.create_chat(*endpoint, guest_id=guest.id)
        try:
            loop.ledger.add_chat(guest_ledger.Chat(chat_id, delivery.profile, guest.id,
                                                   "private" if private else guest.mode, int(loop.clock()),
                                                   profile_identity=delivery.identity))
        except Exception:
            guest_turns.delete_chat(*endpoint, chat_id)
            raise
        # Before anything is written in it: a try after a restart, and the next time it comes, go there too.
        note(made=chat_id)
        store.moved(delivery.reminder, chat_id)
    until = time.monotonic() + NOTE_WAIT_S
    # Asked again between waits: they may stop it, or change its words, while a turn runs there.
    while _still(loop, store, delivery) and (words := store.words_of(delivery.id)) is not None:
        text = guest_chats.reminder_note(guest.name, _said(replace(delivery, text=words), loop.clock()))
        if cron_bot_chat.write_note(home, chat_id, text, f"conduit-guest-reminder:{delivery.id}",
                                    in_process=lambda _home: False, marks={guest_turns.REMINDER_MARK: True},
                                    wait_s=NOTE_STEP_S) is None:
            return chat_id
        if time.monotonic() >= until:
            break
    logger.info("A guest's reminder waits to be written into its chat")
    return None


def _own_chat(loop: Any, guest: guest_records.Guest, profile: str, chat_id: str) -> bool:
    """Whether it's a chat this guest started with this bot, and it's still there."""
    from . import guest_rules  # its tool rules load more of the plugin than the reminders need

    chat = loop.ledger.chat(chat_id)
    return (chat is not None and chat.profile == profile and chat.started_by == guest.id
            and guest_chats.can_see(guest, chat, None, loop.ledger)
            and guest_rules._session_row(loop.profile_home(profile), chat_id) is not None)
