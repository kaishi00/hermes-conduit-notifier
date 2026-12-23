"""Which group rooms push only their lead's replies (issue 1899).

In a room where a lead picks who answers, the members do their parts and the lead posts the answer, so each
member's reply is a push of its own on the way to the one the owner waits for. A room set to push only the lead's
replies keeps its other members' replies in the room. Approvals and questions still push, since nothing else
answers them, and so does a turn that fails, since the lead's answer may never come.

The setting is the room's, on the Hermes that hosts it: every profile's agents read the one file in the
installation's root home, ``conduit-rooms/pushes.json``, whichever profile's dashboard Conduit set it through. It
holds only while a lead of this Hermes is seated and picks who answers (``held_back``); a room that goes back to
everyone answering pushes every reply again.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import room_choices, room_identity, room_rules

VERSION = 1
FILE_NAME = "pushes.json"
MAX_ROOMS = 512
_thread_lock = threading.Lock()


class PushesError(ValueError):
    """A room id or a setting this store won't keep, or a file it can't read; the words are for Conduit to show."""


def view(root: Any, room_id: Any) -> dict[str, Any]:
    """A room's setting, for Conduit; off for a room never set."""
    room_id = _room_id(room_id)
    return {"room_id": room_id, "lead_only": room_id in _read(_path(root))}


def put(root: Any, room_id: Any, lead_only: Any) -> dict[str, Any]:
    """Sets whether only the lead's replies in the room push."""
    room_id = _room_id(room_id)
    if not isinstance(lead_only, bool):
        raise PushesError("lead_only is true or false")
    with _update(root) as rooms:
        if not lead_only:
            rooms.discard(room_id)
        elif room_id not in rooms and len(rooms) >= MAX_ROOMS:
            raise PushesError(f"At most {MAX_ROOMS} rooms can push only their lead's replies")
        else:
            rooms.add(room_id)
    return {"room_id": room_id, "lead_only": lead_only}


def held_back(room_id: str, profile: str, home: Any) -> bool:
    """Whether a reply of ``profile``'s agent in the room stays there with no push: the room pushes only its
    lead's replies, and the lead, an agent of this Hermes, is another one. False whenever that can't be told: a
    push too many beats one lost."""
    try:
        if room_id not in _read(_path(room_identity.root_home(home))):
            return False
        lead = room_rules.room_lead(room_id, Path(home))
    except Exception:  # noqa: BLE001 - the reply pushes
        room_rules.warn_often("room pushes", "conduit_push: couldn't tell whether room %s pushes only its lead's "
                              "replies, so this one pushes", room_id)
        return False
    return bool(lead) and lead != profile


def _room_id(value: Any) -> str:
    try:
        return room_choices.room_id_from(value)
    except room_choices.ChoicesError as error:
        raise PushesError(str(error)) from None


def _path(root: Any) -> Path:
    return Path(root) / room_identity.DIRECTORY / FILE_NAME


def _read(path: Path) -> set[str]:
    """The rooms that push only their lead's replies. A damaged file raises, so a write never replaces it with
    less than the owner set."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return set()
    try:
        state = json.loads(raw)
    except ValueError:
        state = None
    rooms = state.get("lead_only") if isinstance(state, dict) and state.get("version") == VERSION else None
    if not isinstance(rooms, list) or not all(isinstance(room, str) for room in rooms):
        raise PushesError(f"{room_identity.DIRECTORY}/{FILE_NAME} in the Hermes home is damaged. Delete it, then set "
                          "your rooms again")
    return set(rooms)


@contextmanager
def _update(root: Any) -> Iterator[set[str]]:
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    with _thread_lock, open(path.parent / f".{FILE_NAME}.lock", "a+b") as handle, room_identity._exclusive(handle):
        rooms = _read(path)
        before = set(rooms)
        yield rooms
        if rooms != before:
            _save(path, rooms)


def _save(path: Path, rooms: set[str]) -> None:
    descriptor, name = tempfile.mkstemp(prefix=f".{FILE_NAME}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"version": VERSION, "lead_only": sorted(rooms)}, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        room_identity._sync_directory(path.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    path.chmod(0o600)
