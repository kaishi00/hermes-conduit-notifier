"""Composer drafts and starred chats synced across devices, kept on the host
so every Conduit signed in to this profile shares them.

Conduit decides what a draft and a star mean: this file keeps, per chat, the
newest draft (its text and the messages it quotes) and whether the chat is
starred. Each entry carries the device's own ``updated_at`` (epoch
milliseconds) and the installation that sent it, with the device's name
beside it (``by_name``, echoing the request's optional ``device``): the
newest ``updated_at`` wins, ties broken by the installation id, so devices
with skewed clocks settle on one copy. A cleared draft stays as a tombstone
for 30 days so an offline device learns it was sent or cleared; tombstones
age out by the host's own clock when the file is read, and a sync persists
that pruning even when the request changes nothing. Drafts are capped at 200
and stars at 2,000, and the whole file stays within 512 KB by dropping the
oldest entries.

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
# A device's name in an entry's ``by_name``, as prefs_store's.
MAX_DEVICE_NAME_CHARS = 60
TOMBSTONE_TTL_S = 30 * 24 * 60 * 60
# The whole file, encoded.
MAX_TOTAL_BYTES = 512 * 1024
# The revision the single-draft fit check counts: room for the digits a
# revision gains over the store's life, so a draft that fits alone today
# can't outgrow the file as uploads mount up.
_REVISION_SLACK = 999_999_999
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
        now = self.clock()
        installation, device, drafts, stars = _request(body, now)
        with self._locked() as state:
            changed = False
            renamed: list[tuple[str, str]] = []
            for kind, entries in (("drafts", drafts), ("stars", stars)):
                for key, entry in entries.items():
                    existing = state[kind].get(key)
                    if existing is not None and (entry["updated_at"], installation) < (
                            existing["updated_at"], existing["by"]):
                        continue
                    candidate = {**entry, "by": installation, "by_name": device, "received": now}
                    if existing is not None and _same(existing, candidate):
                        if existing.get("by_name", "") != device:
                            renamed.append((kind, key))
                        continue
                    state[kind][key] = candidate
                    changed = True
            if _prune_cap(state["drafts"], MAX_DRAFTS):
                changed = True
            if _prune_cap(state["stars"], MAX_STARS):
                changed = True
            if changed:
                state["revision"] += 1
            # The loaded state was already pruned to fit, so this can only
            # drop records after the changes above, whose bump is counted.
            _prune_size(state, raise_on_exceed=True)
            # A rename refreshes the name on records whose content didn't
            # change, keeping their received time so a tombstone's TTL isn't
            # renewed and skipping names that wouldn't fit the size cap so a
            # rename never evicts another record. The fit check includes the
            # revision bump a rename-only sync would persist.
            if renamed:
                bump = not changed
                if bump:
                    state["revision"] += 1
                total = len(_encoded(state).encode("utf-8"))
                refreshed = False
                for kind, key in renamed:
                    existing = state[kind].get(key)
                    if existing is None or existing.get("by_name", "") == device:
                        continue
                    candidate = {**existing, "by_name": device}
                    delta = _encoded_size(candidate) - _encoded_size(existing)
                    if total + delta > MAX_TOTAL_BYTES:
                        continue
                    state[kind][key] = candidate
                    total += delta
                    changed = refreshed = True
                if bump and not refreshed:
                    state["revision"] -= 1
            return _public(state, now)

    # --- Storage -------------------------------------------------------------

    def _load(self, *, for_write: bool = False, now: Any = None) -> dict[str, Any]:
        state, _ = self._load_pruned(for_write=for_write, now=now)
        return state

    def _load_pruned(self, *, for_write: bool = False, now: Any = None) -> tuple[dict[str, Any], bool]:
        """The kept state and whether reading it dropped anything (expired
        tombstones, entries over a cap or the size limit), so a write can
        persist that pruning even when its request changes nothing."""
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
        pruned = _prune_expired(state, now)
        pruned = _prune_cap(state["drafts"], MAX_DRAFTS) or pruned
        pruned = _prune_cap(state["stars"], MAX_STARS) or pruned
        pruned = _prune_size(state) or pruned
        return state, pruned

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
            state, pruned = self._load_pruned(for_write=True)
            # Pruning on the way in is a change to save too.
            before = None if pruned else _encoded(state)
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


def _request(body: Any, now: float) -> tuple[str, str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Validated installation, device name, draft changes and star changes,
    or ChatSyncError."""
    if not isinstance(body, dict):
        raise ChatSyncError("invalid", "Expected a JSON object")
    installation = body.get("installation_id")
    if not isinstance(installation, str) or not _INSTALLATION.match(installation):
        raise ChatSyncError("invalid", "installation_id must be a plain id")
    device = body.get("device")
    if device is not None and not isinstance(device, str):
        raise ChatSyncError("invalid", "device must be text")
    device_name = _line(device, MAX_DEVICE_NAME_CHARS) or "Conduit"
    drafts = _draft_changes(body.get("drafts", {}), installation, device_name, now)
    stars = _star_changes(body.get("stars", {}))
    return installation, device_name, drafts, stars


def _line(value: Any, limit: int) -> str:
    """One line of printable text, trimmed, as prefs_store's; empty when
    ``value`` isn't text."""
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(char if char.isprintable() else " " for char in value).split())
    return text[:limit]


def _draft_changes(value: Any, installation: str, device: str,
                   now: float) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        raise ChatSyncError("invalid", "drafts must be an object keyed by chat id")
    drafts: dict[str, dict[str, Any]] = {}
    for key, entry in value.items():
        chat_id = _chat_id(key)
        parsed = _draft_entry(entry)
        # A single draft (with its key and the entry's own metadata, as it is
        # stored) must fit the file by itself, or accepting it would evict
        # every other draft and then drop it on the same write. Measured on
        # the whole file holding only this draft: the key can be up to 200
        # multi-byte characters, the installation id 64, and the revision
        # counts its digits' slack.
        single = {
            "version": VERSION,
            "revision": _REVISION_SLACK,
            "drafts": {chat_id: {**parsed, "by": installation, "by_name": device, "received": now}},
            "stars": {},
        }
        if len(_encoded(single).encode("utf-8")) > MAX_TOTAL_BYTES:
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
    meta = {"by": by, "received": received}
    # Only a record that carries a device name keeps one: an older stored
    # record isn't grown by loading it, so a file close to the size cap can't
    # tip _prune_size into dropping a draft over bytes it never held.
    name = _line(entry.get("by_name"), MAX_DEVICE_NAME_CHARS)
    if name:
        meta["by_name"] = name
    return meta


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
    """Whether two stored entries say the same thing (the host's received time
    and the device's name aside: neither counts as a change)."""
    return ({key: value for key, value in existing.items() if key not in ("received", "by_name")}
            == {key: value for key, value in candidate.items() if key not in ("received", "by_name")})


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
            drafts[key] = {"cleared": True, "updated_at": entry["updated_at"], "by": entry["by"],
                           "by_name": entry.get("by_name", "")}
        else:
            drafts[key] = {
                "text": entry["text"],
                "quotes": [dict(quote) for quote in entry["quotes"]],
                "updated_at": entry["updated_at"],
                "by": entry["by"],
                "by_name": entry.get("by_name", ""),
            }
    stars = {key: {"starred": entry["starred"], "updated_at": entry["updated_at"], "by": entry["by"],
                   "by_name": entry.get("by_name", "")}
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
