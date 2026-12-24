"""Whether each chat's last reply was one the plugin keeps quiet, for clients
that tell the user about a finished turn themselves.

Conduit for desktop shows the computer's own notification when a chat's turn
ends, from the gateway's ``message.complete``: the relay's pushes reach phones
only. The plugin decides in ``post_llm_call`` that some replies send no push
(a reply that is only ``[SILENT]``, a bot workstream's turn, a Bot Chat's
answer to an update that only says a workstream waits on the user or that
is only another bot's (its ask, its note, work done for its ask), a room
lead's routing pick, a script's or Kanban worker's turn, a quiet cron run or
Pulse probe...). Most of those rules rest on what only the turn's own process
knows, so the desktop can't work them out from the event. The hook writes
each reply's decision here, and the desktop asks
``GET /notifications/quiet-turns`` before it notifies, so a turn the phone
hears nothing about stays quiet on the computer too.

The hook writes before Hermes ends the turn, so the decision is on disk
before any client hears ``message.complete``. Each entry is one reply's
decision: its session id, whether it was quiet, when, and where the chat
lives (push_place), which the desktop titles its notification with. A
client reads only a chat's newest decision made since its turn started, so
an earlier turn's never stands in. A chat's earlier decisions stay while
they're young, so the /waiting replies feed, which polls, still finds a
reply a quiet turn of the same chat followed before the poll. A turn that
ended without answering (failed or stopped: on_session_end sends its own
notice, or none, and never the reply) is marked ``failed`` (``ended``), and
the feed leaves it out. One whose failure the phone was pushed is loud from
then on (``failure_pushed``), whatever its reply would have been. A scheduled
report shown in a Bot Chat ran no turn there: it's kept as a ``note``, for the
/waiting feed alone, so it never stands in for a turn's decision.

State lives in the profile's ``conduit-quiet-turns.json``. A reply the phone
is pushed stays for REPLY_AGE_S, so a phone that was off the network still
finds it in the /waiting feed; every other decision stays for MAX_AGE_S. At
most MAX_TURNS of each, the oldest dropped first. A file that can't be read
counts as no decision, so a fault here can only let a notification through.

A reply that isn't quiet but still goes to no phone (read on screen or on the
computer, a chat or source turned off) is marked ``unsent``. The desktop's
answer is the same; only a phone catching up leaves it out.

Standalone (no imports from the plugin package): the dashboard loads it from
its file, the plugin imports it.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-quiet-turns.json"
VERSION = 1
# The most pushed replies kept for the /waiting feed, and apart from those the
# most other decisions, so a run of those never pushes out a pushed reply.
MAX_TURNS = 200
# The plugin's bounds for a chat's ids (chat_mute.py).
MAX_IDS = 16
MAX_ID_LENGTH = 200
# A decision older than this answers nothing about a turn that just ended:
# a client asks as its turn ends.
MAX_AGE_S = 600
# How long a pushed reply answers a /waiting poll that sends its cursor.
REPLY_AGE_S = 24 * 3600
# A chat's place (push_place.MAX_CHARS).
MAX_PLACE_CHARS = 60
# Hermes' turn ids, as kept to match a turn's end to its decision.
MAX_TURN_ID_LENGTH = 200
_thread_lock = threading.Lock()


def parse_ids(values: Iterable[Any]) -> list[str]:
    """The chat ids a request asks about; ValueError for none or too many."""
    values = list(values)[: MAX_IDS + 1]
    ids = _ids(values, limit=None)
    if not ids or len(values) > MAX_IDS:
        raise ValueError(f"session_id must name 1 to {MAX_IDS} chat ids")
    return ids


class QuietTurnStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def note(self, session_id: Any, quiet: bool, place: Any = "", turn_id: Any = "", *, no_turn: bool = False,
             unsent: bool = False) -> None:
        """Keeps this reply's decision for ``session_id``, with where the chat
        lives (push_place: its job, the work a Bot Chat's answer is about, its
        project), which the desktop puts in its notification's title, and the
        turn it ended (Hermes' turn id, when it names one) for ``ended``.
        ``no_turn``: a report written into the chat, which no turn answered;
        ``turn_id`` is its run then, kept once however often it's delivered.
        ``unsent``: not quiet, but no phone is pushed it."""
        ids = _ids([session_id])
        if not ids:
            return
        where = _place(place)
        turn = _turn(turn_id)
        with self._locked() as state:
            now = self.clock()
            kept = [entry for entry in state["turns"]
                    if now - entry["at"] <= (REPLY_AGE_S if _heard(entry) else MAX_AGE_S)]
            if no_turn and turn and any(entry["id"] == ids[0] and entry.get("turn") == turn for entry in kept):
                return
            kept.append({"id": ids[0], "quiet": bool(quiet), "at": now, **({"place": where} if where else {}),
                         **({"turn": turn} if turn else {}), **({"note": True} if no_turn else {}),
                         **({"unsent": True} if unsent else {} if quiet else {"pushed": True})})
            state["turns"] = _bounded(kept)

    def held(self, session_id: Any) -> None:
        """The chat's newest reply was going to a phone and then didn't: a
        call rang in its place, or a job's report landed in a chat that's
        muted or on screen. A phone catching up isn't handed it later."""
        ids = _ids([session_id])
        if not ids:
            return
        with self._locked() as state:
            for entry in reversed(state["turns"]):
                if entry["id"] == ids[0] and not entry.get("note"):
                    if not entry["quiet"]:
                        entry["unsent"] = True
                        entry.pop("pushed", None)
                    return

    def ended(self, session_id: Any, turn_id: Any) -> None:
        """Marks the decision ``turn_id`` wrote for ``session_id`` as a turn
        that ended without answering (failed or stopped): its reply never
        went out, so the replies feed (``since``'s callers) leaves it out.
        A turn with no id, or one that wrote no decision, marks nothing."""
        ids = _ids([session_id])
        turn = _turn(turn_id)
        if not ids or not turn:
            return
        with self._locked() as state:
            for entry in state["turns"]:
                if entry["id"] == ids[0] and entry.get("turn") == turn:
                    entry["failed"] = True

    def failure_pushed(self, session_id: Any, turn_id: Any, place: Any = "") -> None:
        """The turn failed and the phone was told, so the desktop tells it too: its decision, quiet for the reply
        it never sent (a waits-only answer, a room member's under its lead), is loud now, with the push's place."""
        ids = _ids([session_id])
        turn = _turn(turn_id)
        if not ids or not turn:
            return
        where = _place(place)
        with self._locked() as state:
            for entry in state["turns"]:
                if entry["id"] == ids[0] and entry.get("turn") == turn and entry["quiet"]:
                    entry.update(quiet=False, **({"place": where} if where else {}))

    def since(self, after: Any = None) -> list[dict[str, Any]]:
        """Every kept decision made after ``after`` (epoch seconds; no cursor
        when it isn't a finite number), oldest first, each as stored
        (``id``, ``quiet``, ``at``, and ``place`` when the chat has one).
        A turn marked ``failed`` (``ended``) says so with ``failed``.
        Without a cursor above zero (a first poll sends zero) only decisions
        inside MAX_AGE_S answer, as newest() does, so a new phone isn't handed
        a day of old replies. With one, a phone catching up also gets the
        pushed replies after it, back to REPLY_AGE_S. The store's MAX_TURNS
        bounds cap the answer."""
        cutoff = after if isinstance(after, (int, float)) and not isinstance(after, bool) and math.isfinite(after) else None
        oldest = REPLY_AGE_S if cutoff is not None and cutoff > 0 else MAX_AGE_S
        now = self.clock()
        kept = []
        for entry in self._load()["turns"]:
            age = now - entry["at"]
            if age < -1 or age > oldest or (age > MAX_AGE_S and not _heard(entry)):
                continue
            if cutoff is not None and entry["at"] <= cutoff:
                continue
            kept.append({key: value for key, value in entry.items() if key != "pushed"})  # the store's own mark
        return kept

    def newest(self, session_ids: Iterable[Any]) -> dict[str, Any] | None:
        """The newest decision among ``session_ids`` (a chat and the sessions
        a compaction carried it through): ``{"session_id", "quiet",
        "age_s"}``, or None when none of them has one."""
        wanted = set(_ids(session_ids, limit=None))
        now = self.clock()
        found = None
        for entry in self._load()["turns"]:
            age = now - entry["at"]
            if entry["id"] in wanted and not entry.get("note") and -1 <= age <= MAX_AGE_S and (found is None or entry["at"] >= found["at"]):
                found = entry
        if found is None:
            return None
        return {"session_id": found["id"], "quiet": found["quiet"], "age_s": round(max(0.0, now - found["at"]), 3),
                **({"place": found["place"]} if found.get("place") else {})}

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            # Unreadable for now (not missing, not corrupt): a write would
            # replace every other chat's decision, so it fails instead.
            if for_write:
                raise
            raw = None
        return _normalized(raw)

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        """Load, let the caller change, then save: all under the file lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            yield state
            self._save(json.dumps(state, separators=(",", ":")) + "\n")

    def _save(self, encoded: str) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        temporary.chmod(0o600)
        temporary.replace(self.path)
        self.path.chmod(0o600)


def _number(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:  # an integer too large for a float
        return None


def _normalized(raw: Any) -> dict[str, Any]:
    turns: list[dict[str, Any]] = []
    entries = raw.get("turns") if isinstance(raw, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("quiet"), bool):
                continue
            ids = _ids([entry.get("id")])
            at = _number(entry.get("at"))
            if ids and at is not None:
                where = _place(entry.get("place"))
                turn = _turn(entry.get("turn"))
                turns.append({"id": ids[0], "quiet": entry["quiet"], "at": at, **({"place": where} if where else {}),
                              **({"turn": turn} if turn else {}), **({"failed": True} if entry.get("failed") is True else {}),
                              **({"note": True} if entry.get("note") is True else {}),
                              **({"unsent": True} if entry.get("unsent") is True else {}),
                              **({"pushed": True} if entry.get("pushed") is True else {})})
    turns.sort(key=lambda entry: entry["at"])
    return {"version": VERSION, "turns": _bounded(turns)}


def _heard(entry: dict[str, Any]) -> bool:
    """Whether this decision is a reply a phone is pushed. One kept by a plugin
    from before the day of catch-up doesn't say, so it isn't."""
    return bool(entry.get("pushed")) and not (entry["quiet"] or entry.get("failed") or entry.get("unsent"))


def _bounded(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest MAX_TURNS pushed replies and the newest MAX_TURNS other
    decisions, in the order given."""
    room = {True: MAX_TURNS, False: MAX_TURNS}
    kept = []
    for entry in reversed(turns):
        heard = _heard(entry)
        if room[heard]:
            room[heard] -= 1
            kept.append(entry)
    return kept[::-1]


def _place(value: Any) -> str:
    """A place on one line, at most MAX_PLACE_CHARS, cut as push_place cuts it."""
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= MAX_PLACE_CHARS else text[: MAX_PLACE_CHARS - 1].rstrip() + "…"


def _turn(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return text if len(text) <= MAX_TURN_ID_LENGTH else ""


def _ids(values: Iterable[Any], limit: int | None = MAX_IDS) -> list[str]:
    seen: list[str] = []
    for value in values:
        if isinstance(value, str):
            value = value.strip()
            if value and len(value) <= MAX_ID_LENGTH and value not in seen:
                seen.append(value)
    return seen if limit is None else seen[:limit]


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # The same locking as chat_mute.py: flock where there is one, a
    # first-byte lock on Windows.
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):  # about a minute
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
