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

import json
import logging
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
ONLINE_S = 45.0
# A computer that had Studio on in the last 30 days keeps the tool listed:
# Hermes caches a tool's availability per process. The tool says when it's
# offline.
KNOWN_S = 30 * 86400.0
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
            return dict(computers[computer])

    def computers(self) -> dict[str, dict[str, Any]]:
        state = self._read("computers.json")
        computers = state.get("computers") if isinstance(state.get("computers"), dict) else {}
        return {key: value for key, value in computers.items() if isinstance(value, dict)}

    def online(self) -> dict[str, dict[str, Any]]:
        now = self.clock()
        return {key: value for key, value in self.computers().items()
                if now - float(value.get("seen") or 0) <= ONLINE_S}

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

    def note_member(self, profile: str, computer: str, production: str = "") -> None:
        if not PROFILE_RE.match(profile or "") or not ID_RE.match(computer or ""):
            return
        with self._json("computers.json") as state:
            members = state.setdefault("members", {})
            current = members.get(profile) if isinstance(members.get(profile), dict) else {}
            if current.get("computer") != computer or current.get("production") != production[:MAX_TITLE_CHARS]:
                members[profile] = {"computer": computer, "production": production[:MAX_TITLE_CHARS],
                                    "at": self.clock()}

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
                try:
                    os.replace(path, path.with_suffix(".claimed"))
                except OSError:
                    continue  # another poll took it, or the tool gave up on it
                taken.append(request)
        return sorted(taken, key=lambda item: float(item.get("at") or 0))

    def has_waiting(self, computer: str) -> bool:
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
            data = _load(path)
            if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not ID_RE.match(data["id"]):
                continue
            if now - float(data.get("at") or 0) > STALE_S:
                if sweep:
                    self.drop(data["id"])
                continue
            known.add(data["id"])
            if path.suffix == ".json" or include_claimed:
                found.append(data)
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
