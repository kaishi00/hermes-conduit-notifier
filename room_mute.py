"""Group rooms the user muted in Conduit: no reply or failure push from
the room for 15 minutes, an hour, 3 hours, 8 hours, a day or until unmuted.

Conduit's Bots Home room menu sends one room id and how long:
``PUT /rooms/muted``. The plugin's turn-end hooks skip the room's reply and
failure pushes while the mute lasts (approvals and questions still push:
something waits on the user). Muting is kept per profile in the profile's
``conduit-room-mutes.json``, so it holds on every device paired with the
profile and for sealed pushes. An entry past its end counts as nothing
muted, so a fault here can only let a push through.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from . import room_choices, room_identity

VERSION = 1
FILE_NAME = "conduit-room-mutes.json"
# More muted rooms than anyone keeps; the oldest choices go first.
MAX_ROOMS = 512
# The longest timed mute: a year. Longer is "until unmuted" (null).
MAX_MUTE_S = 366 * 86400
_thread_lock = threading.Lock()


class RoomMuteError(ValueError):
    """A room id, mute length or file this store won't keep."""


def parse(body: Any) -> tuple[str, float | None]:
    """(room id, mute seconds) from a request body; RoomMuteError for one
    that isn't. ``mute_s`` null mutes until unmuted, 0 unmutes."""
    if not isinstance(body, dict):
        raise RoomMuteError("Expected a JSON object with room_id and mute_s")
    room_id = _room_id(body.get("room_id"))
    if "mute_s" not in body:
        raise RoomMuteError("mute_s is required: seconds, null for until unmuted, or 0 to unmute")
    seconds = body.get("mute_s")
    if seconds is None:
        return room_id, None
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not 0 <= seconds <= MAX_MUTE_S:
        raise RoomMuteError(f"mute_s must be null or a number of seconds from 0 to {MAX_MUTE_S}")
    return room_id, float(seconds)


def mutes(home: Any, clock: Callable[[], float] = time.time) -> list[dict[str, Any]]:
    """The rooms muted now, oldest choice first: id, when the mute ends
    (null: until unmuted) and the seconds left (null too)."""
    now = clock()
    return [_public(entry, now) for entry in _load(Path(home)) if _active(entry, now)]


def muted(home: Any, room_id: Any, clock: Callable[[], float] = time.time) -> bool:
    """True when ``room_id`` is in a mute that hasn't ended."""
    try:
        room_id = _room_id(room_id)
    except RoomMuteError:
        return False
    return any(_active(entry, clock()) and entry["room_id"] == room_id for entry in _load(Path(home)))


def set_mute(home: Any, room_id: Any, seconds: float | None, clock: Callable[[], float] = time.time) -> list[dict[str, Any]]:
    """Mutes ``room_id`` for ``seconds`` (None: until unmuted), or unmutes
    it (0); returns the rooms muted now. A room's new mute replaces its old."""
    room_id = _room_id(room_id)
    if seconds is not None and (not isinstance(seconds, (int, float)) or isinstance(seconds, bool)
                                or not 0 <= seconds <= MAX_MUTE_S):
        raise RoomMuteError(f"mute_s must be null or a number of seconds from 0 to {MAX_MUTE_S}")
    with _update(Path(home)) as entries:
        now = clock()
        kept = [entry for entry in entries if _active(entry, now) and entry["room_id"] != room_id]
        if seconds is None or seconds > 0:
            kept.append({"room_id": room_id, "until": None if seconds is None else now + float(seconds), "at": now})
        entries[:] = sorted(kept, key=lambda entry: entry["at"])[-MAX_ROOMS:]
        return [_public(entry, now) for entry in entries]


def _room_id(value: Any) -> str:
    try:
        return room_choices.room_id_from(value)
    except room_choices.ChoicesError as error:
        raise RoomMuteError(str(error)) from None


def _active(entry: dict[str, Any], now: float) -> bool:
    return entry["until"] is None or entry["until"] > now


def _public(entry: dict[str, Any], now: float) -> dict[str, Any]:
    until = entry["until"]
    return {"room_id": entry["room_id"], "until": until,
            "remaining_s": None if until is None else max(0, int(math.ceil(until - now)))}


def _load(home: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads((home / FILE_NAME).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError, OSError):
        return []
    entries = raw.get("mutes") if isinstance(raw, dict) and raw.get("version") == VERSION else None
    if not isinstance(entries, list):
        return []
    kept = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            room_id = _room_id(entry.get("room_id"))
        except RoomMuteError:
            continue
        at = _number(entry.get("at"))
        if at is None or "until" not in entry:
            continue
        until = None
        if entry.get("until") is not None:
            until = _number(entry.get("until"))
            if until is None or until > at + MAX_MUTE_S:
                continue
        kept.append({"room_id": room_id, "until": until, "at": at})
    return sorted(kept, key=lambda entry: entry["at"])[-MAX_ROOMS:]


def _number(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


@contextmanager
def _update(home: Path) -> Iterator[list[dict[str, Any]]]:
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = home / FILE_NAME
    lock_path = home / f".{FILE_NAME}.lock"
    with _thread_lock, open(lock_path, "a+b") as handle, room_identity._exclusive(handle):
        entries = _load(home)
        before = json.dumps({"version": VERSION, "mutes": entries}, separators=(",", ":"))
        yield entries
        after = json.dumps({"version": VERSION, "mutes": entries}, separators=(",", ":"))
        if after != before or not path.exists():
            descriptor, name = tempfile.mkstemp(prefix=f".{FILE_NAME}.", suffix=".tmp", dir=home)
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as saved:
                    saved.write(after + "\n")
                    saved.flush()
                    os.fsync(saved.fileno())
                temporary.replace(path)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            path.chmod(0o600)


# _load swallows OSError, so a write re-reads what it can: a fault lets a
# push through rather than replacing choices it couldn't read.
