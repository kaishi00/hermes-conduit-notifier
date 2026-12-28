"""A guest's own calendar, reminders and location (guest access, stage 6): asked and answered.

A guest may let a bot shared with them read their phone's calendar, Apple
Reminders or location. The bot asks with ``conduit_guest_phone``
(guest_phone_tool), only in that guest's running turn, and only the device
that sent the turn is asked: never another of theirs, another guest's or the
owner's. What a device answers for comes with each message (``phone``); the
switches live on the device, which decides again for every ask.

``conduit-guests/phone.db`` (owner only) holds which device sent a turn, what
it offered and the grant it was under, and an answer from when the device
gives it until the tool takes it. The lane may read its inbox in another
process than the one the tool runs in, so they meet here.

An ask is over once its turn ends, is stopped, its time is up, or its guest,
device or grant goes (``live``). That is read before asking, while waiting,
when an answer comes and again before the bot gets it, so an answer that was
on its way when access ended reaches nobody.

Only codes are logged, never what was asked for or answered.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import guest_lane, guest_ledger, guest_protocol, guest_records, guest_reminders

FILE_NAME = "phone.db"
SCHEMA_VERSION = 1
# How long a guest has to answer, their sheet included.
WAIT_S = 90
POLL_S = 0.3
# How often a waiting ask looks whether the guest still has the bot.
CHECK_S = 1.0
# What a turn's device offered is kept this long; an answer nobody took, a minute past its ask.
REMEMBER_S = 2 * 86400
LEFT_S = 60

_SCHEMA = """
CREATE TABLE turns (
    turn TEXT PRIMARY KEY, guest TEXT NOT NULL, device TEXT NOT NULL, profile TEXT NOT NULL, identity TEXT,
    epoch TEXT, chat TEXT NOT NULL, offers TEXT NOT NULL, at INTEGER NOT NULL
);
CREATE INDEX turns_guest ON turns (guest);
CREATE TABLE asks (
    id TEXT PRIMARY KEY, turn TEXT NOT NULL, guest TEXT NOT NULL, device TEXT NOT NULL, kind TEXT NOT NULL,
    until INTEGER NOT NULL, answer TEXT
);
CREATE INDEX asks_guest ON asks (guest);
"""


class PhoneError(Exception):
    """An ask that got nothing: the device's code, or ``no_answer``, ``over``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Sender:
    """The device a turn came from, under the grant it was sent with (``guest_reminders.granted`` reads it)."""

    turn: str
    guest: str
    device: str
    profile: str
    identity: Optional[str]
    epoch: Optional[str]
    chat: str
    offers: tuple[str, ...]


class Store:
    def __init__(self, root: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(root) / guest_lane.DIRECTORY / FILE_NAME
        self.clock = clock
        self._lock = threading.RLock()

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self.path.exists():
                os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            try:
                # Not the write-ahead log the other stores use: it would keep an answer after it's taken.
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute("PRAGMA secure_delete=ON")
                connection.execute("BEGIN IMMEDIATE")
                try:
                    if connection.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
                        for statement in _SCHEMA.split(";"):
                            if statement.strip():
                                connection.execute(statement)
                        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    now = int(self.clock())
                    connection.execute("DELETE FROM asks WHERE until<?", (now - LEFT_S,))
                    connection.execute("DELETE FROM turns WHERE at<?", (now - REMEMBER_S,))
                    yield connection
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
            finally:
                connection.close()

    @contextlib.contextmanager
    def _read(self) -> Iterator[Optional[sqlite3.Connection]]:
        """None with nothing ever kept here. Raises sqlite3.Error when it can't be read."""
        if not self.path.exists():
            yield None
            return
        connection = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            yield connection if connection.execute("PRAGMA user_version").fetchone()[0] else None
        finally:
            connection.close()

    def note_turn(self, guest: guest_records.Guest, device: str, turn: guest_ledger.Turn, offers: list[str]) -> None:
        identity, epoch = guest_reminders.grant_of(guest, turn.profile)
        with self._write() as connection:
            connection.execute("INSERT OR REPLACE INTO turns VALUES (?,?,?,?,?,?,?,?,?)",
                               (turn.id, guest.id, device, turn.profile, identity, epoch, turn.chat_id,
                                json.dumps(offers), int(self.clock())))

    def sender(self, turn: str) -> Optional[Sender]:
        with self._read() as connection:
            row = None if connection is None else connection.execute(
                "SELECT turn, guest, device, profile, identity, epoch, chat, offers FROM turns WHERE turn=? AND device!=''",
                (turn,)).fetchone()
        return Sender(*row[:7], offers=tuple(json.loads(row[7]))) if row else None

    def stopped(self, turn: str) -> bool:
        """Whether a turn that could ask was stopped (``end_turn``)."""
        with self._read() as connection:
            return connection is not None and connection.execute(
                "SELECT 1 FROM turns WHERE turn=? AND device=''", (turn,)).fetchone() is not None

    def open(self, sender: Sender, kind: str) -> tuple[str, int]:
        """A new ask's id, and until when it may be answered."""
        ask, until = secrets.token_hex(16), int(self.clock()) + WAIT_S
        with self._write() as connection:
            # Only while the turn's row stands: a Stop empties it, a revoke or a removal takes it.
            made = connection.execute("INSERT INTO asks SELECT ?,turn,guest,device,?,?,NULL FROM turns WHERE turn=? AND device!=''",
                                      (ask, kind, until, sender.turn)).rowcount
        if made != 1:
            raise PhoneError("over")
        return ask, until

    def end_turn(self, turn: str) -> None:
        """A turn was stopped: nothing more is asked or taken for it, whatever Hermes says of its run.
        Its row stays, empty, so the tool can say why."""
        if self.path.exists():
            with self._write() as connection:
                connection.execute("DELETE FROM asks WHERE turn=?", (turn,))
                connection.execute("UPDATE turns SET guest='', device='', profile='', identity='', chat='', offers='[]' "
                                   "WHERE turn=?", (turn,))

    def sweep(self) -> None:
        """Deletes an ask whose time is long up: a tool that died waiting never closed it."""
        with self._read() as connection:
            left = connection is not None and connection.execute(
                "SELECT 1 FROM asks WHERE until<? LIMIT 1", (int(self.clock()) - LEFT_S,)).fetchone()
        if left:
            with self._write():
                pass

    def asked(self, ask: str, guest: str, device: str) -> Optional[tuple[str, str]]:
        """The turn and kind of an ask this very device still owes an answer."""
        with self._read() as connection:
            return None if connection is None else connection.execute(
                "SELECT turn, kind FROM asks WHERE id=? AND guest=? AND device=? AND answer IS NULL AND until>?",
                (ask, guest, device, int(self.clock()))).fetchone()

    def answer(self, ask: str, guest: str, device: str, answer: dict) -> bool:
        """Keeps the first answer, from the device that was asked, in time. False for any other."""
        with self._write() as connection:
            return connection.execute(
                "UPDATE asks SET answer=? WHERE id=? AND guest=? AND device=? AND answer IS NULL AND until>?",
                (json.dumps(answer, ensure_ascii=False), ask, guest, device, int(self.clock()))).rowcount == 1

    def answered(self, ask: str) -> Optional[dict]:
        """An ask's answer, None while there's none. An ask that's gone is ``over``."""
        with self._read() as connection:
            row = None if connection is None else connection.execute(
                "SELECT answer FROM asks WHERE id=?", (ask,)).fetchone()
        if row is None:
            raise PhoneError("over")
        return json.loads(row[0]) if row[0] else None

    def close(self, ask: str) -> None:
        with self._write() as connection:
            connection.execute("DELETE FROM asks WHERE id=?", (ask,))

    def forget(self, guest: str, device: Optional[str] = None) -> None:
        """A guest, or one of their devices, is gone: its asks and what came back for them go."""
        if not self.path.exists():
            return
        with self._write() as connection:
            for table in ("asks", "turns"):
                connection.execute(f"DELETE FROM {table} WHERE guest=? AND (? IS NULL OR device=?)",
                                   (guest, device, device))


def live(guest: Optional[guest_records.Guest], turn: Optional[guest_ledger.Turn], sender: Optional[Sender]) -> bool:
    """Whether this turn's device may still be asked, and its answer used."""
    return (sender is not None and turn is not None and turn.id == sender.turn
            and turn.state in ("running", "waiting") and guest_reminders.granted(guest, sender)
            and sender.profile in guest.live_bots and any(d.id == sender.device for d in guest.devices))


def ask(store: Store, lane: guest_lane.GuestLane, sender: Sender, *, grant: str, kind: str, first: Optional[str],
        last: Optional[str], audience: str, still: Callable[[], bool],
        sleep: Callable[[float], None] = time.sleep) -> dict:
    """Asks the device a turn came from and waits for its answer: the data, or
    PhoneError. ``still`` says whether the turn and its grant stand (``live``)."""
    if not still():
        raise PhoneError("over")
    peer = lane.peer(sender.device)
    if peer is None:
        raise PhoneError("over")
    ask_id, until = store.open(sender, kind)
    try:
        lane.send(peer, guest_protocol.PHONE, guest_protocol.phone_id(ask_id), guest_protocol.phone_body(
            ask_id, sender.turn, sender.chat, sender.profile, grant, kind, audience, until, first=first, last=last))
        looked = store.clock()
        while True:
            answer = store.answered(ask_id)
            now = store.clock()
            if answer is not None or now >= until or now - looked >= CHECK_S:
                looked = now
                if not still():
                    raise PhoneError("over")
            if answer is not None:
                if answer.get("code"):
                    raise PhoneError(answer["code"])
                return answer["data"]
            if now >= until:
                raise PhoneError("no_answer")
            sleep(POLL_S)
    finally:
        store.close(ask_id)
