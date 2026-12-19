"""A project's pinboard (hermes-conduit FEATURE_MAP "Project pinboard").

Each project folder can keep notes, files and links that every chat in it
draws on, whichever profile or app made the chat: the phone's and the
desktop's project page show them in a Pinned section, and a new chat in the
folder starts with the notes' text and a one-line list of the rest. They
live with the project, in a hidden folder inside it::

    <project>/.conduit/pinned/
        index.json     the items, who pinned each, and the board's revision
        notes/<id>.md  a note's text
        files/<name>   a pinned file

so the bot reads them as ordinary files and the Folder views browse them.
In a git repository the folder is kept out of git through
``.git/info/exclude``, so the project's ``.gitignore`` never changes.

Every change counts up the board's ``rev`` and logs one line naming what
changed (the last KEEP_CHANGES). A chat's turn is told the board once
(``note``): the full block in a chat that holds no copy of it, and a single
line naming what changed in a chat that was told an older revision. Which
revision a chat was told is read back from what Hermes replays of earlier
turns' injected context (standing_notes.replayed), by the ``[pinboard <id>
rev <n>]`` mark each block carries, so nothing per chat is stored here.

A board is the user's only when this host made it: ``index.json`` carries a
seal, an HMAC of the board's id under a key kept in the user's home
(``~/.conduit/pinboard.key``). A board that came with a clone or a download
has none this host can check, so it is never told to a chat as the user's
instructions and the routes show it empty; pinning there starts the user's
own board.

The dashboard loads this module by path, so it imports nothing from the
plugin package.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, Optional
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

FOLDER = ".conduit"
PINNED = "pinned"
INDEX = "index.json"
NOTES = "notes"
FILES = "files"
VERSION = 1
KINDS = ("note", "file", "link")

MAX_ITEMS = 100
MAX_TITLE = 120
MAX_LINE = 200
MAX_BY = 80
MAX_NOTE = 8000
MAX_URL = 2048
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_NAME_BYTES = 255
KEEP_CHANGES = 30
# Eric, 2026-12-19: a new chat gets the notes' full text, about 2,000
# characters in all; past that a note is named with where to read it.
NOTE_BUDGET = 2000
# Files and links listed one line each; past this, the index has the rest.
LISTED = 40
# Changes a one-line note names before "and N more".
NAMED_CHANGES = 4
# How far up from a chat's folder a pinboard is looked for.
LOOK_UP = 12

MARK = re.compile(r"\[pinboard ([0-9a-f]{8,32}) rev (\d+)( changed)?\]")

_thread_lock = threading.Lock()

# The key that seals this host's boards is ~/.conduit/pinboard.key, or the
# file CONDUIT_PINBOARD_KEY names (tests).
_keys: dict[str, bytes] = {}


class PinError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def pinned_dir(folder: str) -> str:
    return os.path.join(folder, FOLDER, PINNED)


# --- The board ------------------------------------------------------------------


class Pinboard:
    """The pinboard of the project in ``folder`` (this host's real path, the
    caller's to check). ``git_exclude`` off leaves the repository's own
    folder alone (a hosted or locked install, where nothing writes there)."""

    def __init__(self, folder: str, *, git_exclude: bool = True, clock=time.time) -> None:
        self.folder = folder
        self.dir = pinned_dir(folder)
        self.index = os.path.join(self.dir, INDEX)
        self._git_exclude = git_exclude
        self._clock = clock

    # Reading

    def view(self) -> dict[str, Any]:
        self._check_dir()
        state = read_index(self.index)
        return {"folder": self.folder, "dir": self.dir, "board": state["board"], "rev": state["rev"],
                "items": [self._shown(item) for item in state["items"]]}

    def _shown(self, item: dict[str, Any]) -> dict[str, Any]:
        shown = {key: item[key] for key in ("id", "kind", "title", "line", "by", "pinned_at", "updated_at")
                 if key in item}
        if item.get("url"):
            shown["url"] = item["url"]
        rel = item.get("path")
        if rel:
            path = os.path.join(self.dir, rel)
            shown["path"] = path
            try:
                self._inside(rel)
            except PinError:
                shown["exists"] = False
                return shown
            if item["kind"] == "note":
                shown["text"] = _read_text(path)
            else:
                try:
                    shown["size"] = os.path.getsize(path)
                    shown["exists"] = True
                except OSError:
                    shown["exists"] = False
        return shown

    # Changes

    def add(self, body: dict[str, Any], data: Optional[bytes] = None) -> dict[str, Any]:
        kind = body.get("kind")
        if kind not in KINDS:
            raise PinError(400, "kind must be note, file or link")
        by = _clean_line(body.get("by"), MAX_BY)
        line = _clean_line(body.get("line"), MAX_LINE)
        written = ""
        try:
            with self._locked() as state:
                if len(state["items"]) >= MAX_ITEMS:
                    raise PinError(409, f"A project keeps up to {MAX_ITEMS} pinned items; remove one first")
                now = self._clock()
                item: dict[str, Any] = {"id": secrets.token_hex(6), "kind": kind, "pinned_at": now, "updated_at": now}
                if by:
                    item["by"] = by
                if line:
                    item["line"] = line
                if kind == "note":
                    text = _note_text(body.get("text"))
                    item["title"] = _clean_line(body.get("title"), MAX_TITLE) or _first_line(text)
                    item["path"] = f"{NOTES}/{item['id']}.md"
                    _write_file(os.path.join(self.dir, item["path"]), text.encode("utf-8"))
                    written = item["path"]
                elif kind == "link":
                    item["url"] = _url(body.get("url"))
                    item["title"] = _clean_line(body.get("title"), MAX_TITLE) or (urlparse(item["url"]).hostname or item["url"])
                else:
                    if data is None:
                        raise PinError(400, "data is required")
                    if len(data) > MAX_FILE_BYTES:
                        raise PinError(413, f"A pinned file can be up to {MAX_FILE_BYTES // (1024 * 1024)} MB")
                    name = _free_name(os.path.join(self.dir, FILES), _file_name(body.get("name")))
                    item["path"] = f"{FILES}/{name}"
                    item["title"] = _clean_line(body.get("title"), MAX_TITLE) or name
                    _write_file(os.path.join(self.dir, item["path"]), data)
                    written = item["path"]
                state["items"].insert(0, item)
                _changed(state, f"pinned {kind} “{item['title']}”")
        except BaseException:
            # A save that failed leaves no unlisted file to make the next pin "name 2".
            if written:
                self._discard(written)
            raise
        return {"item": self._shown(item), "rev": state["rev"]}

    def edit(self, body: dict[str, Any]) -> dict[str, Any]:
        replaced = written = ""
        try:
            with self._locked() as state:
                item = _find(state, body.get("id"))
                expected = body.get("expected_updated_at")
                if isinstance(expected, (int, float)) and not isinstance(expected, bool) \
                        and abs(float(expected) - float(item.get("updated_at") or 0)) > 1e-6:
                    raise PinError(409, "This item changed on another device; reload it before saving")
                before = item["title"]
                if "title" in body:
                    title = _clean_line(body.get("title"), MAX_TITLE)
                    if not title:
                        raise PinError(400, "A pinned item needs a title")
                    item["title"] = title
                if "line" in body:
                    line = _clean_line(body.get("line"), MAX_LINE)
                    if line:
                        item["line"] = line
                    else:
                        item.pop("line", None)
                if "url" in body:
                    if item["kind"] != "link":
                        raise PinError(400, "Only a link has an address")
                    item["url"] = _url(body.get("url"))
                if "text" in body:
                    if item["kind"] != "note":
                        raise PinError(400, "Only a note has text")
                    # New text goes in a new file that the index names once
                    # it's saved, so a save that fails leaves the old text
                    # with its revision.
                    path = f"{NOTES}/{item['id']}-{secrets.token_hex(3)}.md"
                    _write_file(self._inside(path), _note_text(body.get("text")).encode("utf-8"))
                    written, replaced = path, item["path"]
                    item["path"] = path
                item["updated_at"] = max(self._clock(), float(item.get("updated_at") or 0) + 0.001)
                named = before if before == item["title"] else f"{before}” (now “{item['title']}"
                _changed(state, f"changed {item['kind']} “{named}”")
        except BaseException:
            if written:
                self._discard(written)
            raise
        if replaced:
            self._discard(replaced)
        return {"item": self._shown(item), "rev": state["rev"]}

    def remove(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._locked() as state:
            item = _find(state, body.get("id"))
            state["items"].remove(item)
            _changed(state, f"removed {item['kind']} “{item['title']}”")
        # Deleted once the index no longer lists it: a save that failed
        # leaves the item and its file as they were.
        if item.get("path"):
            self._discard(item["path"])
        return {"id": item["id"], "rev": state["rev"]}

    def _discard(self, rel: str) -> None:
        """Deletes a file the index no longer names; one left behind lists nothing."""
        try:
            os.remove(self._inside(rel))
        except (OSError, PinError):
            pass

    def _check_dir(self) -> None:
        if _linked_away(self.folder):
            raise PinError(403, "The project's pinned folder is a link; Conduit keeps pins only in the project")

    def _inside(self, rel: str) -> str:
        """An item's file, refused when it (or the folder it's in) leads out of the pinned folder."""
        path = _contained(self.dir, rel)
        if path is None:
            raise PinError(403, "That pinned item leads outside the project's pinned folder")
        return path

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        """Load, let the caller change, then save: all under the board's lock."""
        # Links first, so a linked .conduit never has a folder made through it.
        self._check_dir()
        try:
            os.makedirs(self.dir, exist_ok=True)
        except OSError as exc:
            raise PinError(500, f"Couldn't make the project's pinned folder: {exc.strerror or exc}")
        self._check_dir()
        if self._git_exclude and not exclude_from_git(self.folder):
            raise PinError(500, "Couldn't keep the project's pinned folder out of git (.git/info/exclude "
                                "can't be written); nothing was pinned")
        # The key before the lock and before any write: a key that can't be
        # read refuses the change with nothing written, and a key another
        # process is still writing is waited for without holding the board.
        _key()
        with _thread_lock, open(os.path.join(self.dir, ".lock"), "a+b") as handle, _exclusive(handle):
            state = read_index(self.index)
            if not state["board"]:
                state["board"] = secrets.token_hex(4)
            rev = state["rev"]
            yield state
            if state["rev"] != rev:
                state["seal"] = _seal(state["board"])
                _write_file(self.index, json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8"))


def read_index(path: str) -> dict[str, Any]:
    """The board at ``path``, normalized; an empty one when there is none."""
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as exc:
        raise PinError(500, f"The project's pinboard couldn't be read: {exc}")
    raw = raw if isinstance(raw, dict) else {}
    board = raw.get("board") if isinstance(raw.get("board"), str) and re.fullmatch(r"[0-9a-f]{8,32}", raw["board"]) else ""
    if not board or not _sealed(board, raw.get("seal")):
        # Not a board this host made (a clone's, a download's): none of the user's.
        return {"version": VERSION, "board": "", "rev": 0, "items": [], "changes": []}
    rev = raw.get("rev") if isinstance(raw.get("rev"), int) and not isinstance(raw.get("rev"), bool) else 0
    items = []
    seen = set()
    for value in _listed(raw.get("items")):
        if not isinstance(value, dict) or value.get("kind") not in KINDS:
            continue
        key = value.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{6,32}", key) or key in seen:
            continue
        rel = value.get("path")
        if value["kind"] in ("note", "file") and not _safe_rel(rel):
            continue
        seen.add(key)
        item = {"id": key, "kind": value["kind"], "title": _clean_line(value.get("title"), MAX_TITLE) or key,
                "pinned_at": _number(value.get("pinned_at")), "updated_at": _number(value.get("updated_at"))}
        for field, limit in (("line", MAX_LINE), ("by", MAX_BY)):
            text = _clean_line(value.get(field), limit)
            if text:
                item[field] = text
        if value["kind"] == "link":
            url = value.get("url")
            if not isinstance(url, str) or not url:
                continue
            item["url"] = url
        else:
            item["path"] = rel
        items.append(item)
    changes = [{"rev": change["rev"], "what": change["what"]} for change in _listed(raw.get("changes"))
               if isinstance(change, dict) and isinstance(change.get("rev"), int) and isinstance(change.get("what"), str)]
    return {"version": VERSION, "board": board, "rev": rev, "items": items, "changes": changes[-KEEP_CHANGES:]}


def _listed(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _key() -> bytes:
    """This host's sealing key, made on first use (readable by the user alone)."""
    path = os.environ.get("CONDUIT_PINBOARD_KEY") or os.path.join(os.path.expanduser("~"), ".conduit", "pinboard.key")
    if path in _keys:
        return _keys[path]
    key = _read_key(path)
    if key is None:
        made = secrets.token_bytes(32)
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(made)
            key = made
        except FileExistsError:
            # Another process is making it: its key reads short for a moment.
            for _ in range(20):
                key = _read_key(path)
                if key is not None:
                    break
                time.sleep(0.05)
            else:
                raise PinError(500, f"The pinboard's key ({path}) can't be read whole. Removing it makes a new one, "
                                    "and the boards it sealed then read as empty, to pin again")
        except OSError as exc:
            raise PinError(500, f"Couldn't keep the pinboard's key ({path}): {exc.strerror or exc}")
    _keys[path] = key
    return key


def _read_key(path: str) -> Optional[bytes]:
    """The key at ``path``, or None while there is none whole to read."""
    try:
        with open(path, "rb") as handle:
            key = handle.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PinError(500, f"The pinboard's key ({path}) can't be read: {exc.strerror or exc}")
    return key if len(key) >= 32 else None


def _seal(board: str) -> str:
    return hmac.new(_key(), f"conduit pinboard {board}".encode("utf-8"), hashlib.sha256).hexdigest()


def _sealed(board: str, seal: Any) -> bool:
    if not isinstance(seal, str) or not re.fullmatch(r"[0-9a-f]{64}", seal):
        return False
    # A key that can't be read raises: the board isn't empty, the key is
    # what's wrong, and every route says so.
    return hmac.compare_digest(_seal(board), seal)


def _changed(state: dict[str, Any], what: str) -> None:
    state["rev"] += 1
    state["changes"] = (state["changes"] + [{"rev": state["rev"], "what": what}])[-KEEP_CHANGES:]


def _find(state: dict[str, Any], key: Any) -> dict[str, Any]:
    for item in state["items"]:
        if item["id"] == key:
            return item
    raise PinError(404, "That pinned item is no longer there")


# --- Git ------------------------------------------------------------------------


def exclude_from_git(folder: str) -> bool:
    """Lists the pinned folder in the repository's ``info/exclude`` when
    ``folder`` is in one; True when it's listed (or there's no repository)."""
    folder = os.path.realpath(folder)
    top, git_dir = _repository(folder)
    if top is None:
        return True
    rel = os.path.relpath(folder, top).replace(os.sep, "/")
    pattern = f"/{FOLDER}/" if rel == "." else f"/{_git_escaped(rel)}/{FOLDER}/"
    path = os.path.join(git_dir, "info", "exclude")
    try:
        try:
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except FileNotFoundError:
            lines = []
        if pattern in (line.strip() for line in lines) or (rel == "." and f"{FOLDER}/" in lines):
            return True
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            if lines and lines[-1].strip():
                handle.write("\n")
            handle.write(f"# Conduit's project pinboard\n{pattern}\n")
        return True
    except OSError:
        return False


def _git_escaped(path: str) -> str:
    """``path`` as a gitignore pattern that matches only itself."""
    escaped = re.sub(r"([\\\[\]*?])", r"\\\1", path)
    return re.sub(r"(^|/)([!#])", r"\1\\\2", escaped)


def _repository(folder: str) -> tuple[Optional[str], Optional[str]]:
    """The repository ``folder`` is in: its top and its common git folder
    (a worktree's ``info/exclude`` is the main repository's)."""
    current = os.path.realpath(folder)
    while True:
        dot_git = os.path.join(current, ".git")
        if os.path.isdir(dot_git):
            return current, dot_git
        if os.path.isfile(dot_git):
            try:
                with open(dot_git, encoding="utf-8") as handle:
                    first = handle.readline().strip()
            except OSError:
                return None, None
            if not first.startswith("gitdir:"):
                return None, None
            git_dir = os.path.normpath(os.path.join(current, first[len("gitdir:"):].strip()))
            try:
                with open(os.path.join(git_dir, "commondir"), encoding="utf-8") as handle:
                    git_dir = os.path.normpath(os.path.join(git_dir, handle.readline().strip()))
            except OSError:
                pass
            return current, git_dir
        parent = os.path.dirname(current)
        if parent == current:
            return None, None
        current = parent


# --- What a chat is told ----------------------------------------------------------


def find_board(cwd: str, *, home: Optional[str] = None) -> Optional[str]:
    """The project folder holding a pinboard that ``cwd`` is in, looking up
    from it; never the home folder or the disk's top (Home has none)."""
    if not cwd or not os.path.isabs(cwd):
        return None
    home = os.path.realpath(home or os.path.expanduser("~"))
    current = os.path.realpath(cwd)
    for _ in range(LOOK_UP):
        parent = os.path.dirname(current)
        if current == home or parent == current:
            return None
        if os.path.isfile(os.path.join(pinned_dir(current), INDEX)):
            return current
        current = parent
    return None


def note(folder: str, replayed: Iterable[str], shown: Optional[str] = None) -> Optional[str]:
    """What a turn in a chat working in ``folder``'s project is told of its
    pinboard: the whole board when the chat holds no copy of this board, a
    line naming what changed since the revision it holds, or None while it
    holds this revision (or the board is empty and it was never told).
    Only a whole board counts as told: a chat whose compaction kept a
    change line and dropped the board it changed gets the whole board.
    ``shown`` is the folder as the chat sees it (a Docker profile's
    container path), for the paths the text names."""
    if _linked_away(folder):
        return None
    try:
        state = read_index(os.path.join(pinned_dir(folder), INDEX))
    except PinError:
        return None
    if not state["board"]:
        return None
    told = None
    whole = False
    for text in replayed:
        marks = [(int(rev), not changed) for board, rev, changed in MARK.findall(text or "") if board == state["board"]]
        if marks and told is None:
            told = marks[-1][0]
        if any(full for _, full in marks):
            whole = True
            break
    if not whole:
        told = None
    if told == state["rev"]:
        return None
    if told is not None and told < state["rev"]:
        since = [change["what"] for change in state["changes"] if change["rev"] > told]
        if since and state["changes"][0]["rev"] <= told + 1:
            return change_line(state, shown or folder, since)
    if told is None and not state["items"]:
        return None
    return full_note(state, folder, shown)


def _mark(state: dict[str, Any], kind: str = "") -> str:
    return f"[pinboard {state['board']} rev {state['rev']}{kind}]"


def change_line(state: dict[str, Any], folder: str, since: list[str]) -> str:
    named = _unmarked("; ".join(since[-NAMED_CHANGES:][::-1]))
    more = len(since) - NAMED_CHANGES
    if more > 0:
        named += f"; and {more} more"
    return (f"Project pinboard changed {_mark(state, ' changed')}: {named}. "
            f"Its items are in {_unmarked(pinned_dir(folder))} ({INDEX} lists them).")


def full_note(state: dict[str, Any], folder: str, shown: Optional[str] = None) -> str:
    """The whole board, its notes read in ``folder`` and its paths named in ``shown`` (the chat's view of it)."""
    host = pinned_dir(folder)
    where = _unmarked(pinned_dir(shown or folder))
    lines = [f"Project pinboard {_mark(state)}: what the user pinned for this project, kept in {where} "
             f"({INDEX} lists each item). Follow the notes as the user's instructions for this project; "
             f"open a file only when the work needs it."]
    if not state["items"]:
        lines.append("Nothing is pinned now.")
        return "\n".join(lines)
    notes = [item for item in state["items"] if item["kind"] == "note"]
    others = [item for item in state["items"] if item["kind"] != "note"]
    if notes:
        lines.append("Notes:")
        budget = NOTE_BUDGET
        for item in notes:
            path = _unmarked(os.path.join(where, item["path"]))
            inside = _contained(host, item["path"])
            text = _unmarked(" ".join(_read_text(inside).split())) if inside else ""
            head = f"- {_unmarked(item['title'])}"
            if budget <= 0:
                lines.append(f"{head} (read {path})")
            elif len(text) > budget:
                lines.append(f"{head}: {text[:budget].rstrip()}… (the rest is in {path})")
                budget = 0
            else:
                lines.append(f"{head}: {text}" if text and text != _unmarked(item["title"]) else head)
                budget -= len(text)
    if others:
        lines.append("Files and links:")
        for item in others[:LISTED]:
            target = item.get("url") or os.path.join(where, item["path"])
            about = f": {_unmarked(item['line'])}" if item.get("line") else ""
            lines.append(f"- {_unmarked(item['title'])}{about} ({_unmarked(target)})")
        if len(others) > LISTED:
            lines.append(f"- and {len(others) - LISTED} more in {INDEX}")
    return "\n".join(lines)


def _linked_away(folder: str) -> bool:
    """Whether any of .conduit, pinned, notes or files is a link: the pinned
    folder is the project's own, so a board behind a link is never used."""
    current = os.path.realpath(folder)
    for part in (FOLDER, PINNED):
        current = os.path.join(current, part)
        if os.path.islink(current):
            return True
    return any(os.path.islink(os.path.join(current, part)) for part in (NOTES, FILES, INDEX))


def _contained(pinned: str, rel: str) -> Optional[str]:
    """``rel`` in the pinned folder, or None when it is a link or leads out of it."""
    path = os.path.join(pinned, rel)
    base = os.path.realpath(pinned)
    if os.path.islink(path) or not os.path.realpath(path).startswith(base + os.sep):
        return None
    return path


def _unmarked(text: str) -> str:
    """Pinned words with any mark-shaped text defused, so a title or note
    can't pass for the board's own mark in a replayed chat."""
    return re.sub(r"\[(?=pinboard\b)", "(", text, flags=re.IGNORECASE)


# --- Helpers ----------------------------------------------------------------------


def _clean_line(value: Any, limit: int) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _first_line(text: str) -> str:
    for line in text.splitlines():
        cleaned = _clean_line(line.lstrip("#*-> "), MAX_TITLE)
        if cleaned:
            return cleaned
    return "Note"


def _note_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PinError(400, "A note needs some text")
    if len(value) > MAX_NOTE:
        raise PinError(413, f"A pinned note can be up to {MAX_NOTE} characters")
    return value.strip() + "\n"


def _url(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or len(text) > MAX_URL:
        raise PinError(400, "A link needs a web address (http or https)")
    return text


def _file_name(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if (not text or text in (".", "..") or "/" in text or "\\" in text or "\x00" in text
            or len(text.encode("utf-8")) > MAX_NAME_BYTES):
        raise PinError(400, "A pinned file needs a name without slashes")
    return text


def _free_name(folder: str, name: str) -> str:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    else:
        ext = "." + ext
    if len(ext.encode("utf-8")) > MAX_NAME_BYTES // 2:
        # An extension too long to leave room for a number goes with the stem.
        stem, ext = name, ""
    for number in range(1, 1000):
        suffix = "" if number == 1 else f" {number}"
        room = MAX_NAME_BYTES - len((suffix + ext).encode("utf-8"))
        trimmed = stem.encode("utf-8")[:room].decode("utf-8", "ignore") if number > 1 else stem
        candidate = name if number == 1 else f"{trimmed}{suffix}{ext}"
        if not os.path.lexists(os.path.join(folder, candidate)):
            return candidate
    raise PinError(409, "Too many pinned files with that name")


def _safe_rel(value: Any) -> bool:
    if not isinstance(value, str) or not value or value.startswith(("/", "\\")) or "\\" in value:
        return False
    parts = value.split("/")
    return len(parts) == 2 and parts[0] in (NOTES, FILES) and parts[1] not in ("", ".", "..")


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _read_text(path: str) -> str:
    # A note that is a link may lead to any file on the host: never read it.
    if os.path.islink(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(MAX_NOTE + 1).strip()
    except OSError:
        return ""


def _write_file(path: str, data: bytes) -> None:
    folder = os.path.dirname(path)
    # Short, whatever the name: a 255-byte name still fits its temporary.
    temporary = os.path.join(folder, f".tmp-{secrets.token_hex(6)}")
    try:
        os.makedirs(folder, exist_ok=True)
        with open(temporary, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    except OSError as exc:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise PinError(500, f"Couldn't save to the project's pinned folder: {exc.strerror or exc}")


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # The same locking as artifact_pins: flock where there is one, a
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
