"""How far the user has read each Bot Chat and group chat, kept on the host so
a dot cleared on one Conduit clears on the others (hermes-conduit issue 5584).

A Bot Chat is read up to a time (epoch seconds, this host's clock), kept by
its bot's profile name, which outlives a compaction. A group chat is read up
to the newest event of its log shown (``groups.log``'s seq), by its room id.
Both only move forward: a device that reads less, or reports late, never
brings a dot back.

A device says how long ago it read a Bot Chat, not at what time, so a phone
or PC whose clock is off still lands on the host's time, which the bot's
listed activity is in too.

One file for the whole Hermes, ``conduit-bots-read.json`` in its root home:
devices on different profiles list the same bots and rooms. The dashboard
loads this module by path, so it imports nothing from the plugin package.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-bots-read.json"
# Of each; the ones read longest ago go first past this many.
MAX_ENTRIES = 2_000
MAX_ID_CHARS = 200
# 2100-01-01: later (or inf) is a corrupt time.
MAX_AT = 4_102_444_800
# The largest whole number every client's JSON reads exactly.
MAX_SEQ = 2 ** 53 - 1

_lock = threading.Lock()


class BotsReadError(ValueError):
    pass


def _number(value: Any, most: float) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= most and math.isfinite(value))


def _seq(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_SEQ


def _id(value: Any) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= MAX_ID_CHARS and value == value.strip()
            and not any(unicodedata.category(char) in ("Cc", "Cs") for char in value))


def _entries(body: dict[str, Any], key: str, valid: Callable[[Any], bool], what: str) -> dict[str, Any]:
    value = body.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > MAX_ENTRIES:
        raise BotsReadError(f"{key} is an object of at most {MAX_ENTRIES} entries")
    for name, entry in value.items():
        if not _id(name) or not valid(entry):
            raise BotsReadError(f"{key} takes {what}")
    return value


class BotsReadStore:
    def __init__(self, root: Any, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(root) / FILE_NAME
        self.clock = clock

    # --- reading and writing the file ---------------------------------------

    def _load(self) -> dict[str, Any]:
        """The file's marks; a missing or garbled file reads as none. One
        that's there but can't be read raises, so it's never taken for one
        with no marks, nor replaced by the next read alone."""
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            state = None
        state = state if isinstance(state, dict) else {}
        bots = state.get("bots") if isinstance(state.get("bots"), dict) else {}
        rooms = state.get("rooms") if isinstance(state.get("rooms"), dict) else {}
        return {
            "bots": {name: at for name, at in bots.items() if _id(name) and _number(at, MAX_AT)},
            "rooms": {room: {"seq": entry["seq"], "at": entry["at"]} for room, entry in rooms.items()
                      if _id(room) and isinstance(entry, dict) and _seq(entry.get("seq"))
                      and _number(entry.get("at"), MAX_AT)},
        }

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        """Load, let the caller change, then save, under a lock file: two
        dashboards of one Hermes may write at once. A plain read takes it
        too, since Windows won't replace a file someone has open."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            state = self._load()
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                self._save(state)

    def _save(self, state: dict[str, Any]) -> None:
        handle, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".conduit-bots-read-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(state, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    # --- what Conduit calls ----------------------------------------------------

    @staticmethod
    def _answer(state: dict[str, Any]) -> dict[str, Any]:
        return {"bots": dict(state["bots"]),
                "rooms": {room: entry["seq"] for room, entry in state["rooms"].items()}}

    def read(self) -> dict[str, Any]:
        """``{"bots": {profile: epoch seconds}, "rooms": {room id: seq}}``."""
        with self._locked() as state:
            return self._answer(state)

    def note(self, body: Any, now: float | None = None) -> dict[str, Any]:
        """Folds in what a device read, and answers every mark as ``read``
        does. ``bots`` gives the seconds since each Bot Chat was read,
        ``rooms`` the newest event shown. ``now`` is when the request came
        in, which the seconds count back from: what's posted while it waits
        its turn isn't read."""
        if not isinstance(body, dict):
            raise BotsReadError("Expected a JSON object")
        bots = _entries(body, "bots", lambda age: _number(age, MAX_AT),
                        "each bot's profile name with the seconds since its Bot Chat was read")
        rooms = _entries(body, "rooms", _seq, "each room's id with the newest event read")
        if not bots and not rooms:
            return self.read()
        with self._locked() as state:
            now = float(self.clock() if now is None else now)
            for name, age in bots.items():
                key = name.lower()
                state["bots"][key] = max(state["bots"].get(key, 0), now - age, 0)
            for room, seq in rooms.items():
                known = state["rooms"].get(room)
                if known is None or seq > known["seq"]:
                    state["rooms"][room] = {"seq": seq, "at": now}
            state["bots"] = dict(sorted(state["bots"].items(), key=lambda item: item[1])[-MAX_ENTRIES:])
            state["rooms"] = dict(sorted(state["rooms"].items(), key=lambda item: item[1]["at"])[-MAX_ENTRIES:])
        return self._answer(state)


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # The same locking as chat_marks_store: flock where there is one, a
    # first-byte lock on Windows.
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                if attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield
