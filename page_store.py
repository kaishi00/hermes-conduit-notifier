"""Pages: HTML documents Hermes publishes and keeps updating, kept on the host
(hermes-conduit: Pages).

A page is a self-contained HTML document with a title. Each publish of the
same page adds a version; the newest is the current one, and older ones stay
readable until a page has more than ``MAX_VERSIONS`` (the oldest go first).
A profile's pages together keep at most ``MAX_TOTAL_BYTES``: a publish past
it drops that page's own oldest versions to make room, and is refused when
that isn't enough.
A page also keeps a small key/value store of its own (``data.json``), which
Conduit's viewer writes through ``window.hermes.storage``, so a tracker or a
checklist remembers what the user did. Hermes reads it with ``conduit_page_data``.

A page of kind ``card`` is a card instead (page_card): each version is the
markup of a reply's ``ui`` block, whose live values ``refill`` rewrites in
place, so looking again adds no version. A page keeps the kind it began with.

Every page lives in the profile's ``conduit-pages/<page_id>/`` folder:
``meta.json``, ``v<N>.html`` (a card's ``v<N>.ui``) per version and ``data.json``. Each file is
written to a temporary name and moved into place, under one lock file for
the profile's pages, since the dashboard and the agent's tools write from
different processes. The dashboard loads this module through the plugin's
package, so it imports nothing but the standard library.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

DIR_NAME = "conduit-pages"
META_NAME = "meta.json"
DATA_NAME = "data.json"
# The ids of its chat a kept card's page is known by.
MAX_KEPT_SESSIONS = 8
LOCK_NAME = ".lock"

MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_VERSIONS = 50
MAX_DATA_BYTES = 256 * 1024
MAX_PAGES = 500
# Everything a profile's pages keep, versions and data together: the
# per-page limits alone would allow tens of gigabytes (Eric, 2026-12-08).
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_TITLE_CHARS = 200
MAX_DESCRIPTION_CHARS = 500
MAX_NOTE_CHARS = 200
MAX_SESSION_CHARS = 200
# The slug part of a new page's id; the random suffix follows it.
MAX_SLUG_CHARS = 40

HTML = "html"
CARD = "card"

PAGE_ID = re.compile(r"[a-z0-9-]{3,64}")
# Not "." or "..": a client's URL library reads those as path steps, so `data/..` is the page's own route.
DATA_KEY = re.compile(r"(?!\.{1,2}$)[A-Za-z0-9._-]{1,128}")

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(root: Path) -> threading.Lock:
    try:
        key = os.path.realpath(root)
    except (TypeError, ValueError, OSError):
        key = str(root)
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


class PageError(ValueError):
    """A request this store refuses; ``code`` is a short machine word:
    ``not_found``, ``too_large``, ``too_many``, ``full``, ``bad_key`` or
    ``invalid``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def directive(page_id: str, version: Optional[int] = None) -> str:
    """The line a reply puts on its own to show the page in Conduit."""
    return f'::page{{id="{page_id}"}}' if version is None else f'::page{{id="{page_id}" v="{version}"}}'


class PageStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(home) / DIR_NAME
        self.clock = clock

    # --- What Conduit and the tools call ----------------------------------------

    def publish(self, title: Any, html: Any, page_id: Any = None, description: Any = None, note: Any = None,
                session_id: Any = None, kind: str = HTML) -> dict[str, Any]:
        """A new page, or a new version of ``page_id``. Answers the page's
        meta (with its versions). A ``card`` page's ``html`` is its markup."""
        with self._locked():
            return self._publish(title, html, page_id, description, note, session_id, kind, None)

    def keep(self, title: Any, markup: str, sessions: list[str], key: str,
             same: Callable[[str], bool]) -> tuple[dict[str, Any], bool]:
        """A chat's card as a page, and whether it's a new one: a new version
        of the page it was kept as before, or that page as it is when ``same``
        says its markup is this card's. Found and written under one lock, and
        known by every id the chat has had."""
        sessions = [_text(each, MAX_SESSION_CHARS, "session_id", required=True) for each in sessions]
        with self._locked():
            page = self._kept_from(sessions, key)
            before = page["kept"]["session_ids"] if page else []
            kept = {"session_ids": list(dict.fromkeys([*sessions, *before]))[:MAX_KEPT_SESSIONS], "key": key} \
                if sessions else None
            if page and same(self.html(page["id"])[0]):
                if kept != page["kept"]:
                    page["kept"] = kept
                    _write(self.root / page["id"] / META_NAME, _encoded(page))
                return page, False
            meta = self._publish(title, markup, page["id"] if page else None, None, None,
                                 sessions[0] if sessions else None, CARD, kept)
            return meta, page is None

    def _publish(self, title: Any, html: Any, page_id: Any, description: Any, note: Any, session_id: Any,
                 kind: str, kept: Optional[dict[str, Any]]) -> dict[str, Any]:
        title = _text(title, MAX_TITLE_CHARS, "title", required=True)
        description = _text(description, MAX_DESCRIPTION_CHARS, "description")
        note = _text(note, MAX_NOTE_CHARS, "note")
        session = _text(session_id, MAX_SESSION_CHARS, "session_id")
        if not isinstance(html, str) or not html.strip():
            raise PageError("invalid", "html is the page's whole HTML document")
        body = html.encode("utf-8")
        if len(body) > MAX_HTML_BYTES:
            raise PageError("too_large", f"The page is {len(body):,} bytes; a version holds at most "
                                         f"{MAX_HTML_BYTES:,} (2 MB)")
        now = float(self.clock())
        if page_id is None or page_id == "":
            meta = self._new_page(title, description, now)
            meta["kind"] = kind
        else:
            meta = self._meta(page_id)
            if meta["kind"] != kind:
                raise PageError("invalid", f"Page {meta['id']} is a card: pass card, not html"
                                if meta["kind"] == CARD else f"Page {meta['id']} is HTML: pass html, not card")
            meta["title"] = title
            if description is not None:
                meta["description"] = description
        if kept:
            meta["kept"] = kept
        try:
            dropped = self._add_version(meta, body, now, session, note)
        except BaseException:
            if not meta["versions"]:  # a new page that never got its first version
                shutil.rmtree(self.root / meta["id"], ignore_errors=True)
            raise
        for version in dropped:
            _unlink(self._file(meta, version["n"]))
        return meta

    def _add_version(self, meta: dict[str, Any], body: bytes, now: float, session: Optional[str],
                     note: Optional[str]) -> list[dict[str, Any]]:
        """Writes the version's file, then the meta that names it; answers the
        versions past ``MAX_VERSIONS``, whose files go once the meta is saved."""
        number = max((v["n"] for v in meta["versions"]), default=0) + 1
        folder = self.root / meta["id"]
        kept = meta["versions"][-(MAX_VERSIONS - 1):] if MAX_VERSIONS > 1 else []
        # The profile's allowance: this page's oldest versions give way
        # first, and the publish is refused when even that leaves no room.
        entry = {"n": number, "created_at": now, "size": len(body), "session_id": session, "note": note}

        def meta_bytes(versions: list[dict[str, Any]]) -> int:
            return len(_encoded({**meta, "versions": versions, "current": number, "updated_at": now}))

        # What the folder holds now, less the files that go, plus the ones written: the meta grows too.
        over = self.used() - sum(v["size"] for v in meta["versions"]) + sum(v["size"] for v in kept) \
            + len(body) - self._size(folder / META_NAME) + meta_bytes([*kept, entry]) - MAX_TOTAL_BYTES
        while over > 0 and kept:
            before = meta_bytes([*kept, entry])
            over -= kept.pop(0)["size"] + before - meta_bytes([*kept, entry])
        if over > 0:
            raise PageError("full", f"This profile's pages hold {MAX_TOTAL_BYTES // (1024 * 1024)} MB, the most "
                                    f"they keep, and this version needs {over:,} bytes more. Ask the user to "
                                    f"delete a page they no longer use in Conduit's Pages.")
        _write(self._file(meta, number), body)
        updated = {**meta, "versions": [*kept, entry], "current": number, "updated_at": now}
        try:
            _write(folder / META_NAME, _encoded(updated))
        except BaseException:
            # No meta names it: left there, it would count against the allowance and never be listed.
            _unlink(self._file(meta, number))
            raise
        dropped = [v for v in meta["versions"] if v not in kept]
        meta.update(updated)
        return dropped

    def _file(self, meta: dict[str, Any], number: int) -> Path:
        return self.root / meta["id"] / f"v{number}.{'ui' if meta['kind'] == CARD else 'html'}"

    def _kept_from(self, sessions: list[str], key: str) -> Optional[dict[str, Any]]:
        """The page a chat's card (known by any of the chat's ids) was kept as."""
        for folder in self._folders():
            meta = self._read_meta(folder.name)
            kept = meta and meta["kept"]
            if kept and kept["key"] == key and not set(sessions).isdisjoint(kept["session_ids"]):
                return meta
        return None

    def refill(self, page_id: Any, version: int, was: str, markup: str) -> dict[str, Any]:
        """Puts what a card's version was filled with again in its place,
        unless it changed since it was read; answers the page's meta."""
        body = markup.encode("utf-8")
        with self._locked():
            meta = self._meta(page_id)
            text, _ = self.html(page_id, version)
            if text != was:
                return meta
            grown = len(body) - len(was.encode("utf-8"))
            if grown > 0 and self.used() + grown > MAX_TOTAL_BYTES:
                raise PageError("full", f"This profile's pages hold {MAX_TOTAL_BYTES // (1024 * 1024)} MB, the most "
                                        "they keep.")
            _write(self._file(meta, version), body)
            entry = next(entry for entry in meta["versions"] if entry["n"] == version)
            entry.update(size=len(body), refreshed_at=float(self.clock()))
            _write(self.root / meta["id"] / META_NAME, _encoded(meta))
            return meta

    @staticmethod
    def _size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def used(self) -> int:
        """The bytes the profile's pages keep: every file in every page's folder."""
        total = 0
        for folder in self._folders():
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def pages(self) -> list[dict[str, Any]]:
        """Every page, the one updated last first, without its versions."""
        found = []
        for folder in self._folders():
            meta = self._read_meta(folder.name)
            if meta is not None:
                found.append(summary(meta))
        return sorted(found, key=lambda page: (-page["updated_at"], page["id"]))

    def page(self, page_id: Any) -> dict[str, Any]:
        """The page's meta, with its versions."""
        return self._meta(page_id)

    def html(self, page_id: Any, version: Optional[int] = None) -> tuple[str, int]:
        """The HTML (a card's markup) of the current version, or of ``version``, and its number."""
        meta = self._meta(page_id)
        number = meta["current"] if version is None else version
        if not isinstance(number, int) or isinstance(number, bool) or number not in {v["n"] for v in meta["versions"]}:
            raise PageError("not_found", f"Page {meta['id']} has no version {version}")
        try:
            return self._file(meta, number).read_text(encoding="utf-8"), number
        except FileNotFoundError:
            raise PageError("not_found", f"Version {number} of page {meta['id']} is no longer on the host") from None

    def version(self, page_id: Any, version: Optional[int] = None) -> tuple[dict[str, Any], str, dict[str, Any]]:
        """A page's meta, a version's text and that version's entry, as they
        stood together: a publish can't come between them."""
        with self._locked():
            meta = self.page(page_id)
            body, number = self.html(meta["id"], version)
            return meta, body, next(entry for entry in meta["versions"] if entry["n"] == number)

    def delete(self, page_id: Any) -> None:
        with self._locked():
            meta = self._meta(page_id)
            shutil.rmtree(self.root / meta["id"])

    def data(self, page_id: Any) -> dict[str, Any]:
        """The page's saved data, key by key."""
        meta = self._meta(page_id)
        return self._read_data(meta["id"])

    def set_data(self, page_id: Any, key: Any, value: Any) -> None:
        key = data_key(key)
        try:
            encoded_value = json.dumps(value, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            raise PageError("invalid", "value must be JSON") from None
        with self._locked():
            meta = self._meta(page_id)
            data = self._read_data(meta["id"], for_write=True)
            data[key] = json.loads(encoded_value)
            encoded = _encoded(data)
            if len(encoded) > MAX_DATA_BYTES:
                raise PageError("too_large", f"A page keeps at most {MAX_DATA_BYTES:,} bytes of data (256 KB); "
                                             f"this would make it {len(encoded):,}")
            path = self.root / meta["id"] / DATA_NAME
            over = self.used() - self._size(path) + len(encoded) - MAX_TOTAL_BYTES
            if over > 0:
                raise PageError("full", f"This profile's pages hold {MAX_TOTAL_BYTES // (1024 * 1024)} MB, the most "
                                        f"they keep, and saving this needs {over:,} bytes more.")
            _write(path, encoded)

    def remove_data(self, page_id: Any, key: Any) -> bool:
        """Removes ``key``; answers whether it was there."""
        key = data_key(key)
        with self._locked():
            meta = self._meta(page_id)
            data = self._read_data(meta["id"], for_write=True)
            if key not in data:
                return False
            del data[key]
            _write(self.root / meta["id"] / DATA_NAME, _encoded(data))
            return True

    # --- The files ----------------------------------------------------------------

    def _folders(self) -> list[Path]:
        try:
            return [entry for entry in self.root.iterdir() if entry.is_dir() and PAGE_ID.fullmatch(entry.name)]
        except (FileNotFoundError, NotADirectoryError):
            return []

    def _new_page(self, title: str, description: Optional[str], now: float) -> dict[str, Any]:
        if len(self._folders()) >= MAX_PAGES:
            raise PageError("too_many", f"This profile has {MAX_PAGES} pages, the most it keeps; delete one first")
        for _ in range(8):
            candidate = f"{_slug(title)}-{secrets.token_hex(3)}"
            try:
                (self.root / candidate).mkdir(parents=True, mode=0o700)
            except FileExistsError:
                continue
            return {"id": candidate, "title": title, "description": description, "created_at": now,
                    "updated_at": now, "versions": [], "current": 0, "kind": HTML, "kept": None}
        raise PageError("invalid", "Couldn't pick a free id for the page; try again")

    def _meta(self, page_id: Any) -> dict[str, Any]:
        if not isinstance(page_id, str) or not PAGE_ID.fullmatch(page_id):
            raise PageError("not_found", f"No page {page_id!r} on this host")
        meta = self._read_meta(page_id)
        if meta is None:
            raise PageError("not_found", f"No page {page_id} on this host")
        return meta

    def _read_meta(self, page_id: str) -> Optional[dict[str, Any]]:
        """The page's meta as written, or None for a page that isn't there or
        whose meta can't be read."""
        try:
            raw = json.loads((self.root / page_id / META_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return _normalized(raw, page_id)

    def _read_data(self, page_id: str, *, for_write: bool = False) -> dict[str, Any]:
        """A missing or garbled file reads as no data. One that's there but
        can't be read raises when read for a write, so a write never
        replaces every other key."""
        try:
            raw = json.loads((self.root / page_id / DATA_NAME).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            return {}
        except OSError:
            if for_write:
                raise
            return {}
        if not isinstance(raw, dict):
            return {}
        return {key: value for key, value in raw.items() if isinstance(key, str) and DATA_KEY.fullmatch(key)}

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """One writer at a time for the profile's pages: the dashboard saves a
        page's data while the agent's tool publishes, in another process."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.root / LOCK_NAME
        with _lock_for(self.root), open(lock_path, "a+b") as handle, _exclusive(handle):
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            yield


# --- Helpers ---------------------------------------------------------------------


def summary(meta: dict[str, Any]) -> dict[str, Any]:
    """A page's meta as a list row: no versions, their count instead."""
    row = {key: value for key, value in meta.items() if key not in ("versions", "kept")}
    row["version_count"] = len(meta["versions"])
    return row


def data_key(value: Any) -> str:
    if not isinstance(value, str) or not DATA_KEY.fullmatch(value):
        raise PageError("bad_key", "A data key is 1 to 128 letters, digits, dots, dashes or underscores, and not . or ..")
    return value


def _text(value: Any, limit: int, name: str, *, required: bool = False) -> Optional[str]:
    """``value`` without control characters, trimmed and cut to ``limit``."""
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise PageError("invalid", f"{name} is text")
    text = "".join(char for char in value if unicodedata.category(char) != "Cc" or char in "\n\t").strip()
    if required and not text:
        raise PageError("invalid", f"{name} can't be empty")
    return text[:limit] if text else None


def _slug(title: str) -> str:
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:MAX_SLUG_CHARS].strip("-")
    return slug or "page"


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < 0:
        return None
    return float(value)


def _normalized(raw: Any, page_id: str) -> Optional[dict[str, Any]]:
    """A meta file as this store writes it, or None when it isn't one."""
    if not isinstance(raw, dict) or raw.get("id") != page_id:
        return None
    versions = []
    for entry in raw.get("versions") if isinstance(raw.get("versions"), list) else []:
        if not isinstance(entry, dict) or isinstance(entry.get("n"), bool) or not isinstance(entry.get("n"), int):
            continue
        versions.append({"n": entry["n"], "created_at": _number(entry.get("created_at")) or 0.0,
                         "size": entry.get("size") if isinstance(entry.get("size"), int) else 0,
                         "session_id": entry.get("session_id") if isinstance(entry.get("session_id"), str) else None,
                         "note": entry.get("note") if isinstance(entry.get("note"), str) else None})
        refreshed = _number(entry.get("refreshed_at"))
        if refreshed is not None:
            versions[-1]["refreshed_at"] = refreshed
    if not versions:
        return None
    versions.sort(key=lambda entry: entry["n"])
    title = raw.get("title") if isinstance(raw.get("title"), str) and raw.get("title") else page_id
    description = raw.get("description") if isinstance(raw.get("description"), str) else None
    current = raw.get("current")
    if current not in {entry["n"] for entry in versions}:
        current = versions[-1]["n"]
    kept = raw.get("kept")
    ids = kept.get("session_ids") if isinstance(kept, dict) else None
    if not (isinstance(ids, list) and all(isinstance(each, str) for each in ids) and isinstance(kept.get("key"), str)):
        kept = None
    created = _number(raw.get("created_at")) or versions[0]["created_at"]
    return {"id": page_id, "title": title, "description": description, "created_at": created,
            "updated_at": _number(raw.get("updated_at")) or created, "versions": versions, "current": current,
            "kind": CARD if raw.get("kind") == CARD else HTML, "kept": kept}


def _encoded(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _write(path: Path, body: bytes) -> None:
    """``body`` at ``path``, whole or not at all."""
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(body)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        _unlink(Path(temporary))
        raise


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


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
