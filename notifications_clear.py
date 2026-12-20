"""Content-free notification clears: what a device read or answered, so every
other device can close the notification it no longer needs.

A clear carries routing only (a kind, chat/session ids, an optional slot,
clarify request id or room id): never a title, body, question, command or
place. The host keeps the clears it recorded and its clients have not seen in
the profile's ``conduit-notifications-clear.json`` so Conduit for desktop can
poll them (``GET /notifications/clears?after=``), and sends each one through
the relay as a ``notifications.clear`` background push so the paired phones
and Watches clear too.

State is profile-scoped beside the other stores: a monotonic persisted
``seq``, and at most the last 200 clears from the last 24 hours. The same
target cleared again within two seconds coalesces into the first entry. A
file that can't be read counts as no clears, so a fault here can only leave a
notification standing.

Standalone (no imports from the plugin package): the dashboard loads it from
its file, the plugin imports it.
"""

from __future__ import annotations

import json
import math
import os
import re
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

FILE_NAME = "conduit-notifications-clear.json"
VERSION = 1
KINDS = ("completion", "waiting")
MAX_IDS = 16
SESSION_KEY_MAX_BYTES = 512
KEEP_S = 24 * 60 * 60
MAX_CLEARS = 200
COALESCE_S = 2.0
_SLOT = re.compile(r"^[0-9a-f]{16}\Z")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{4,128}\Z")
_ROOM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_TOKEN = re.compile(r"^[0-9a-f]{16}\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_thread_lock = threading.Lock()


def _session_key(value: Any) -> str:
    if not isinstance(value, str) or not value or _CONTROL.search(value):
        return ""
    try:
        if len(value.encode("utf-8")) > SESSION_KEY_MAX_BYTES:
            return ""
    except UnicodeEncodeError:
        return ""
    return value


def validate(body: Any, *, allow_token: bool = False) -> dict[str, Any]:
    """The bounded clear a request or event names; ValueError when malformed
    or it has no identifier to clear by."""
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object with a clear")
    kind = body.get("kind", "completion")
    if kind is None:
        kind = "completion"
    if kind not in KINDS:
        raise ValueError("kind must be completion or waiting")
    raw_ids = body.get("session_ids", [])
    if raw_ids is None:
        raw_ids = []
    if not isinstance(raw_ids, list) or len(raw_ids) > MAX_IDS:
        raise ValueError(f"session_ids must be a list of at most {MAX_IDS} session ids")
    session_ids: list[str] = []
    for value in raw_ids:
        if not isinstance(value, str) or not _session_key(value):
            raise ValueError("session_ids must be session ids")
        if value not in session_ids:
            session_ids.append(value)
    clear: dict[str, Any] = {"kind": kind, "session_ids": session_ids}
    raw_chat = body.get("chat")
    chat = ""
    if raw_chat not in (None, ""):
        chat = _session_key(raw_chat)
        if not chat:
            raise ValueError("chat must be a session id")
    if chat:
        clear["chat"] = chat
    for name, pattern in (("slot", _SLOT), ("request_id", _REQUEST_ID), ("room", _ROOM)):
        value = body.get(name)
        if value in (None, ""):
            continue
        if not isinstance(value, str) or not pattern.match(value):
            raise ValueError(f"{name} is not valid")
        clear[name] = value
    if allow_token:
        token = body.get("token")
        if token not in (None, ""):
            if not isinstance(token, str) or not _TOKEN.match(token):
                raise ValueError("token is not valid")
            clear["token"] = token
    if not (clear.get("session_ids") or clear.get("chat") or clear.get("slot")
            or clear.get("request_id") or clear.get("room")):
        raise ValueError("A clear needs session_ids, chat, slot, request_id or room")
    return clear


class ClearStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def record(self, clear: dict[str, Any] | None = None, **fields: Any) -> int:
        """Records a clear and returns its seq (the earlier seq when the same
        target was recorded within COALESCE_S)."""
        payload = {**(clear or {}), **fields}
        clean = validate(payload)
        with self._locked() as state:
            now = self.clock()
            for earlier in reversed(state["clears"]):
                if now - earlier["at"] >= COALESCE_S:
                    break
                if _same_target(earlier, clean):
                    return int(earlier["seq"])
            kept = [entry for entry in state["clears"] if now - entry["at"] <= KEEP_S]
            seq = int(state["seq"]) + 1
            kept.append({"seq": seq, "at": now, **clean})
            state["seq"] = seq
            state["clears"] = kept[-MAX_CLEARS:]
            return seq

    def clears(self, after: int | None = None) -> dict[str, Any]:
        """The cleared entries after ``after``, oldest first; without
        ``after``, only the newest seq."""
        state = self._load()
        seq = int(state["seq"])
        if after is None:
            return {"seq": seq, "clears": []}
        now = self.clock()
        entries = [dict(entry) for entry in state["clears"]
                   if entry["seq"] > after and now - entry["at"] <= KEEP_S]
        return {"seq": seq, "clears": entries}

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            if for_write:
                raise
            raw = None
        return _normalized(raw)

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            before = _encoded(state)
            yield state
            after = _encoded(state)
            if after != before or not self.path.exists():
                self._save(after)

    def _save(self, encoded: str) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        temporary.chmod(0o600)
        temporary.replace(self.path)
        self.path.chmod(0o600)


def _same_target(entry: dict[str, Any], clear: dict[str, Any]) -> bool:
    if entry.get("kind") != clear.get("kind"):
        return False
    if entry.get("session_ids", []) != clear.get("session_ids", []):
        return False
    return all(entry.get(key, "") == clear.get(key, "")
               for key in ("chat", "slot", "request_id", "room"))


def _number(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _normalized(raw: Any) -> dict[str, Any]:
    seq = 0
    clears: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        candidate = raw.get("seq")
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
            seq = candidate
        entries = raw.get("clears")
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                entry_seq = entry.get("seq")
                at = _number(entry.get("at"))
                if (not isinstance(entry_seq, int) or isinstance(entry_seq, bool) or entry_seq <= 0
                        or at is None):
                    continue
                try:
                    clear = validate(entry)
                except ValueError:
                    continue
                clears.append({"seq": entry_seq, "at": at, **clear})
                seq = max(seq, entry_seq)
    return {"version": VERSION, "seq": seq, "clears": clears[-MAX_CLEARS:]}


def _encoded(state: dict[str, Any]) -> str:
    return json.dumps(state, separators=(",", ":")) + "\n"


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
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
