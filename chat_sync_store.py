"""Composer drafts and starred chats synced across devices, kept on the host
so every Conduit signed in to this profile shares them.

Conduit decides what a draft and a star mean: this file keeps, per chat, the
newest draft (its text and the messages it quotes) and whether the chat is
starred. Each entry carries the device's own ``updated_at`` (epoch
milliseconds) and the installation that sent it: the newest ``updated_at``
wins, ties broken by the installation id, so devices with skewed clocks settle
on one copy. A cleared draft stays as a tombstone for 30 days so an offline
device learns it was sent or cleared; tombstones age out by the host's own
clock when the file is read or written. Drafts are capped at 200 and stars at
2,000, and the whole file stays within 512 KB by dropping the oldest entries.

State lives in the profile's ``conduit-chat-sync.json``. The dashboard loads
this module by path, so it imports nothing from the plugin package.
"""

from __future__ import annotations

import json
import math
import os
import re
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

FILE_NAME = "conduit-chat-sync.json"
VERSION = 1

MAX_DRAFTS = 200
MAX_STARS = 2_000
MAX_QUOTES = 50
MAX_CHAT_ID_CHARS = 200
MAX_TEXT_CHARS = 20_000
MAX_AUTHOR_CHARS = 300
MAX_COMMENT_CHARS = 4_000
TOMBSTONE_TTL_S = 30 * 24 * 60 * 60
# The whole file, encoded.
MAX_TOTAL_BYTES = 512 * 1024
# 2100-01-01 in epoch milliseconds: later (or infinite) is a corrupt time.
MAX_AT_MS = 4_102_444_800_000

_INSTALLATION = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")

_thread_lock = threading.Lock()


class ChatSyncError(ValueError):
    """A request this store won't keep; ``code`` is a short machine word."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ChatSyncStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def snapshot(self) -> dict[str, Any]:
        """Every kept draft and star, with the revision and the host's clock."""
        now = self.clock()
        return _public(self._load(now=now), now)

    def sync(self, body: Any) -> dict[str, Any]:
        """Applies a device's drafts and stars, the newest ``updated_at``
        winning per chat and kind, and returns the snapshot afterwards."""
        installation, drafts, stars = _request(body)
        with self._locked() as state:
            now = self.clock()
            changed = False
            for kind, entries in (("drafts", drafts), ("stars", stars)):
                for key, entry in entries.items():
                    existing = state[kind].get(key)
                    if existing is not None and (entry["updated_at"], installation) < (
                            existing["updated_at"], existing["by"]):
                        continue
                    candidate = {**entry, "by": installation, "received": now}
                    if existing is not None and _same(existing, candidate):
                        continue
                    state[kind][key] = candidate
                    changed = True
            if _prune_cap(state["drafts"], MAX_DRAFTS):
                changed = True
            if _prune_cap(state["stars"], MAX_STARS):
                changed = True
            if changed:
                state["revision"] += 1
            if _prune_size(state, raise_on_exceed=True) and not changed:
                state["revision"] += 1
            return _public(state, now)

    # --- Storage -------------------------------------------------------------

    def _load(self, *, for_write: bool = False, now: Any = None) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            # Unreadable for now (not missing, not corrupt): a write would
            # replace the drafts and stars it couldn't read, and a read can't
            # tell the truth either, so neither answers with an empty store.
            if for_write:
                raise
            raise ChatSyncError("unavailable", "The saved drafts and stars are unreadable right now")
        state = _normalized(raw)
        now = self.clock() if now is None else now
        _prune_expired(state, now)
        _prune_cap(state["drafts"], MAX_DRAFTS)
        _prune_cap(state["stars"], MAX_STARS)
        _prune_size(state)
        return state

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        """Load, let the caller change, then save: all under the file lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            state = self._load(for_write=True)
            before = _encoded(state)
            yield state
            after = _encoded(state)
            if after != before:
                self._save(after)

    def _save(self, encoded: str) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.chmod(0o600)
            temporary.replace(self.path)
            self.path.chmod(0o600)
        except BaseException:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise


# --- Helpers ---------------------------------------------------------------------


def _request(body: Any) -> tuple[str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Validated installation, draft changes and star changes, or ChatSyncError."""
    if not isinstance(body, dict):
        raise ChatSyncError("invalid", "Expected a JSON object")
    installation = body.get("installation_id")
    if not isinstance(installation, str) or not _INSTALLATION.match(installation):
        raise ChatSyncError("invalid", "installation_id must be a plain id")
    device = body.get("device")
    if device is not None and not isinstance(device, str):
        raise ChatSyncError("invalid", "device must be text")
    drafts = _draft_changes(body.get("drafts", {}))
    stars = _star_changes(body.get("stars", {}))
    return installation, drafts, stars


def _draft_changes(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        raise ChatSyncError("invalid", "drafts must be an object keyed by chat id")
    drafts: dict[str, dict[str, Any]] = {}
    for key, entry in value.items():
        chat_id = _chat_id(key)
        parsed = _draft_entry(entry)
        # A single draft (with its key) must fit the file by itself, or
        # accepting it would evict every other draft and then drop it on the
        # same write. The key can be up to 200 multi-byte characters.
        reserve = _encoded_size({"by": "x" * 64, "received": 0.0}) + 64
        if _encoded_size(chat_id) + _encoded_size(parsed) > MAX_TOTAL_BYTES - reserve:
            raise ChatSyncError("too_large", "A draft is too large to keep")
        drafts[chat_id] = parsed
    return drafts


def _star_changes(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        raise ChatSyncError("invalid", "stars must be an object keyed by chat id")
    return {_chat_id(key): _star_entry(entry) for key, entry in value.items()}


def _chat_id(key: Any) -> str:
    if not isinstance(key, str) or not 1 <= len(key) <= MAX_CHAT_ID_CHARS:
        raise ChatSyncError("invalid", f"A chat id is 1 to {MAX_CHAT_ID_CHARS} characters")
    if any(unicodedata.category(char) == "Cc" for char in key):
        raise ChatSyncError("invalid", "A chat id has no control characters")
    try:
        key.encode("utf-8")
    except UnicodeEncodeError:
        raise ChatSyncError("invalid", "A chat id isn't UTF-8 text") from None
    return key


def _string(value: Any, limit: int, what: str) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ChatSyncError("invalid", f"{what} must be text of at most {limit} characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ChatSyncError("invalid", f"{what} isn't UTF-8 text") from None
    return value


def _updated_at(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ChatSyncError("invalid", "updated_at must be epoch milliseconds")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise ChatSyncError("invalid", "updated_at must be epoch milliseconds") from None
    if not math.isfinite(number) or not 0 <= number < MAX_AT_MS:
        raise ChatSyncError("invalid", f"updated_at must be from 0 to before {MAX_AT_MS} ms")
    return number


def _quote(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ChatSyncError("invalid", "Each quote is an object with author and text")
    quote = {
        "author": _string(raw.get("author"), MAX_AUTHOR_CHARS, "A quote's author"),
        "text": _string(raw.get("text"), MAX_TEXT_CHARS, "A quote's text"),
    }
    comment = raw.get("comment")
    if comment is not None:
        quote["comment"] = _string(comment, MAX_COMMENT_CHARS, "A quote's comment")
    return quote


def _draft_entry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ChatSyncError("invalid", "Each draft is an object")
    cleared = raw.get("cleared", False)
    if not isinstance(cleared, bool):
        raise ChatSyncError("invalid", "cleared is true or false")
    updated_at = _updated_at(raw.get("updated_at"))
    if cleared:
        return {"cleared": True, "updated_at": updated_at}
    text = _string(raw.get("text"), MAX_TEXT_CHARS, "A draft's text")
    quotes_raw = raw.get("quotes", [])
    if not isinstance(quotes_raw, list) or len(quotes_raw) > MAX_QUOTES:
        raise ChatSyncError("invalid", f"quotes is a list of up to {MAX_QUOTES} quotes")
    quotes = [_quote(item) for item in quotes_raw]
    return {"text": text, "quotes": quotes, "updated_at": updated_at}


def _star_entry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ChatSyncError("invalid", "Each star is an object")
    starred = raw.get("starred")
    if not isinstance(starred, bool):
        raise ChatSyncError("invalid", "starred is true or false")
    return {"starred": starred, "updated_at": _updated_at(raw.get("updated_at"))}


def _stored_meta(entry: dict[str, Any]) -> dict[str, Any] | None:
    by = entry.get("by")
    if not isinstance(by, str) or not _INSTALLATION.match(by):
        return None
    received = entry.get("received")
    if isinstance(received, bool) or not isinstance(received, (int, float)):
        return None
    try:
        received = float(received)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(received) or received < 0:
        return None
    return {"by": by, "received": received}


def _stored_draft(key: Any, raw: Any) -> dict[str, Any] | None:
    try:
        _chat_id(key)
        if not isinstance(raw, dict):
            return None
        meta = _stored_meta(raw)
        if meta is None:
            return None
        entry = _draft_entry(raw)
    except ChatSyncError:
        return None
    entry.update(meta)
    return entry


def _stored_star(key: Any, raw: Any) -> dict[str, Any] | None:
    try:
        _chat_id(key)
        if not isinstance(raw, dict):
            return None
        meta = _stored_meta(raw)
        if meta is None:
            return None
        entry = _star_entry(raw)
    except ChatSyncError:
        return None
    entry.update(meta)
    return entry


def _normalized(raw: Any) -> dict[str, Any]:
    state: dict[str, Any] = {"version": VERSION, "revision": 0, "drafts": {}, "stars": {}}
    if not isinstance(raw, dict):
        return state
    revision = raw.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool) and revision >= 0:
        state["revision"] = revision
    drafts = raw.get("drafts")
    if isinstance(drafts, dict):
        for key, entry in drafts.items():
            parsed = _stored_draft(key, entry)
            if parsed is not None:
                state["drafts"][key] = parsed
    stars = raw.get("stars")
    if isinstance(stars, dict):
        for key, entry in stars.items():
            parsed = _stored_star(key, entry)
            if parsed is not None:
                state["stars"][key] = parsed
    return state


def _same(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Whether two stored entries say the same thing (the server's received time aside)."""
    return ({key: value for key, value in existing.items() if key != "received"}
            == {key: value for key, value in candidate.items() if key != "received"})


def _prune_expired(state: dict[str, Any], now: float) -> bool:
    expired = [key for key, entry in state["drafts"].items()
               if entry.get("cleared") and now - entry["received"] > TOMBSTONE_TTL_S]
    for key in expired:
        del state["drafts"][key]
    return bool(expired)


def _prune_cap(entries: dict[str, dict[str, Any]], limit: int) -> bool:
    if len(entries) <= limit:
        return False
    ordered = sorted(entries.items(), key=lambda item: (item[1]["updated_at"], item[0]))
    for key, _ in ordered[:len(entries) - limit]:
        del entries[key]
    return True


def _encoded_size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))


def _prune_size(state: dict[str, Any], *, raise_on_exceed: bool = False) -> bool:
    total = len(_encoded(state).encode("utf-8"))
    if total <= MAX_TOTAL_BYTES:
        return False
    ordered = sorted(
        ((entry["updated_at"], kind, key)
         for kind in ("drafts", "stars")
         for key, entry in state[kind].items()),
    )
    dropped = False
    remaining: list[tuple[float, str, str]] = []
    # Drop the oldest entries in one sorted pass using each entry's encoded
    # size, then verify with a full encode so an estimate error can't leave
    # the file over the cap.
    for index, (_, kind, key) in enumerate(ordered):
        if total <= MAX_TOTAL_BYTES:
            remaining = ordered[index:]
            break
        entry = state[kind][key]
        total -= _encoded_size(key) + 1 + _encoded_size(entry) + 1
        del state[kind][key]
        dropped = True
    for _, kind, key in remaining:
        if len(_encoded(state).encode("utf-8")) <= MAX_TOTAL_BYTES:
            break
        if key in state[kind]:
            del state[kind][key]
            dropped = True
    if len(_encoded(state).encode("utf-8")) > MAX_TOTAL_BYTES and raise_on_exceed:
        raise ChatSyncError("too_large", "The synced drafts and stars are too large to keep")
    return dropped


def _public(state: dict[str, Any], now: float) -> dict[str, Any]:
    drafts = {}
    for key, entry in state["drafts"].items():
        if entry.get("cleared"):
            drafts[key] = {"cleared": True, "updated_at": entry["updated_at"], "by": entry["by"]}
        else:
            drafts[key] = {
                "text": entry["text"],
                "quotes": [dict(quote) for quote in entry["quotes"]],
                "updated_at": entry["updated_at"],
                "by": entry["by"],
            }
    stars = {key: {"starred": entry["starred"], "updated_at": entry["updated_at"], "by": entry["by"]}
             for key, entry in state["stars"].items()}
    return {"revision": state["revision"], "server_time": float(now), "drafts": drafts, "stars": stars}


def _encoded(state: dict[str, Any]) -> str:
    return json.dumps(state, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n"


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # The same locking as prefs_store: flock where there is one, a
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
