"""Checklist ticks: what the user ticked on a conduit_show checklist card,
kept on the host so every one of their Conduits shows the same ticks, and
Hermes hears what changed.

Conduit sends a tick as it changes, with the checklist's state: the chat's
ids (a chat is known by more than one), the checklist's key (its live name,
else its title, else "checklist"), its title, its items, and the item that
changed (``change``), which the host applies to the newest ticks any device
saved. A body without ``change`` sets the ticks it lists.
Ticks are kept by item text, compared without regard to case, so a checklist
shown again with the same live name keeps the ticks of the items it still
has. Hermes hears a changed checklist once, at the chat's next turn
(``note``, from the plugin's pre_llm_call hook).

The dashboard loads this module by path, so it imports nothing from the
plugin package.
"""

from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-checklists.json"
MAX_LISTS = 200
MAX_SESSIONS_PER_WRITE = 4
MAX_ITEMS = 40
MAX_ITEM_CHARS = 120
MAX_KEY_CHARS = 80
MAX_SESSION_CHARS = 200
# A checklist nobody touched in this long is forgotten.
KEEP_S = 90 * 24 * 3600
DEFAULT_KEY = "checklist"

_lock = threading.Lock()
# How long a turn's note waits for this store's lock: a holder is a save of a
# few milliseconds, so a longer wait is a stuck one, and the hook mustn't wait on it (#1280).
LOCK_WAIT_S = 2.0


class ChecklistError(ValueError):
    pass


def list_key(card: dict[str, Any]) -> str:
    """The key a checklist card's ticks are kept under: its live name, else
    its title, else "checklist" (Conduit works it out the same way)."""
    for field in ("live", "title"):
        value = card.get(field)
        if isinstance(value, str) and value.strip():
            return _clean(value, MAX_KEY_CHARS).lower()
    return DEFAULT_KEY


def _clean(text: Any, limit: int) -> str:
    if not isinstance(text, str):
        return ""
    text = "".join(" " if unicodedata.category(char) == "Cc" else char for char in text).strip()
    return text[:limit].rstrip()


def _texts(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ChecklistError("items and ticked are lists of text")
    texts: list[str] = []
    seen: set[str] = set()
    for raw in value[:MAX_ITEMS]:
        text = _clean(raw, MAX_ITEM_CHARS)
        if text and text.lower() not in seen:
            seen.add(text.lower())
            texts.append(text)
    return texts


def _sessions(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ChecklistError("sessions is a list of the chat's ids")
    sessions = [_clean(item, MAX_SESSION_CHARS) for item in value[:MAX_SESSIONS_PER_WRITE]]
    sessions = list(dict.fromkeys(item for item in sessions if item))
    if not sessions:
        raise ChecklistError("sessions needs the chat's id")
    return sessions


class ChecklistStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time):
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    # --- reading and writing the file ---------------------------------------

    def _load(self) -> dict[str, Any]:
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {"lists": []}
        if not isinstance(state, dict) or not isinstance(state.get("lists"), list):
            return {"lists": []}
        now = self.clock()
        lists = [entry for entry in state["lists"] if _well_formed(entry) and now - entry["updated_at"] < KEEP_S]
        return {"lists": lists}

    @contextmanager
    def _locked(self, wait: float | None = None) -> Iterator[dict[str, Any]]:
        """Load, let the caller change, then save, under a lock file: the
        dashboard saves ticks while the agent marks them heard, in another
        process. ``wait`` gives up with TimeoutError after that many seconds
        (None waits as long as it takes)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        started = time.monotonic()
        # One bound for both locks: the second gets what the first left.
        with _held(_lock, wait), open(lock_path, "a+b") as handle, _exclusive(handle, _left(wait, started)):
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".conduit-checklists-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(state, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            _sync_directory(self.path.parent)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    # --- what Conduit calls --------------------------------------------------

    def ticks(self, sessions: Any) -> dict[str, list[str]]:
        """Each checklist of the chat (by key) and the items ticked on it,
        the newest write first when two of the chat's ids hold one."""
        wanted = set(_sessions(sessions))
        found: dict[str, tuple[float, list[str]]] = {}
        for entry in self._load()["lists"]:
            if entry["session"] in wanted:
                held = found.get(entry["key"])
                if held is None or held[0] < entry["updated_at"]:
                    found[entry["key"]] = (entry["updated_at"], entry["ticked"])
        return {key: ticked for key, (_, ticked) in found.items()}

    def save(self, body: Any) -> dict[str, list[str]]:
        """A checklist's state as the user left it; answers the chat's ticks."""
        if not isinstance(body, dict):
            raise ChecklistError("Expected a JSON object")
        sessions = _sessions(body.get("sessions"))
        key = _clean(body.get("key"), MAX_KEY_CHARS).lower()
        if not key:
            raise ChecklistError("key names the checklist")
        items = _texts(body.get("items"))
        known = {item.lower(): item for item in items}
        change = body.get("change")
        if change is not None and not (isinstance(change, dict) and isinstance(change.get("ticked"), bool)
                                       and _clean(change.get("item"), MAX_ITEM_CHARS)):
            raise ChecklistError("change is an item and whether it's ticked")
        title = _clean(body.get("title"), MAX_KEY_CHARS)
        with self._locked() as state:
            now = self.clock()
            newest = max((entry for entry in state["lists"] if entry["session"] in sessions and entry["key"] == key),
                         key=lambda entry: entry["updated_at"], default=None)
            if change is None:
                ticked = [known[text.lower()] for text in _texts(body.get("ticked")) if text.lower() in known]
            else:
                # One tick, applied to the newest state any of the chat's
                # devices saved, so a tick from elsewhere is never undone.
                done = {text.lower() for text in (newest["ticked"] if newest else [])}
                item = _clean(change["item"], MAX_ITEM_CHARS).lower()
                if change["ticked"]:
                    done.add(item)
                else:
                    done.discard(item)
                ticked = [text for text in items if text.lower() in done]
            # A retried or repeated save is news only if Hermes hadn't heard
            # it yet.
            heard = bool(newest and newest["heard"] and (newest["items"], newest["ticked"], newest["title"])
                         == (items, ticked, title))
            kept = [entry for entry in state["lists"] if not (entry["session"] in sessions and entry["key"] == key)]
            write = uuid.uuid4().hex
            for session in sessions:
                kept.append({"session": session, "key": key, "title": title, "items": items, "ticked": ticked,
                             "updated_at": now, "heard": heard, "write": write})
            kept.sort(key=lambda entry: entry["updated_at"])
            state["lists"] = kept[-MAX_LISTS:]
        return self.ticks(sessions)

    # --- what Hermes hears ---------------------------------------------------

    def note(self, session_id: Any) -> str | None:
        """The chat's checklists the user changed since Hermes last heard,
        once, for this turn's context."""
        session = _clean(session_id, MAX_SESSION_CHARS)
        # Always under the lock, so a first save still writing is waited for
        # (for at most LOCK_WAIT_S: a save still holding the lock after that
        # is not waited for, and its ticks come on a later turn).
        if not session:
            return None
        with self._locked(wait=LOCK_WAIT_S) as state:
            changed = [entry for entry in state["lists"] if entry["session"] == session and not entry["heard"]]
            # One write is kept under each of the chat's ids: heard under
            # one, it's heard under them all.
            written = {_write_of(entry) for entry in changed}
            for entry in state["lists"]:
                if _write_of(entry) in written:
                    entry["heard"] = True
        if not changed:
            return None
        lines = []
        for entry in changed:
            name = entry["title"] or entry["key"]
            done = set(text.lower() for text in entry["ticked"])
            open_items = [item for item in entry["items"] if item.lower() not in done]
            line = f'[Conduit: the user changed the checklist "{name}" in this chat. '
            line += f"Done: {', '.join(entry['ticked'])}" if entry["ticked"] else "Nothing is ticked"
            line += f"; still to do: {', '.join(open_items)}.]" if open_items else "; everything is done.]"
            lines.append(line)
        return "\n".join(lines)


def _write_of(entry: dict[str, Any]) -> tuple[Any, ...]:
    """Which save an entry came from: the copies under a chat's other ids
    share it, and no other chat's do."""
    if isinstance(entry.get("write"), str):
        return ("write", entry["write"])
    return ("saved", entry["session"], entry["key"], entry["updated_at"])


def _sync_directory(path: Path) -> None:
    """The rename itself survives a crash (not on Windows, which has no
    directory handles)."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


@contextmanager
def _held(lock: threading.Lock, wait: float | None) -> Iterator[None]:
    if not lock.acquire(timeout=-1 if wait is None else wait):
        raise TimeoutError("lock busy")
    try:
        yield
    finally:
        lock.release()


def _left(wait: float | None, started: float) -> float | None:
    """What is left of ``wait`` seconds since ``started`` (None stays None)."""
    return None if wait is None else max(0.0, wait - (time.monotonic() - started))


# What msvcrt.locking raises for a lock another process holds (the _locking
# docs: EACCES for a locked region, EDEADLOCK after LK_LOCK's retries).
_LOCK_BUSY = frozenset({errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)})


@contextmanager
def _exclusive(handle: Any, wait: float | None = None) -> Iterator[None]:
    # The same locking as present_store: flock where there is one, a
    # first-byte lock on Windows. ``wait`` bounds the wait for either.
    if fcntl is not None:
        if wait is None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("lock busy") from None
                    time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        if wait is None:
            for attempt in range(6):
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    if attempt == 5:
                        raise
        else:
            # LK_LOCK itself waits up to 10 s a try; LK_NBLCK fails at once, so
            # the bound is ours. Only a held lock is waited for: _locking sets
            # EACCES for a region another process holds (EDEADLOCK is what
            # LK_LOCK gives after its 10 tries); EBADF, EINVAL and the rest
            # are not contention and go up at once.
            deadline = time.monotonic() + wait
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in _LOCK_BUSY:
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("lock busy") from None
                    time.sleep(0.02)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield


def _well_formed(entry: Any) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("session"), str) and isinstance(entry.get("key"), str)
            and isinstance(entry.get("title"), str) and isinstance(entry.get("items"), list)
            and isinstance(entry.get("ticked"), list)
            and all(isinstance(text, str) for text in entry["items"] + entry["ticked"])
            and isinstance(entry.get("updated_at"), (int, float)) and not isinstance(entry.get("updated_at"), bool)
            and isinstance(entry.get("heard"), bool))
