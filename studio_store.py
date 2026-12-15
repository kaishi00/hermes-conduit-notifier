"""The queue between a bot's ``conduit_studio`` calls and Conduit Studio on
the user's computers (Conduit for desktop).

A production lives on the user's computer: its scenes, renders, Cuts and
shelf. A bot on this host takes part from here: the tool queues each call,
Conduit on the computer asks ``GET /studio/next`` for work, runs it against
the production and answers on ``POST /studio/result``. One queue serves every
profile on the host, so a computer keeps one poll open per Hermes, not one per
bot, and it lives in the root home: ``conduit-studio/`` there.

- ``computers.json``: the computers with Studio on, by id (the name the user
  gave it, its platform, when it last asked for work), and which computer each
  profile last worked with (``members``), so its next call goes there.
- ``requests/<id>.json``: one call, waiting for its computer; ``.claimed``
  once the computer took it.
- ``results/<id>.json``: the computer's answer, read once by the waiting tool.
- ``blobs/<id>.up``: a file the bot publishes, copied here before its call is
  queued, for the computer to download (``GET /studio/blob``).
- ``blobs/<id>.down``: a shelf file the computer uploads for a fetch
  (``POST /studio/blob``), which the tool moves where the bot asked.

Each call's files go when the tool reads the answer, or after ``STALE_S``.

The dashboard loads this file by path (it can't import the plugin), so it
imports nothing of the plugin's.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import tempfile
import time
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

logger = logging.getLogger("hermes.plugins.conduit_push")

DIR = "conduit-studio"
# Studio's engine on this host (dashboard/api/studio_engine.py): one more computer to the queue.
HOST_COMPUTER = "hermes-host"
HOST_NAME = "Hermes host"
# What the engine's supervisor last found, read as gone past this.
ENGINE_STATE_S = 120.0
# A bot's ask for the engine (a film started here) keeps it running this long.
ENGINE_WANT_S = 15 * 60.0
ONLINE_S = 45.0
# A computer that had Studio on in the last 30 days keeps the tool listed:
# Hermes caches a tool's availability per process. The tool says when it's
# offline.
KNOWN_S = 30 * 86400.0
# A computer unseen this long no longer keeps its films: it died or was
# retired without turning Studio off, and another computer may take one
# over or forget its copy. Studio on polls every few seconds while it runs.
GONE_S = 7 * 86400.0
# A call whose computer never answered (a publish or fetch moves a whole
# clip) is dropped after this, its files with it.
STALE_S = 900.0
MAX_NAME_CHARS = 64
MAX_TITLE_CHARS = 120
# The largest file a publish or a fetch moves: a few minutes of 1080p clip.
MAX_BLOB_BYTES = 1024 * 1024 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PLATFORMS = ("windows", "mac", "linux")
BLOB_KINDS = ("up", "down")


class StudioError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def clean_id(value: Any, what: str = "id") -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise StudioError(400, f"{what} must be 8 to 64 letters, digits, - or _")
    return value


def clean_name(value: Any) -> str:
    text = " ".join(str(value or "").split())[:MAX_NAME_CHARS]
    return text or "Computer"


def host_root(home: Path | str) -> Path:
    """The root Hermes home ``home`` belongs to: Hermes' own answer where it
    has one, else ``home`` with ``profiles/<name>`` taken off."""
    home = Path(home)
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root(home=home))
    except Exception:  # noqa: BLE001 — an older Hermes, or one that answers oddly: the plain rule
        pass
    return home.parent.parent if home.parent.name == "profiles" else home


class StudioStore:
    def __init__(self, home: Path | str, clock: Callable[[], float] = time.time) -> None:
        """``home``: any profile's home on this host; the queue is in its root."""
        self.root = host_root(home) / DIR
        self.clock = clock

    # --- computers ------------------------------------------------------------

    def note_computer(self, computer: str, name: Any, platform: Any) -> dict[str, Any]:
        """A computer asked for work: it's online, under the name it gave."""
        computer = clean_id(computer, "computer")
        platform = platform if platform in PLATFORMS else "windows"
        now = self.clock()
        with self._json("computers.json") as state:
            computers = state.setdefault("computers", {})
            entry = computers.get(computer) if isinstance(computers.get(computer), dict) else {}
            # Not every long poll: the online window is far longer than this.
            if entry.get("name") != clean_name(name) or entry.get("platform") != platform \
                    or now - float(entry.get("seen") or 0) > 10.0:
                computers[computer] = {"name": clean_name(name), "platform": platform, "seen": now}
                # computers not seen for KNOWN_S leave the list, which otherwise only grows; a profile that
                # worked with one keeps its name, so the computer back under a new id is still found by it
                members = state.get("members") if isinstance(state.get("members"), dict) else {}
                for key in [key for key, value in computers.items() if key != computer and (
                        not isinstance(value, dict) or now - float(value.get("seen") or 0) > KNOWN_S)]:
                    gone = computers.pop(key)
                    gone_name = gone.get("name") if isinstance(gone, dict) else ""
                    for value in members.values():
                        if isinstance(value, dict) and value.get("computer") == key and gone_name:
                            value["name"] = gone_name
            return dict(computers[computer])

    def computers(self) -> dict[str, dict[str, Any]]:
        state = self._read("computers.json")
        computers = state.get("computers") if isinstance(state.get("computers"), dict) else {}
        return {key: value for key, value in computers.items() if isinstance(value, dict)}

    def online(self) -> dict[str, dict[str, Any]]:
        now = self.clock()
        return {key: value for key, value in self.computers().items()
                if now - float(value.get("seen") or 0) <= ONLINE_S}

    def keeps(self, computer: str) -> bool:
        """Whether ``computer`` still keeps its films: it has Studio on, or
        had it in the last GONE_S (a computer turned off or asleep for a
        while is still their home)."""
        entry = self.computers().get(computer)
        return bool(entry) and self.clock() - float(entry.get("seen") or 0) <= GONE_S

    def known(self) -> bool:
        now = self.clock()
        return any(now - float(value.get("seen") or 0) <= KNOWN_S for value in self.computers().values())

    def forget_computer(self, computer: str) -> None:
        """Studio turned off on that computer: what waits for it is answered off."""
        computer = clean_id(computer, "computer")
        with self._json("computers.json") as state:
            (state.get("computers") or {}).pop(computer, None)
            members = state.get("members") if isinstance(state.get("members"), dict) else {}
            state["members"] = {key: value for key, value in members.items()
                                if not (isinstance(value, dict) and value.get("computer") == computer)}
        with _file_lock(self.root / "requests"):
            for request in self._requests(include_claimed=True):
                result = self._dir("results") / f"{request['id']}.json"
                if request.get("computer") == computer and not result.exists():
                    self._write_file(result, {"ok": False, "code": "off"})

    def member(self, profile: str) -> dict[str, str]:
        """The computer this profile last worked with in Studio and the
        production's name there; empty strings when none."""
        members = self._read("computers.json").get("members")
        entry = members.get(profile) if isinstance(members, dict) else None
        entry = entry if isinstance(entry, dict) else {}
        return {"computer": str(entry.get("computer") or ""), "production": str(entry.get("production") or "")}

    def member_name(self, profile: str) -> str:
        """The name of the computer this profile last worked with: from the
        computers list, or kept on the profile once that computer left it."""
        # one read, so the list and the profile's entry are of the same moment
        state = self._read("computers.json")
        members = state.get("members")
        entry = members.get(profile) if isinstance(members, dict) else None
        entry = entry if isinstance(entry, dict) else {}
        computer = str(entry.get("computer") or "")
        if not computer:
            return ""
        computers = state.get("computers") if isinstance(state.get("computers"), dict) else {}
        known = computers.get(computer)
        if isinstance(known, dict) and known.get("name"):
            return str(known["name"])
        return str(entry.get("name") or "")

    def note_member(self, profile: str, computer: str, production: str = "") -> None:
        if not PROFILE_RE.match(profile or "") or not ID_RE.match(computer or ""):
            return
        with self._json("computers.json") as state:
            members = state.setdefault("members", {})
            current = members.get(profile) if isinstance(members.get(profile), dict) else {}
            if current.get("computer") != computer or current.get("production") != production[:MAX_TITLE_CHARS]:
                members[profile] = {"computer": computer, "production": production[:MAX_TITLE_CHARS],
                                    "at": self.clock()}

    # --- the engine on this host ----------------------------------------------

    def note_engine(self, can: bool, why: str = "") -> None:
        """The supervisor's round: whether the engine can run on this host, and why not."""
        self.root.mkdir(parents=True, exist_ok=True)
        self._write_file(self.root / "engine.json", {"can": bool(can), "why": str(why)[:300], "seen": self.clock()})

    def engine_state(self) -> dict[str, Any]:
        """What the supervisor last found ({can, why}), empty when no supervisor ran lately."""
        state = self._read("engine.json")
        if self.clock() - float(state.get("seen") or 0) > ENGINE_STATE_S:
            return {}
        return {"can": state.get("can") is True, "why": str(state.get("why") or "")}

    def want_engine(self) -> None:
        """A bot asked for the engine: it starts (or keeps running) for ENGINE_WANT_S."""
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / "engine-wanted"
        path.touch()
        os.utime(path, (self.clock(), self.clock()))

    def engine_wanted(self) -> bool:
        try:
            return self.clock() - (self.root / "engine-wanted").stat().st_mtime <= ENGINE_WANT_S
        except OSError:
            return False

    # --- requests -------------------------------------------------------------

    @staticmethod
    def new_id() -> str:
        return secrets.token_urlsafe(12)

    def add_request(self, computer: str, profile: str, bot: str, session: str, chat: str, tool: str,
                    args: dict[str, Any], request_id: str = "", upload: Path | None = None,
                    upload_name: str = "") -> dict[str, Any]:
        """``upload``: a file the computer downloads with the call (a publish),
        copied into the queue first so the bot can go on changing its own.
        ``upload_name``: the name the bot gave it, when ``upload`` is the file a link points to."""
        request_id = clean_id(request_id, "request id") if request_id else self.new_id()
        request: dict[str, Any] = {"id": request_id, "computer": computer, "profile": profile,
                                   "bot": clean_name(bot) if bot else "", "session": session,
                                   "chat": chat[:MAX_TITLE_CHARS], "tool": tool, "args": args, "at": self.clock()}
        if upload is not None:
            name = upload_name or upload.name
            size = upload.stat().st_size
            if size > MAX_BLOB_BYTES:
                raise StudioError(413, f"{name} is larger than {MAX_BLOB_BYTES // (1024 * 1024)} MB")
            target = self.blob_path(request_id, "up")
            try:
                shutil.copyfile(upload, target)
            except BaseException:
                self._unlink(target)
                raise
            request["blob"] = {"name": name[:200], "bytes": size}
        written = False
        try:
            with _file_lock(self.root / "requests"):
                self._write_file(self._dir("requests") / f"{request_id}.json", request)
                written = True
                try:
                    self._requests(include_claimed=False)
                except Exception:  # noqa: BLE001 — housekeeping must never fail or unlink a written request
                    logger.debug("conduit_push: couldn't sweep Studio queue after add", exc_info=True)
        except BaseException:
            if written:
                self.drop(request_id)
            else:
                self._unlink(self.blob_path(request_id, "up"))
            raise
        return request

    def claim(self, computer: str) -> list[dict[str, Any]]:
        """The calls waiting for this computer, oldest first, marked taken so a
        second poll doesn't run them again."""
        computer = clean_id(computer, "computer")
        taken = []
        with _file_lock(self.root / "requests"):
            for request in self._requests(include_claimed=False):
                if request.get("computer") != computer:
                    continue
                if (self._dir("results") / f"{request['id']}.json").exists():
                    continue
                path = self._dir("requests") / f"{request['id']}.json"
                # the whole call (its args can carry a transcript) only for one
                # this computer takes
                request = _load(path)
                if not isinstance(request, dict):
                    continue
                try:
                    os.replace(path, path.with_suffix(".claimed"))
                except OSError:
                    continue  # another poll took it, or the tool gave up on it
                taken.append(request)
        return sorted(taken, key=lambda item: float(item.get("at") or 0))

    def has_waiting(self, computer: str) -> bool:
        """Asked every poll tick of an open ``/studio/next``: a queued call is
        parsed once, not on every tick (``_summary``)."""
        return any(request.get("computer") == computer for request in self._requests(include_claimed=False, sweep=False))

    def claimed(self, request_id: str, computer: str) -> dict[str, Any] | None:
        """A call this computer took and hasn't answered, else None."""
        request_id = clean_id(request_id, "request id")
        data = _load(self._dir("requests") / f"{request_id}.claimed")
        if not isinstance(data, dict) or data.get("computer") != computer:
            return None
        if (self._dir("results") / f"{request_id}.json").exists():
            return None
        return data

    def answer(self, request_id: str, result: dict[str, Any], computer: str) -> bool:
        """The computer's answer to one of its calls. False for a call that
        isn't (or is no longer) waiting for that computer."""
        request_id = clean_id(request_id, "request id")
        folder = self._dir("requests")
        with _file_lock(self.root / "requests"):
            request = None
            for suffix in (".claimed", ".json"):
                data = _load(folder / f"{request_id}{suffix}")
                if isinstance(data, dict):
                    request = data
                    break
            if request is None or request.get("computer") != computer:
                return False
            path = self._dir("results") / f"{request_id}.json"
            self._write_file(path, result)
        # The tool may have given up and dropped the call meanwhile: then
        # nothing would read or sweep this answer.
        if not any((folder / f"{request_id}{suffix}").exists() for suffix in (".claimed", ".json")):
            if not path.exists():
                return True
            self.drop(request_id)
            return False
        return True

    def take_result(self, request_id: str) -> dict[str, Any] | None:
        """The answer, once; the call's files stay until ``drop``, so the tool
        can move a fetched file first."""
        data = _load(self._dir("results") / f"{request_id}.json")
        if data is None:
            return None
        return data if isinstance(data, dict) else {"ok": False, "code": "bad_answer"}

    def drop(self, request_id: str) -> None:
        paths = [self._dir("requests") / f"{request_id}.json", self._dir("requests") / f"{request_id}.claimed",
                 self._dir("results") / f"{request_id}.json"]
        paths += [self.blob_path(request_id, kind) for kind in BLOB_KINDS]
        for path in paths:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.debug("conduit_push: couldn't remove %s", path, exc_info=True)

    def blob_path(self, request_id: str, kind: str) -> Path:
        if kind not in BLOB_KINDS:
            raise StudioError(400, "blob kind is up or down")
        return self._dir("blobs") / f"{clean_id(request_id, 'request id')}.{kind}"

    # --- files ----------------------------------------------------------------

    def _requests(self, include_claimed: bool, *, sweep: bool = True) -> list[dict[str, Any]]:
        """Each live call's id, computer and time (``_request_head``), not the
        whole call: ``claim`` reads that for the calls it takes."""
        folder = self.root / "requests"
        if not folder.is_dir():
            if sweep:
                self._sweep_blobs(set())
            return []
        now = self.clock()
        found = []
        known: set[str] = set()
        for path in folder.iterdir():
            if path.suffix not in (".json", ".claimed"):
                continue
            if not sweep and not include_claimed and path.suffix != ".json":
                continue
            data = _summary(path, _request_head)
            if data is None:
                continue
            if now - float(data.get("at") or 0) > STALE_S:
                if sweep:
                    self.drop(data["id"])
                continue
            known.add(data["id"])
            if path.suffix == ".json" or include_claimed:
                found.append(dict(data))
        if sweep:
            self._sweep_blobs(known)
        return found

    def _sweep_blobs(self, known: set[str]) -> None:
        """A call's file outlives its call only when a copy or an upload was
        cut short; those go after ``STALE_S`` like the calls themselves."""
        folder = self.root / "blobs"
        if not folder.is_dir():
            return
        now = self.clock()
        for path in folder.iterdir():
            if path.name.split(".", 1)[0] in known:
                continue
            try:
                if now - path.stat().st_mtime > STALE_S:
                    path.unlink()
            except OSError:
                pass

    @staticmethod
    def _unlink(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def _dir(self, name: str) -> Path:
        folder = self.root / name
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _read(self, name: str) -> dict[str, Any]:
        data = _load(self.root / name)
        return data if isinstance(data, dict) else {}

    @contextmanager
    def _json(self, name: str) -> Iterator[dict[str, Any]]:
        path = self.root / name
        self.root.mkdir(parents=True, exist_ok=True)
        with _file_lock(path):
            state = self._read(name)
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                self._write_file(path, state)

    def _write_file(self, path: Path, data: Any) -> None:
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".conduit-studio-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                file.write(json.dumps(data, ensure_ascii=False))
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise



# --- films: each film's record, phone previews and inbox -----------------------
#
# A film lives where its footage is made: on the person's computer or on their
# own Hermes host, never on a service outside the person's machines (Eric,
# 2026-12-14). For a film whose home is the computer, the computer keeps a copy
# here so the phone can follow it while the computer is off:
#
# - ``films/<film>/film.json``: the film's record as Studio shows it (``view``,
#   no paths of the computer's), which computer sends it and when.
# - ``films/<film>/previews.json`` and ``previews/``: small copies the phone
#   plays (a cut, a poster per shot, a Shelf video), never the masters.
# - ``films/<film>/inbox.json`` and ``uploads/``: what the person did on the
#   phone (a note, an approval, a file for a needed shot), waiting for the
#   computer, which applies each entry once and says how it went.

FILMS = "films"
MAX_VIEW_BYTES = 4 * 1024 * 1024
MAX_PREVIEW_BYTES = 256 * 1024 * 1024
# Every film's previews on this host together; past it the films updated
# longest ago give theirs up first. Their records and inboxes stay.
MAX_PREVIEWS_BYTES = 4 * 1024 * 1024 * 1024
MAX_REL_CHARS = 512
MAX_WAITING = 500
MAX_ACT_BYTES = 64 * 1024
MAX_WHY_CHARS = 500
SETTLED_KEEP_S = 7 * 86400.0
SETTLED_KEEP = 100
# An upload cut short is removed after this (a 1 GB file on a slow phone
# link can take a while, so far longer than a call's STALE_S).
PART_STALE_S = 86400.0
# What the phone may ask a film's computer to do: what a person does in
# Studio's Watch, Your changes, Shelf, Plan, For you and Room. Rendering,
# agents, music, exports and the folder stay on the computer.
PHONE_OPS = ("change", "change-edit", "change-remove", "submit", "approve-cut", "approve-asset",
             "decline-asset", "answer", "keep-suggestion", "dismiss-suggestion", "page-save", "chat-say")
UPLOAD_OP = "add-own"
ENTRY_STATES = ("waiting", "applied", "refused")
_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")


def _finite_json(value: Any) -> str:
    """``value`` as JSON; NaN and infinities are refused, since a stored one
    would break every later answer that carries it."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except ValueError:
        raise StudioError(400, "Numbers must be finite") from None


def clean_rel(value: Any) -> str:
    """A path inside a film, as Studio's record names its files: relative,
    forward slashes, no ``..``."""
    if not isinstance(value, str) or not value or len(value) > MAX_REL_CHARS:
        raise StudioError(400, f"file must be a path in the film, up to {MAX_REL_CHARS} characters")
    parts = value.split("/")
    if value.startswith("/") or "\\" in value or "\x00" in value or ":" in parts[0] \
            or any(part in ("", ".", "..") for part in parts):
        raise StudioError(400, "file must be a path in the film")
    return value


def _ext(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return ext if _EXT_RE.match(ext) else ""


class FilmStore:
    """Every film's copy on this host, in the root home's ``conduit-studio/films``."""

    def __init__(self, home: Path | str, clock: Callable[[], float] = time.time) -> None:
        self.studio = StudioStore(home, clock)
        self.root = self.studio.root / FILMS
        self.clock = clock

    # --- the record ------------------------------------------------------------

    def put_view(self, film: str, computer: str, title: Any, view: Any) -> dict[str, Any]:
        """The film's record from its computer. Another computer is refused
        while the first still keeps it (StudioStore.keeps): a film has one
        home. One gone for GONE_S lets the film be taken over."""
        film, computer = clean_id(film, "film"), clean_id(computer, "computer")
        if not isinstance(view, dict):
            raise StudioError(400, "view must be an object")
        size = len(_finite_json(view).encode("utf-8"))
        if size > MAX_VIEW_BYTES:
            raise StudioError(413, f"The film's record is larger than {MAX_VIEW_BYTES // (1024 * 1024)} MB")
        with self._film_lock(film):
            folder = self._film_dir(film)
            current = _load(folder / "film.json")
            owner = current.get("computer") if isinstance(current, dict) else None
            if owner and owner != computer and self.studio.keeps(owner):
                raise StudioError(409, "Another computer keeps this film")
            record = {"id": film, "title": " ".join(str(title or "").split())[:MAX_TITLE_CHARS] or "Film",
                      "computer": computer, "updated": self.clock(), "view": view}
            self.studio._write_file(folder / "film.json", record)
        return {"updated": record["updated"]}

    def films(self) -> list[dict[str, Any]]:
        """Every film here, newest first, without its record."""
        if not self.root.is_dir():
            return []
        computers = self.studio.computers()
        online = self.studio.online()
        # files cut short by a restart go after a day, whatever comes next
        for folder in list(self.root.iterdir()):
            if folder.is_dir() and ID_RE.match(folder.name):
                self._sweep_parts(folder / "incoming")
                self._sweep_parts(folder / "uploads")
                self._sweep_recordless(folder)
        self._sweep_gone()
        found = []
        for folder in self.root.iterdir():
            record = self._head(folder) if folder.is_dir() and ID_RE.match(folder.name) else None
            if record is None:
                continue
            computer = record["computer"]
            found.append({"id": folder.name, "title": record["title"], "computer": computer,
                          "computer_name": (computers.get(computer) or {}).get("name") or "",
                          "online": computer in online, "updated": record["updated"],
                          "waiting": _summary(folder / "inbox.json", _waiting_count) or 0})
        return sorted(found, key=lambda item: -float(item["updated"] or 0))

    def film(self, film: str) -> dict[str, Any] | None:
        """The film's record, its previews and its inbox, or None."""
        folder = self.root / clean_id(film, "film")
        record = _load(folder / "film.json")
        if not isinstance(record, dict):
            return None
        computer = str(record.get("computer") or "")
        known = self.studio.computers().get(computer) or {}
        online = self.clock() - float(known.get("seen") or 0) <= ONLINE_S if known else False
        return {**record, "computer_name": known.get("name") or "", "online": online, "previews": self.previews(film),
                "inbox": self._entries(folder)}

    def computer_of(self, film: str) -> str:
        record = self._head(self.root / clean_id(film, "film"))
        return record["computer"] if record else ""

    @staticmethod
    def _head(folder: Path) -> dict[str, Any] | None:
        """The record's title, computer and time, parsed once per write of the
        record (up to ``MAX_VIEW_BYTES``) rather than on every listing, long
        poll and owner check. None with no record."""
        return _summary(folder / "film.json", _film_head)

    def forget(self, film: str, computer: str) -> bool:
        """The film is gone from its computer (or moved home): its copy goes."""
        film, computer = clean_id(film, "film"), clean_id(computer, "computer")
        folder = self.root / film
        if not folder.is_dir():
            return False
        # the owner checked and the folder removed under the film's own lock
        # (beside the folder, not in it), so a computer that took the film
        # over meanwhile keeps it
        with self._film_lock(film):
            if not folder.is_dir():
                return False
            # a folder with no record holds no film anyone can reach, so it
            # goes whoever asks; one with a record only for its own computer
            # a computer gone for GONE_S keeps nothing: another may forget the copy
            owner = self.computer_of(film)
            if owner and self.studio.keeps(owner):
                self._owned(film, computer)
            # moved aside in one step, so the copy is either whole or gone
            # (a file still in use can't leave a folder with no record that
            # a retry could never remove); what's set aside is removed after
            gone = self.root / f".{film}.gone-{secrets.token_hex(4)}"
            with _file_lock(self.root / "previews"):
                try:
                    folder.rename(gone)
                except OSError:
                    raise StudioError(409, "Part of the film's copy is still in use; try again shortly") from None
        self._sweep_gone()
        return True

    def _sweep_recordless(self, folder: Path) -> None:
        """A film's folder left with no record a day on (a write that raced a
        forget, or a film never finished) is set aside like a forgotten one."""
        try:
            if (folder / "film.json").exists() or self.clock() - folder.stat().st_mtime <= PART_STALE_S:
                return
        except OSError:
            return
        # the film's lock, then the previews' (as forget takes them), so a
        # preview making room never loses the folder it picked mid-way
        with self._film_lock(folder.name), _file_lock(self.root / "previews"):
            if (folder / "film.json").exists():
                return
            try:
                folder.rename(self.root / f".{folder.name}.gone-{secrets.token_hex(4)}")
            except OSError:
                pass

    def _sweep_gone(self) -> None:
        """Removes forgotten films' folders set aside by ``forget``."""
        for path in self.root.glob(".*.gone-*"):
            shutil.rmtree(path, ignore_errors=True)

    # --- previews --------------------------------------------------------------

    def preview_part(self, film: str, computer: str, rel: str) -> Path:
        """Where an incoming preview is written before ``commit_preview``."""
        film, rel = clean_id(film, "film"), clean_rel(rel)
        self._here(film)
        # under the film's lock, so a forget can't leave a folder with no record
        with self._film_lock(film):
            self._owned(film, computer)
            # outside previews/, which giving up a film's previews removes whole
            folder = self._film_dir(film) / "incoming"
            folder.mkdir(exist_ok=True)
        self._sweep_parts(folder)
        return folder / f".{secrets.token_hex(8)}.part"

    def commit_preview(self, film: str, computer: str, rel: str, part: Path, mime: str = "") -> dict[str, Any]:
        """The preview of ``rel`` is the file at ``part`` now. Other films'
        previews make room for it, the film updated longest ago first."""
        film, rel = clean_id(film, "film"), clean_rel(rel)
        self._here(film)
        # under the film's lock (then the previews' lock, as forget takes them),
        # so a forget can't move the film aside between the checks and the move
        with self._film_lock(film):
            self._owned(film, computer)
            try:
                size = part.stat().st_size
            except FileNotFoundError:
                raise StudioError(404, "No such upload") from None
            if size > MAX_PREVIEW_BYTES:
                self.studio._unlink(part)
                raise StudioError(413, f"A preview is at most {MAX_PREVIEW_BYTES // (1024 * 1024)} MB")
            folder = self._film_dir(film)
            name = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:20] + _ext(rel)
            with _file_lock(self.root / "previews"):
                with self._film_json(film, "previews.json") as previews:
                    old = previews.get(rel) if isinstance(previews.get(rel), dict) else {}
                    need = size - int(old.get("bytes") or 0)
                    if not self._make_room(need, keep=film):
                        self.studio._unlink(part)
                        raise StudioError(507, "There's no room for more previews on this host")
                    (folder / "previews").mkdir(exist_ok=True)
                    os.replace(part, folder / "previews" / name)
                    entry = {"name": name, "bytes": size, "mime": str(mime or "")[:80], "at": self.clock()}
                    previews[rel] = entry
        return dict(entry)

    def previews(self, film: str) -> dict[str, dict[str, Any]]:
        data = _load(self.root / clean_id(film, "film") / "previews.json")
        return {key: value for key, value in data.items() if isinstance(value, dict)} \
            if isinstance(data, dict) else {}

    def preview_path(self, film: str, rel: str) -> tuple[Path, dict[str, Any]] | None:
        film, rel = clean_id(film, "film"), clean_rel(rel)
        entry = self.previews(film).get(rel)
        if not entry or not isinstance(entry.get("name"), str):
            return None
        path = self.root / film / "previews" / Path(entry["name"]).name
        return (path, entry) if path.is_file() else None

    def drop_preview(self, film: str, computer: str, rel: str) -> bool:
        film, rel = clean_id(film, "film"), clean_rel(rel)
        self._here(film)
        with self._film_lock(film):
            self._owned(film, computer)
            with _file_lock(self.root / "previews"):
                with self._film_json(film, "previews.json") as previews:
                    entry = previews.pop(rel, None)
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    self.studio._unlink(self.root / film / "previews" / Path(entry["name"]).name)
        return entry is not None

    def _make_room(self, need: int, keep: str) -> bool:
        """Called under the previews lock: drops whole films' previews, the
        film updated longest ago first (never ``keep``), until ``need`` more
        bytes fit."""
        if need <= 0:
            return True
        films = []
        total = 0
        for folder in self.root.iterdir():
            # a film set aside by forget is on its way out, not a film here
            if not folder.is_dir() or not ID_RE.match(folder.name):
                continue
            data = _load(folder / "previews.json")
            used = sum(int(value.get("bytes") or 0) for value in data.values() if isinstance(value, dict)) \
                if isinstance(data, dict) else 0
            total += used
            record = self._head(folder)
            updated = float(record["updated"] or 0) if record else 0.0
            if folder.name != keep and used:
                films.append((updated, folder, used))
        for _, folder, used in sorted(films, key=lambda item: item[0]):
            if total + need <= MAX_PREVIEWS_BYTES:
                break
            # files first: a stop between the two over-counts, never under
            shutil.rmtree(folder / "previews", ignore_errors=True)
            with _file_lock(folder / "previews.json"):
                self.studio._write_file(folder / "previews.json", {})
            total -= used
        return total + need <= MAX_PREVIEWS_BYTES

    # --- the inbox -------------------------------------------------------------

    def add_entry(self, film: str, act: Any, by: str = "phone", seen: Any = None) -> dict[str, Any]:
        """Something the person did on the phone, for the film's computer."""
        film = clean_id(film, "film")
        if not isinstance(act, dict) or act.get("op") not in PHONE_OPS:
            raise StudioError(400, "That isn't something the phone can do in Studio")
        if len(_finite_json(act).encode("utf-8")) > MAX_ACT_BYTES:
            raise StudioError(413, "That's too long")
        return self._add(film, act, by, seen)

    def upload_part(self, film: str) -> Path:
        """Where a file from the phone is written before ``add_upload``."""
        film = clean_id(film, "film")
        self._here(film)
        with self._film_lock(film):
            if not self.computer_of(film):
                raise StudioError(404, "No such film")
            folder = self._film_dir(film) / "uploads"
            folder.mkdir(exist_ok=True)
        self._sweep_parts(folder)
        return folder / f".{secrets.token_hex(8)}.part"

    def add_upload(self, film: str, part: Path, name: Any, need: Any = "", by: str = "phone") -> dict[str, Any]:
        """A file from the phone, for the Shelf as the person's own (for a
        needed shot when ``need`` names it)."""
        film = clean_id(film, "film")
        clean = os.path.basename(str(name or "").replace("\\", "/")).strip()[:200]
        if not clean or clean in (".", ".."):
            self.studio._unlink(part)
            raise StudioError(400, "The file needs a name")
        act: dict[str, Any] = {"op": UPLOAD_OP, "name": clean, "bytes": part.stat().st_size}
        if need:
            act["need"] = str(need)[:80]
        try:
            entry = self._add(film, act, by, None, upload=part)
        except BaseException:
            self.studio._unlink(part)
            raise
        return entry

    def entries(self, film: str, computer: str) -> list[dict[str, Any]]:
        """What waits for the film's computer, oldest first."""
        film = clean_id(film, "film")
        self._owned(film, computer)
        return [entry for entry in self._entries(self.root / film) if entry.get("state") == "waiting"]

    def settle(self, film: str, computer: str, entry_id: str, ok: bool, why: Any = "") -> bool:
        """The computer applied (or refused) an entry. Once only: False when
        it isn't waiting any more (applied before, or taken back)."""
        film, entry_id = clean_id(film, "film"), clean_id(entry_id, "entry")
        self._here(film)
        with self._film_lock(film):
            return self._settle_locked(film, computer, entry_id, ok, why)

    def _settle_locked(self, film: str, computer: str, entry_id: str, ok: bool, why: Any) -> bool:
        self._owned(film, computer)
        upload = None
        with self._film_json(film, "inbox.json") as inbox:
            entries = inbox.setdefault("entries", [])
            for entry in entries:
                if isinstance(entry, dict) and entry.get("id") == entry_id:
                    if entry.get("state") != "waiting":
                        return False
                    entry["state"] = "applied" if ok else "refused"
                    entry["done"] = self.clock()
                    if not ok:
                        entry["why"] = " ".join(str(why or "").split())[:MAX_WHY_CHARS]
                    upload = entry.get("upload")
                    self._trim(inbox)
                    break
            else:
                return False
        if upload:
            self.studio._unlink(self.root / film / "uploads" / Path(upload).name)
        return True

    def withdraw(self, film: str, entry_id: str) -> bool:
        """The person took an entry back before the computer applied it."""
        film, entry_id = clean_id(film, "film"), clean_id(entry_id, "entry")
        if not (self.root / film / "film.json").exists():
            return False
        with self._film_lock(film):
            return self._withdraw_locked(film, entry_id)

    def _withdraw_locked(self, film: str, entry_id: str) -> bool:
        if not (self.root / film / "film.json").exists():
            return False
        upload = None
        with self._film_json(film, "inbox.json") as inbox:
            entries = inbox.setdefault("entries", [])
            kept = []
            found = False
            for entry in entries:
                if isinstance(entry, dict) and entry.get("id") == entry_id and entry.get("state") == "waiting":
                    found = True
                    upload = entry.get("upload")
                    continue
                kept.append(entry)
            if not found:
                return False
            inbox["entries"] = kept
        if upload:
            self.studio._unlink(self.root / film / "uploads" / Path(upload).name)
        return True

    def upload_path(self, film: str, computer: str, entry_id: str) -> Path | None:
        film, entry_id = clean_id(film, "film"), clean_id(entry_id, "entry")
        self._owned(film, computer)
        for entry in self._entries(self.root / film):
            if entry.get("id") == entry_id and entry.get("state") == "waiting" and entry.get("upload"):
                path = self.root / film / "uploads" / Path(entry["upload"]).name
                return path if path.is_file() else None
        return None

    def inbox_stamp(self) -> str:
        """Changes whenever an entry is added to any film's inbox (it's the
        newest entry's id), so a long poll looks at the films only then."""
        try:
            return (self.root / "inbox.stamp").read_text(encoding="utf-8")
        except OSError:
            return ""

    def waiting_films(self, computer: str) -> list[str]:
        """This computer's films that have something waiting."""
        if not self.root.is_dir():
            return []
        found = []
        for folder in self.root.iterdir():
            # a forgotten film set aside (``.<film>.gone-*``) offers nothing
            record = self._head(folder) if folder.is_dir() and ID_RE.match(folder.name) else None
            if record and record["computer"] == computer and _summary(folder / "inbox.json", _waiting_count):
                found.append(folder.name)
        return sorted(found)

    def _add(self, film: str, act: dict[str, Any], by: str, seen: Any, upload: Path | None = None) -> dict[str, Any]:
        # a film that isn't here gets no lock file of its own
        if not (self.root / film / "film.json").exists():
            raise StudioError(404, "No such film")
        # under the film's lock, so a forget can't remove the film between the
        # check and the write (the entry would land in a folder nothing reads)
        with self._film_lock(film):
            return self._add_locked(film, act, by, seen, upload)

    def _add_locked(self, film: str, act: dict[str, Any], by: str, seen: Any, upload: Path | None) -> dict[str, Any]:
        if not (self.root / film / "film.json").exists():
            raise StudioError(404, "No such film")
        entry_id = StudioStore.new_id()
        entry: dict[str, Any] = {"id": entry_id, "at": self.clock(), "by": clean_name(by)[:40], "act": act,
                                 "state": "waiting"}
        if isinstance(seen, (int, float)) and not isinstance(seen, bool) and math.isfinite(seen):
            entry["seen"] = float(seen)
        moved: Path | None = None
        try:
            with self._film_json(film, "inbox.json") as inbox:
                entries = inbox.setdefault("entries", [])
                if sum(1 for item in entries if isinstance(item, dict) and item.get("state") == "waiting") >= MAX_WAITING:
                    raise StudioError(429, "Too much is waiting for the computer; try again once it's on")
                if upload is not None:
                    name = f"{entry_id}{_ext(str(act.get('name') or ''))}"
                    moved = self.root / film / "uploads" / name
                    os.replace(upload, moved)
                    entry["upload"] = name
                entries.append(entry)
                self._trim(inbox)
        except BaseException:
            # the inbox wasn't written: the file has no entry to go with
            if moved is not None:
                self.studio._unlink(moved)
            raise
        self._write_stamp(entry_id)
        return entry

    def _write_stamp(self, entry_id: str) -> None:
        """The wake stamp, replaced whole so a poller never reads half of one."""
        handle, temporary = tempfile.mkstemp(dir=self.root, prefix=".inbox-stamp-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                file.write(entry_id)
            os.replace(temporary, self.root / "inbox.stamp")
        except BaseException:
            self.studio._unlink(Path(temporary))
            raise

    def _trim(self, inbox: dict[str, Any]) -> None:
        """Settled entries stay a week, the last ``SETTLED_KEEP`` of them, so
        the phone can say how each went."""
        now = self.clock()
        entries = [entry for entry in inbox.get("entries") or [] if isinstance(entry, dict)]
        settled = [entry for entry in entries if entry.get("state") != "waiting"
                   and now - float(entry.get("done") or entry.get("at") or 0) <= SETTLED_KEEP_S]
        keep = {id(entry) for entry in settled[-SETTLED_KEEP:]}
        inbox["entries"] = [entry for entry in entries if entry.get("state") == "waiting" or id(entry) in keep]

    def _entries(self, folder: Path) -> list[dict[str, Any]]:
        """The inbox, with settled entries past ``SETTLED_KEEP_S`` left out
        even when nothing has written it since."""
        data = _load(folder / "inbox.json")
        entries = data.get("entries") if isinstance(data, dict) else None
        now = self.clock()
        return [entry for entry in entries or [] if isinstance(entry, dict) and entry.get("state") in ENTRY_STATES
                and (entry.get("state") == "waiting"
                     or now - float(entry.get("done") or entry.get("at") or 0) <= SETTLED_KEEP_S)]

    def _owned(self, film: str, computer: str) -> None:
        computer = clean_id(computer, "computer")
        owner = self.computer_of(film)
        if not owner:
            raise StudioError(404, "No such film")
        if owner != computer:
            raise StudioError(409, "Another computer keeps this film")

    def _sweep_parts(self, folder: Path) -> None:
        """A file cut short (the host restarted mid-upload) goes after a day."""
        now = self.clock()
        for path in folder.glob(".*.part"):
            try:
                if now - path.stat().st_mtime > PART_STALE_S:
                    path.unlink()
            except OSError:
                pass

    def _here(self, film: str) -> None:
        """404 before taking the film's lock, so asking about a film that
        isn't here leaves no lock file behind."""
        if not (self.root / film / "film.json").exists():
            raise StudioError(404, "No such film")

    def _film_lock(self, film: str):
        """The film's own lock, beside its folder. Named apart from the store's
        shared locks (``previews``), since a film may be called that too."""
        return _file_lock(self.root / f"{film}.film")

    def _film_dir(self, film: str) -> Path:
        folder = self.root / film
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @contextmanager
    def _film_json(self, film: str, name: str) -> Iterator[dict[str, Any]]:
        path = self._film_dir(film) / name
        with _file_lock(path):
            data = _load(path)
            state = data if isinstance(data, dict) else {}
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                self.studio._write_file(path, state)

# What a hot read takes from a file, kept per file until the file changes. A
# write here always replaces the file whole (``_write_file``), so its inode,
# time or size moves with every write; a file read just as it's replaced is
# kept under the older stat and read again next time.
_SUMMARIES: dict[tuple[str, Any], tuple[tuple[int, int, int], Any]] = {}
MAX_SUMMARIES = 4096


def _summary(path: Path, pick: Callable[[Any], Any]) -> Any:
    """``pick`` of the file's JSON, parsed only when the file changed since
    the last call. None when there's no file."""
    try:
        stat = path.stat()
    except OSError:
        return None
    seen = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    key = (str(path), pick)
    kept = _SUMMARIES.get(key)
    if kept is not None and kept[0] == seen:
        return kept[1]
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        # not kept: a file in use (Windows, mid-replace) or unreadable for a
        # moment keeps its stat when it's readable again
        return pick(None)
    except ValueError:
        text = ""  # not UTF-8: read as no file, as _load does, until it changes
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    value = pick(data)
    if len(_SUMMARIES) >= MAX_SUMMARIES:
        _SUMMARIES.clear()  # queued calls come and go under new names
    _SUMMARIES[key] = (seen, value)
    return value


def _film_head(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    return {"title": record.get("title") or "Film", "computer": str(record.get("computer") or ""),
            "updated": record.get("updated") or 0}


def _request_head(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not ID_RE.match(data["id"]):
        return None
    return {"id": data["id"], "computer": data.get("computer"), "at": data.get("at")}


def _waiting_count(data: Any) -> int:
    entries = data.get("entries") if isinstance(data, dict) else None
    return sum(1 for entry in entries or [] if isinstance(entry, dict) and entry.get("state") == "waiting")


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Serializes the gateways' and the dashboard's writers of one file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(f".{path.name}.lock"), "a+b") as handle:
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
