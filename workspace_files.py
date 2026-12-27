"""The workspace explorer's file operations (Conduit's Folder tab, #1389).

Conduit browses one root at a time: the open chat's working folder, or a
project folder of the profile. Every operation here takes that root and keeps
to it: a path that resolves outside it (through ``..`` or a symlink) is
refused, and so is any file Hermes' own file routes refuse to show (``.env``,
credential stores). The root itself is the caller's choice: any folder on a
personal install, as Hermes' /api/fs routes allow, and only inside its files
folder (``boundary``) on a hosted or locked one. Reads and previews go through Hermes' own routes
(/api/fs/read-text, read-data-url, download); this adds what those lack:
listings with sizes and dates, search by name and inside files, recent files,
and new folders and files, save with a conflict check, rename and move,
duplicate, delete and upload.

Two backends: this host's files (a Docker profile's container paths
translated to their host mount by the caller's resolver), and an SSH
profile's workspace, through Hermes' own SSH adapter, in plain POSIX shell.
Paths come back the way Hermes' /api/fs/list gives them: host paths for this
host, the SSH machine's paths for SSH.
"""

from __future__ import annotations

import base64
import math
import binascii
import codecs
import errno
import os
import posixpath
import re
import secrets
import shlex
import shutil
import stat as stat_module
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

# Folders a listing and a search pass over, as Hermes' /api/fs/list does.
HIDDEN_DIRS = frozenset({
    ".git", ".hg", ".svn", ".cache", ".next", ".turbo", ".venv", "__pycache__",
    "build", "dist", "node_modules", "target", "venv",
})
# Hermes' read-side denylist, used when its own isn't importable.
_SENSITIVE_FILES = frozenset({
    ".env", ".envrc", "auth.json", "credentials.json", ".netrc", ".pgpass", "id_rsa", "id_ed25519",
    "id_ecdsa", "id_dsa",
    "conduit-push.json", "conduit-local-live.json", "dashboard-forward.key",
    "conduit-health.sqlite3", "conduit-location.sqlite3", "conduit-phone.sqlite3",
    "conduit-inbox.sqlite3",
})
_SENSITIVE_DIRS = frozenset({
    "mcp-tokens", "pairing", ".ssh", ".gnupg",
    "conduit-push-devices", "conduit-rooms", "conduit-studio", "conduit-pc",
})
# Repository internals: on a hosted or locked install, where Git and terminals
# are off, nothing reads or writes them (a hook or a config there runs code).
_VCS_DIRS = frozenset({".git", ".hg", ".svn"})

MAX_NAME_BYTES = 255
MAX_PATH_CHARS = 4096
MAX_ENTRIES = 2000
# Copy names an SSH duplicate tries, ``a copy`` through ``a copy 100``.
DUPLICATE_NAMES_TRIED = 100
# A single SSH step (not a walk) that takes longer is given up on.
SSH_STEP_TIMEOUT_S = 25
# Delete from Host looks and then deletes in one request, whose route gives up
# after 30 s: both steps fit inside that, so each file's answer still arrives.
ARTIFACT_LOOK_TIMEOUT_S = 12
ARTIFACT_DELETE_BUDGET_S = 27
# A folder check for a reply's link: long enough for a slow machine to
# answer, and with room inside the resolve request's own 25 s limit, so one
# that doesn't answer falls back to the name's slash rather than a 504.
SSH_FOLDER_CHECK_TIMEOUT_S = 15
SEARCH_MAX_RESULTS = 200
SEARCH_MAX_MATCHES_PER_FILE = 5
SEARCH_MAX_FILES = 20000
SEARCH_MAX_FILE_BYTES = 2 * 1024 * 1024
SEARCH_TIME_S = 8.0
# On an SSH machine a walk ends itself after this long and sends what it has,
# before Hermes gives up on the step and nothing would arrive. All of a request,
# finding the folder and a search's two walks (names, then contents) included,
# has SSH_SEARCH_TIME_S and the slack: the dashboard answers after 30 s.
SSH_WALK_TIME_S = 13
SSH_SEARCH_TIME_S = 26
SSH_WALK_SLACK_S = 2
# What one name found may take to say what it is, out of the walk's time.
SSH_ROW_TIME_S = 3
SNIPPET_CHARS = 160
SEARCH_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
RECENT_LIMIT = 40
SAVE_MAX_BYTES = 8 * 1024 * 1024
UPLOAD_MAX_BYTES = 25 * 1024 * 1024
# Artifacts' Delete from Host: files one request checks or deletes, and the
# folder Saved keeps its copies in, which only Remove from Saved clears.
ARTIFACT_FILES_MAX = 100
SAVED_COPIES_DIR = "conduit-saved-artifacts"
# A file's version as a check gave it: opaque to Conduit, sent back as is.
_VERSION_RE = re.compile(r"[0-9A-Za-z:._+-]{1,200}")


class WorkspaceError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class _Refused(Exception):
    """Why one artifact's file can't be deleted; ``code`` is a short word."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _editable(raw: Any) -> None:
    """Refuses a save of a name that ends in white space: Conduit shows a file's
    text as Hermes reads it, and Hermes trims the path, so the text came from
    the file of the same name without the space."""
    if _path_text(raw)[-1].isspace():
        raise WorkspaceError(409, "Hermes can't read a file whose name ends in a space, tab or line break, "
                                  "so it can't be edited here")


def _is_saved_copy(path: str) -> bool:
    return SAVED_COPIES_DIR in path.replace("\\", "/").split("/")


def _artifact_ids(ids: Any) -> List[str]:
    if not isinstance(ids, list) or not ids or not all(isinstance(raw, str) and raw for raw in ids):
        raise WorkspaceError(400, "ids must be the artifacts' paths")
    try:
        # Each is answered by name, which text that isn't Unicode can't be.
        "".join(ids).encode("utf-8")
    except UnicodeEncodeError:
        raise WorkspaceError(400, "ids must be the artifacts' paths")
    if len(ids) > ARTIFACT_FILES_MAX:
        raise WorkspaceError(400, f"At most {ARTIFACT_FILES_MAX} files at a time")
    return list(dict.fromkeys(ids))


def _artifact_versions(files: Any) -> Dict[str, str]:
    """The files to delete, each with the version its check gave: without
    one, nothing says which file the user agreed to."""
    if not isinstance(files, list) or not all(isinstance(file, dict) for file in files):
        raise WorkspaceError(400, "files must be the checked files")
    _artifact_ids([file.get("id") for file in files])
    for file in files:
        if not isinstance(file.get("version"), str) or not _VERSION_RE.fullmatch(file["version"]):
            raise WorkspaceError(400, "Each file needs the version its check gave")
    return {file["id"]: file["version"] for file in files}


# The names the denylists above know, as patterns for a shell on another machine.
_SECRET_NAMES = (*sorted(_SENSITIVE_FILES), ".env.*",
                 *(f"{name}{suffix}" for name in sorted(_SENSITIVE_FILES) for suffix in ("-wal", "-shm", "-journal")))


def _any_case(pattern: str) -> str:
    """A shell pattern that matches ``pattern`` in capitals or not."""
    return "".join(f"[{ch.lower()}{ch.upper()}]" if ch.isalpha() else ch for ch in pattern)


def is_sensitive_name(name: str) -> bool:
    lowered = name.lower()
    if lowered == ".env" or lowered.startswith(".env.") or lowered == ".envrc":
        return True
    if lowered in _SENSITIVE_FILES:
        return True
    if lowered.endswith(("-wal", "-shm", "-journal")):
        return lowered.rsplit("-", 1)[0] in _SENSITIVE_FILES
    return False


def default_sensitive(path: str) -> bool:
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if parts and is_sensitive_name(parts[-1]):
        return True
    return any(part.lower() in _SENSITIVE_DIRS for part in parts)


def _trimmed_too(sensitive: Callable[[str], bool]) -> Callable[[str], bool]:
    """``sensitive``, also of each name without the spaces around it: Windows
    opens ``.env`` for ``.env `` too."""
    def check(path: str) -> bool:
        trimmed = "/".join(part.strip() for part in path.replace("\\", "/").split("/"))
        return sensitive(path) or (trimmed != path.replace("\\", "/") and sensitive(trimmed))

    return check


def _with_vcs_dirs(sensitive: Callable[[str], bool]) -> Callable[[str], bool]:
    """``sensitive``, and any path inside a repository's own folder."""
    def check(path: str) -> bool:
        parts = path.replace("\\", "/").split("/")
        return sensitive(path) or any(part.lower() in _VCS_DIRS for part in parts)
    return check


def check_name(name: Any) -> str:
    """A new entry's name: one path component, never a way out of its folder."""
    text = str(name or "").strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text or "\x00" in text:
        raise WorkspaceError(400, "Choose a name without slashes")
    if len(text.encode("utf-8")) > MAX_NAME_BYTES:
        raise WorkspaceError(400, "That name is too long")
    return text


def _moved_name(name: Any, own: str) -> str:
    """The name something called ``own`` moves to. One that keeps its name
    keeps it whole: trimmed, it would land on another file."""
    return own if str(name or "") == own else check_name(name)


def _path_text(raw: Any) -> str:
    """The path as it was sent, to its last character: a name may end in a
    space or a line break, and without it the path names another file."""
    text = str(raw or "").lstrip()
    if not text or "\x00" in text:
        raise WorkspaceError(400, "A path is required")
    if len(text) > MAX_PATH_CHARS:
        raise WorkspaceError(400, "That path is too long")
    return text


def _snippet(line: str, start: int, length: int) -> Dict[str, Any]:
    """The matching line, trimmed around the match, and where the match sits in it."""
    line = line.rstrip("\r\n").replace("\t", " ")
    if len(line) <= SNIPPET_CHARS:
        return {"text": line, "matchStart": start, "matchLength": length}
    lead = max(0, min(start - SNIPPET_CHARS // 3, len(line) - SNIPPET_CHARS))
    text = line[lead:lead + SNIPPET_CHARS]
    prefix = "…" if lead > 0 else ""
    suffix = "…" if lead + SNIPPET_CHARS < len(line) else ""
    return {"text": prefix + text + suffix, "matchStart": start - lead + len(prefix), "matchLength": length}


def copy_name(name: str, taken: Callable[[str], bool], keep_name: bool = False) -> str:
    """``report copy.md``, then ``report copy 2.md``: the first name not taken.
    With ``keep_name`` (a copy into another folder), the name itself first."""
    if keep_name and not taken(name):
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    else:
        ext = "." + ext
    for number in range(1, 1000):
        candidate = f"{stem} copy{ext}" if number == 1 else f"{stem} copy {number}{ext}"
        if not taken(candidate):
            return candidate
    raise WorkspaceError(409, "Too many copies of this file already")


# --- This host ----------------------------------------------------------------


class LocalWorkspace:
    """Files on this host. ``resolve`` turns a path the agent sees into this
    host's path (a Docker profile's container paths to their mount)."""

    def __init__(self, resolve: Callable[[str], str] = lambda raw: raw,
                 sensitive: Callable[[str], bool] = default_sensitive,
                 clock: Callable[[], float] = time.monotonic,
                 boundary: Optional[str] = None) -> None:
        self._resolve = resolve
        self._sensitive = _trimmed_too(_with_vcs_dirs(sensitive) if boundary else sensitive)
        self._clock = clock
        # A hosted or locked install's one folder: no root may leave it.
        self._boundary = os.path.realpath(boundary) if boundary else None

    # Paths

    def _host(self, raw: Any) -> str:
        text = _path_text(raw)
        if text.startswith("~"):
            text = os.path.expanduser(text)
        # Hermes trims a path before it looks, and would answer with the file
        # of the same name without the space: it places the folder instead.
        names: List[str] = []
        while text[-1].isspace():
            text, name = os.path.split(text)
            if not text or not name:
                raise WorkspaceError(400, "Paths must be absolute")
            names.insert(0, name)
        host = str(self._resolve(text))
        if not os.path.isabs(host):
            raise WorkspaceError(400, "Paths must be absolute")
        return os.path.join(os.path.normpath(host), *names)

    def _named(self, raw: Any) -> str:
        """The entry ``raw`` names, a link as the link itself: its folder's
        real path and its own name. Hermes' resolver follows a link to the
        file it leads to, so what removes or moves an entry asks here, never
        ``_host``, or a link's delete would take the file behind it."""
        host = self._host(raw)
        text = os.path.normpath(os.path.expanduser(_path_text(raw)))
        name = os.path.basename(text)
        real = os.path.realpath(host)
        folders = [os.path.dirname(text)] if os.path.isabs(text) else []
        try:
            # A sandbox's path: the folder where the host keeps it.
            folders.append(self._host(os.path.dirname(text)))
        except Exception:  # noqa: BLE001 - a folder Hermes can't place names nothing
            pass
        for folder in folders:
            entry = os.path.join(os.path.realpath(folder), name)
            if os.path.lexists(entry) and os.path.realpath(entry) == real:
                return entry
        entry = os.path.join(os.path.realpath(os.path.dirname(host)), os.path.basename(host))
        if os.path.basename(host) != name and os.path.lexists(entry):
            # Hermes followed something to another file, and the entry it
            # started from can't be told: never act on the other file.
            raise WorkspaceError(409, "Conduit can't tell which file this path names")
        return entry

    def root(self, raw: Any) -> str:
        host = self._host(raw)
        real = os.path.realpath(host)
        if self._boundary is not None and not self._inside(self._boundary, real):
            raise WorkspaceError(403, "That's outside the folder this Hermes keeps files in")
        if self._sensitive(real) or self._sensitive(host):
            raise WorkspaceError(403, "Conduit doesn't open folders that hold keys or passwords")
        if not os.path.isdir(real):
            raise WorkspaceError(404, "This folder is no longer there")
        return real

    def _inside(self, root: str, real: str) -> bool:
        return real == root or real.startswith(root.rstrip(os.sep) + os.sep)

    def _existing(self, root: str, raw: Any) -> str:
        """An existing path under ``root``, its symlinks followed."""
        host = self._host(raw)
        real = os.path.realpath(host)
        if not self._inside(root, real):
            raise WorkspaceError(403, "That's outside this workspace")
        # Refused before it's looked for: a 404 would say a secret file isn't there.
        if self._sensitive(real) or self._sensitive(host):
            raise WorkspaceError(403, "Conduit doesn't open files that hold keys or passwords")
        if not os.path.lexists(real):
            raise WorkspaceError(404, "That file is no longer there")
        return real

    def _entry_itself(self, root: str, raw: Any, real: str) -> str:
        """``real``, or the link ``raw`` names when it names one. A link that
        isn't in ``root`` itself is refused, though it leads inside: what it
        points to was never named."""
        link = self._named(raw)
        if not os.path.islink(link):
            return real
        if not self._inside(root, link):
            raise WorkspaceError(403, "That's outside this workspace")
        return link

    def _new(self, root: str, folder: Any, name: Any, own: str = "") -> str:
        """Where a new entry ``name`` goes in ``folder``, which must exist
        under ``root``. ``own``: the name of what moves there."""
        parent = self._existing(root, folder)
        if not os.path.isdir(parent):
            raise WorkspaceError(400, "That's not a folder")
        target = os.path.join(parent, _moved_name(name, own) if own else check_name(name))
        if self._sensitive(target):
            raise WorkspaceError(403, "Conduit doesn't create files that hold keys or passwords")
        return target

    def _entry(self, path: str, name: Optional[str] = None, root: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """``path``'s row. Under ``root``, a link that leads out of it shows
        as the link itself: nothing about where it leads."""
        try:
            if root is not None and os.path.islink(path) and not self._inside(root, os.path.realpath(path)):
                raise OSError("leads outside")
            st = os.stat(path)
        except OSError:
            try:
                st = os.lstat(path)
            except OSError:
                return None
        is_dir = stat_module.S_ISDIR(st.st_mode)
        return {
            "name": name or os.path.basename(path),
            "path": path,
            "isDirectory": is_dir,
            "size": None if is_dir else st.st_size,
            "mtime": st.st_mtime,
        }

    # Reading

    def list_dir(self, root_raw: Any, path_raw: Any) -> Dict[str, Any]:
        root = self.root(root_raw)
        folder = self._existing(root, path_raw)
        if not os.path.isdir(folder):
            raise WorkspaceError(400, "That's not a folder")
        entries: List[Dict[str, Any]] = []
        truncated = False
        try:
            with os.scandir(folder) as scan:
                for item in scan:
                    if item.name in HIDDEN_DIRS or self._sensitive(item.path):
                        continue
                    # A link under an innocent name to a secret stays out too.
                    if item.is_symlink() and self._sensitive(os.path.realpath(item.path)):
                        continue
                    if len(entries) >= MAX_ENTRIES:
                        truncated = True
                        break
                    entry = self._entry(item.path, item.name, root)
                    if entry is not None:
                        entries.append(entry)
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't read this folder")
        except OSError as exc:
            raise WorkspaceError(500, f"Couldn't read this folder ({exc.strerror or 'error'})")
        entries.sort(key=lambda item: (not item["isDirectory"], item["name"].lower(), item["name"]))
        return {"path": folder, "root": root, "entries": entries, "truncated": truncated}

    def _walk(self, root: str, deadline: float):
        """Every file under ``root`` (hidden folders and sensitive files left
        out), until the file budget or the deadline. Yields (path, name, stat).
        Level by level, so one big folder can't use up either before the files
        near the root are reached."""
        seen = 0
        folders = deque([root])
        while folders:
            folder = folders.popleft()
            try:
                with os.scandir(folder) as scan:
                    items = list(scan)
            except OSError:
                continue
            for item in items:
                if self._clock() > deadline or seen >= SEARCH_MAX_FILES:
                    raise _Budget()
                if item.name in HIDDEN_DIRS or self._sensitive(item.path):
                    continue
                try:
                    if item.is_dir(follow_symlinks=False):
                        folders.append(item.path)
                        yield item.path, item.name, None
                        continue
                    if not item.is_file(follow_symlinks=False):
                        continue
                    st = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                seen += 1
                yield item.path, item.name, st

    def search(self, root_raw: Any, query: Any, contents: bool) -> Dict[str, Any]:
        root = self.root(root_raw)
        needle = str(query or "").strip()
        if not needle:
            return {"root": root, "names": [], "matches": [], "truncated": False}
        if len(needle) > 200:
            raise WorkspaceError(400, "That search is too long")
        lowered = needle.lower()
        deadline = self._clock() + SEARCH_TIME_S
        names: List[Dict[str, Any]] = []
        matches: List[Dict[str, Any]] = []
        truncated = False
        try:
            for path, name, st in self._walk(root, deadline):
                if lowered in name.lower():
                    if len(names) >= SEARCH_MAX_RESULTS:
                        truncated = True
                    else:
                        entry = self._entry(path, name)
                        if entry is not None:
                            names.append(entry)
                if not contents or st is None or st.st_size > SEARCH_MAX_FILE_BYTES:
                    continue
                if len(matches) >= SEARCH_MAX_RESULTS:
                    truncated = True
                    if len(names) >= SEARCH_MAX_RESULTS:
                        break
                    continue
                found = _search_file(path, lowered)
                if found:
                    matches.append({"path": path, "name": name, "mtime": st.st_mtime, "lines": found})
        except _Budget:
            truncated = True
        return {"root": root, "names": names, "matches": matches, "truncated": truncated}

    def recent(self, root_raw: Any, limit: int = RECENT_LIMIT) -> Dict[str, Any]:
        root = self.root(root_raw)
        deadline = self._clock() + SEARCH_TIME_S
        files: List[Dict[str, Any]] = []
        truncated = False
        try:
            for path, name, st in self._walk(root, deadline):
                if st is not None:
                    files.append({"name": name, "path": path, "isDirectory": False,
                                  "size": st.st_size, "mtime": st.st_mtime})
        except _Budget:
            truncated = True
        files.sort(key=lambda item: item["mtime"], reverse=True)
        return {"root": root, "entries": files[:max(1, min(limit, RECENT_LIMIT))], "truncated": truncated}

    # Changing

    def mkdir(self, root_raw: Any, folder: Any, name: Any) -> Dict[str, Any]:
        root = self.root(root_raw)
        target = self._new(root, folder, name)
        try:
            os.mkdir(target)
        except FileExistsError:
            raise WorkspaceError(409, "Something with that name is already there")
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't write in this folder")
        return {"entry": self._entry(target)}

    def new_file(self, root_raw: Any, folder: Any, name: Any, content: str = "") -> Dict[str, Any]:
        root = self.root(root_raw)
        target = self._new(root, folder, name)
        data = (content or "").encode("utf-8")
        if len(data) > SAVE_MAX_BYTES:
            raise WorkspaceError(413, "That's too much text to save")
        try:
            with open(target, "xb") as handle:
                handle.write(data)
        except FileExistsError:
            raise WorkspaceError(409, "Something with that name is already there")
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't write in this folder")
        return {"entry": self._entry(target)}

    def save(self, root_raw: Any, path: Any, content: str, expected_mtime: Optional[float]) -> Dict[str, Any]:
        """Replace a text file, unless it changed since the editor read it."""
        _editable(path)
        root = self.root(root_raw)
        target = self._existing(root, path)
        if not os.path.isfile(target):
            raise WorkspaceError(400, "Only files can be edited")
        data = (content or "").encode("utf-8")
        if len(data) > SAVE_MAX_BYTES:
            raise WorkspaceError(413, "That's too much text to save")
        # Saves of one file through the plugin go one at a time, and the file
        # is looked at again once the new text is written beside it, right
        # before it replaces the file: an edit that landed meanwhile (the
        # agent's, say) is refused rather than lost (notifier issue 834).
        with _file_lock(target):
            before = os.stat(target)
            if expected_mtime is not None and (not math.isfinite(float(expected_mtime))
                                               or abs(before.st_mtime - float(expected_mtime)) > 0.001):
                raise WorkspaceError(409, "This file changed since you opened it")
            temp = None
            try:
                temp = _write_temp(os.path.dirname(target), data)
                shutil.copymode(target, temp)
                if expected_mtime is not None and _changed(before, target):
                    raise WorkspaceError(409, "This file changed since you opened it")
                os.replace(temp, target)
                temp = None
            except FileNotFoundError:
                raise WorkspaceError(409, "This file changed since you opened it")
            except PermissionError:
                raise WorkspaceError(403, "Hermes can't write this file")
            finally:
                if temp is not None and os.path.lexists(temp):
                    os.unlink(temp)
        return {"entry": self._entry(target)}

    def move(self, root_raw: Any, path: Any, folder: Any, name: Any, overwrite: bool = False) -> Dict[str, Any]:
        """Rename (same folder) or move (another folder under the root)."""
        root = self.root(root_raw)
        source = self._existing(root, path)
        if source == root:
            raise WorkspaceError(400, "The workspace folder itself can't be moved")
        # A link (checked above to lead inside) moves as the link, as
        # duplicate and delete treat it, never what it points to.
        source = self._entry_itself(root, path, source)
        target = self._new(root, folder, name, os.path.basename(source))
        if target == source:
            return {"entry": self._entry(target)}
        if os.path.isdir(source) and self._inside(source, os.path.realpath(os.path.dirname(target))):
            raise WorkspaceError(400, "A folder can't go inside itself")
        if os.path.lexists(target):
            if not overwrite:
                raise WorkspaceError(409, "Something with that name is already there")
            if os.path.isdir(target) and not os.path.islink(target):
                raise WorkspaceError(409, "A folder with that name is already there")
        try:
            if overwrite:
                os.replace(source, target)
            else:
                _rename_no_replace(source, target)
        except (FileExistsError, IsADirectoryError, NotADirectoryError):
            # A folder onto a file, or a file onto a folder.
            raise WorkspaceError(409, "Something with that name is already there")
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't move this")
        except OSError as exc:
            if exc.errno == errno.EXDEV:  # another disk under the same root
                self._move_across(source, target, overwrite)
            elif exc.errno == errno.ENOENT:
                raise WorkspaceError(404, "That file or folder isn't there any more")
            else:
                raise WorkspaceError(500, f"Couldn't move this ({exc.strerror or 'error'})")
        return {"entry": self._entry(target)}

    def _move_across(self, source: str, target: str, overwrite: bool) -> None:
        """A move to another disk: copied beside the target into a private
        folder (shutil.move keeps a link a link), then landed there as on one
        disk, so nothing that appeared meanwhile is replaced or moved into.
        When it can't land, it goes back where it was."""
        if not overwrite and os.path.lexists(target):
            raise WorkspaceError(409, "Something with that name is already there")
        try:
            box = tempfile.mkdtemp(prefix=".conduit-", dir=os.path.dirname(target))
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't write in this folder")
        except FileNotFoundError:
            raise WorkspaceError(404, "That folder isn't there any more")
        except OSError as exc:
            raise WorkspaceError(500, f"Couldn't move this ({exc.strerror or exc})")
        temp = os.path.join(box, os.path.basename(target))
        try:
            try:
                shutil.move(source, temp)
            except OSError as exc:
                try:  # nothing copied yet, or a file whose source is still whole
                    if os.path.isdir(temp) and not os.path.islink(temp):
                        if not os.listdir(temp):
                            os.rmdir(temp)
                    elif os.path.lexists(temp) and os.path.lexists(source):
                        os.unlink(temp)
                except OSError:
                    pass
                if os.path.lexists(temp):  # a part copied: kept, as the source may be part gone
                    raise WorkspaceError(500, "Couldn't move all of this: what was copied is in "
                                              + os.path.basename(box) + " beside the target")
                if isinstance(exc, PermissionError):
                    raise WorkspaceError(403, "Hermes can't move this")
                if isinstance(exc, FileNotFoundError):
                    raise WorkspaceError(404, "That file or folder isn't there any more")
                raise WorkspaceError(500, f"Couldn't move this ({exc.strerror or exc})")
            try:
                if overwrite and not (os.path.isdir(temp) and not os.path.islink(temp)):
                    os.replace(temp, target)
                else:
                    _rename_no_replace(temp, target)
                return
            except (FileExistsError, IsADirectoryError, NotADirectoryError):
                failed = WorkspaceError(409, "Something with that name is already there")
            except PermissionError:
                failed = WorkspaceError(403, "Hermes can't move this")
            except OSError as exc:
                failed = WorkspaceError(500, f"Couldn't move this ({exc.strerror or exc})")
            try:
                if os.path.lexists(source):
                    raise FileExistsError(source)
                shutil.move(temp, source)  # back where it was
            except OSError:
                raise WorkspaceError(500, "Couldn't move this, and couldn't put it back: it's in "
                                          + os.path.basename(box) + " beside the target")
            raise failed
        finally:
            if not os.path.lexists(temp):
                shutil.rmtree(box, ignore_errors=True)

    def duplicate(self, root_raw: Any, path: Any, to: Any = None) -> Dict[str, Any]:
        """A copy beside ``path``, or in the folder ``to`` (Copy, then Paste:
        hermes-conduit#1438), keeping its name there when it's free."""
        root = self.root(root_raw)
        source = self._existing(root, path)
        if source == root:
            raise WorkspaceError(400, "The workspace folder itself can't be duplicated")
        # A link (checked above to lead inside) is copied as the link, beside it.
        source = self._entry_itself(root, path, source)
        folder = os.path.dirname(source)
        if to is not None:
            folder = self._existing(root, to)
            if not os.path.isdir(folder):
                raise WorkspaceError(400, "That's not a folder")
            if os.path.isdir(source) and not os.path.islink(source) and self._inside(source, folder):
                raise WorkspaceError(400, "A folder can't be copied into itself")
        keep = folder != os.path.dirname(source)
        name = copy_name(os.path.basename(source), lambda candidate: os.path.lexists(os.path.join(folder, candidate)),
                         keep_name=keep)
        target = os.path.join(folder, name)
        # Never over something that appeared since the name was picked: the
        # copy is made in a private folder beside it and lands only where
        # nothing is, so one that fails partway leaves nothing behind and
        # removes nothing it didn't make (notifier issue 834).
        try:
            box = tempfile.mkdtemp(prefix=".conduit-", dir=folder)
            try:
                copy = os.path.join(box, "c")
                if os.path.isdir(source) and not os.path.islink(source):
                    shutil.copytree(source, copy, symlinks=True,
                                    ignore=lambda folder, names: [n for n in names if self._sensitive(os.path.join(folder, n))])
                else:
                    # A link stays a link, as the SSH copy keeps it.
                    shutil.copy2(source, copy, follow_symlinks=False)
                _rename_no_replace(copy, target)
            finally:
                shutil.rmtree(box, ignore_errors=True)
        except FileExistsError:
            # Taken between choosing the name and copying.
            raise WorkspaceError(409, "Something with that name is already there")
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't write in this folder")
        return {"entry": self._entry(target)}

    def delete(self, root_raw: Any, path: Any) -> Dict[str, Any]:
        root = self.root(root_raw)
        # The link itself, not what it points to: a symlink is removed, never its target.
        target = self._named(path)
        parent = os.path.dirname(target)
        if target == root or os.path.realpath(target) == root:
            raise WorkspaceError(400, "The workspace folder itself can't be deleted")
        if not self._inside(root, parent) or not self._inside(root, target):
            raise WorkspaceError(403, "That's outside this workspace")
        if self._sensitive(target) or self._sensitive(_path_text(path)):
            raise WorkspaceError(403, "Conduit doesn't touch files that hold keys or passwords")
        if not os.path.lexists(target):
            raise WorkspaceError(404, "That file is no longer there")
        try:
            if os.path.isdir(target) and not os.path.islink(target):
                shutil.rmtree(target)
            else:
                os.unlink(target)
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't delete this")
        return {"ok": True, "path": target}

    def upload(self, root_raw: Any, folder: Any, name: Any, data: bytes, overwrite: bool = False) -> Dict[str, Any]:
        root = self.root(root_raw)
        target = self._new(root, folder, name)
        if len(data) > UPLOAD_MAX_BYTES:
            raise WorkspaceError(413, "That file is too large to upload")
        if os.path.isdir(target):
            raise WorkspaceError(409, "A folder with that name is already there")
        if os.path.lexists(target) and not overwrite:
            raise WorkspaceError(409, "Something with that name is already there")
        temp = None
        try:
            temp = _write_temp(os.path.dirname(target), data)
            if overwrite:
                if os.path.lexists(target):
                    shutil.copymode(target, temp)  # as save keeps it
                os.replace(temp, target)
            else:
                _rename_no_replace(temp, target)
            temp = None
        except FileExistsError:
            raise WorkspaceError(409, "Something with that name is already there")
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't write in this folder")
        finally:
            if temp is not None and os.path.lexists(temp):
                os.unlink(temp)
        return {"entry": self._entry(target)}

    # Artifacts: Delete from Host. An artifact is known by its path alone, so
    # there is no root to keep to; a hosted install's folder still holds.

    def _artifact(self, raw: str) -> tuple:
        """An artifact's own entry on this host and its lstat, or _Refused."""
        try:
            target = self._named(raw)
        except WorkspaceError:
            raise _Refused("failed")
        except Exception as exc:  # noqa: BLE001 - Hermes' own refusal of a path it can't place
            raise _Refused("gone" if getattr(exc, "status_code", None) == 404 else "failed")
        if self._boundary is not None and not self._inside(self._boundary, os.path.dirname(target)):
            raise _Refused("outside")
        # Before it's looked for, so the answer never says a secret is there.
        if self._sensitive(target) or self._sensitive(_path_text(raw)):
            raise _Refused("protected")
        if _is_saved_copy(target):
            raise _Refused("saved_copy")
        try:
            info = os.lstat(target)
        except (FileNotFoundError, NotADirectoryError):
            raise _Refused("gone")
        except PermissionError:
            raise _Refused("no_access")
        except (OSError, ValueError):
            raise _Refused("failed")
        if not stat_module.S_ISREG(info.st_mode) and not stat_module.S_ISLNK(info.st_mode):
            raise _Refused("not_file")
        return target, info

    def check_artifacts(self, ids: Any) -> Dict[str, Any]:
        """What Delete from Host would remove, for Conduit to show before it
        asks: each file's real path, size and version, or why it stays."""
        files: List[Dict[str, Any]] = []
        for raw in _artifact_ids(ids):
            try:
                target, info = self._artifact(raw)
            except _Refused as exc:
                files.append({"id": raw, "refused": exc.code})
                continue
            link = stat_module.S_ISLNK(info.st_mode)
            files.append({"id": raw, "path": target, "link": link, "version": _version(info),
                          **({} if link else {"size": info.st_size})})
        return {"files": files}

    def delete_artifacts(self, files: Any) -> Dict[str, Any]:
        """Deletes the files a check named, each only while it is still the
        file that check saw. One that can't go never stops the rest."""
        results = []
        for raw, version in _artifact_versions(files).items():
            try:
                target, _ = self._artifact(raw)
                # With the Folder's saves of it, so neither lands in between.
                with _file_lock(target):
                    _, info = self._artifact(raw)
                    if _version(info) != version:
                        raise _Refused("changed")
                    os.unlink(target)
                status = "deleted"
            except _Refused as exc:
                status = exc.code
            except FileNotFoundError:
                status = "gone"
            except PermissionError:
                status = "no_access"
            except OSError:
                status = "failed"
            results.append({"id": raw, "status": status})
        return {"results": results}


def _version(info: os.stat_result) -> str:
    """Which file this is, as ``_changed`` tells one from another."""
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _write_temp(folder: str, data: bytes) -> str:
    """``data`` in a new file of its own in ``folder``: a random name, created
    exclusively and never through a link, so nothing already there is written."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    for _ in range(8):
        temp = os.path.join(folder, f".conduit-{secrets.token_hex(8)}.tmp")
        try:
            fd = os.open(temp, flags, 0o666)  # the umask applies, as for any new file
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            os.unlink(temp)
            raise
        return temp
    raise WorkspaceError(500, "Couldn't write a temporary file here")


class _Budget(Exception):
    """The walk ran out of its file or time budget."""


_FILE_LOCKS = tuple(threading.Lock() for _ in range(64))


def _file_lock(path: str) -> threading.Lock:
    """The lock this process's writes of ``path`` share."""
    return _FILE_LOCKS[hash(path) % len(_FILE_LOCKS)]


def _changed(before: os.stat_result, path: str) -> bool:
    """Whether ``path`` is no longer the file ``before`` describes."""
    after = os.stat(path)
    # The change time too: an edit of the same length whose writer put the
    # old date back still moves it. (On Windows st_ctime is when the file
    # was made, so there the check is the inode, size and date alone.)
    return ((after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            != (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns))


def _rename_exclusive(source: str, target: str) -> bool:
    """Rename that never replaces: the kernel's own no-replace rename
    (Linux renameat2, macOS renamex_np). False where neither is there."""
    import ctypes
    import ctypes.util
    import sys
    if not sys.platform.startswith("linux") and sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        src, dst = os.fsencode(source), os.fsencode(target)
        if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
        elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            result = libc.renamex_np(src, dst, 0x4)  # RENAME_EXCL
        else:
            return False
    except (OSError, AttributeError):
        return False
    if result == 0:
        return True
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        raise FileExistsError(errno.EEXIST, os.strerror(code), target)
    if code in (errno.ENOSYS, errno.EINVAL, getattr(errno, "ENOTSUP", errno.EINVAL)):
        return False  # a filesystem without it
    raise OSError(code, os.strerror(code), source)


def _rename_no_replace(source: str, target: str) -> None:
    """Rename, failing when ``target`` appears meanwhile (the kernel's
    no-replace rename, else a hard link then an unlink, where the
    filesystem has them)."""
    if _rename_exclusive(source, target):
        return
    if os.path.isdir(source) and not os.path.islink(source):
        if os.path.lexists(target):
            raise FileExistsError(target)
        try:
            os.rename(source, target)
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST):  # a folder that appeared just now
                raise FileExistsError(target) from error
            raise
        return
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        raise
    except (OSError, NotImplementedError):
        if os.path.lexists(target):
            raise FileExistsError(target)
        os.rename(source, target)
        return
    os.unlink(source)


def _search_file(path: str, lowered: str) -> List[Dict[str, Any]]:
    """Lines of a text file holding ``lowered``, case-insensitively."""
    try:
        # Never through a link swapped in since the walk passed it.
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as handle:
            data = handle.read(SEARCH_MAX_FILE_BYTES + 1)
    except OSError:
        return []
    if b"\x00" in data[:4096]:
        return []
    text = data.decode("utf-8", errors="replace")
    if lowered not in text.lower():
        return []
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        at = line.lower().find(lowered)
        if at >= 0:
            found.append({"line": number, **_snippet(line, at, len(lowered))})
            if len(found) >= SEARCH_MAX_MATCHES_PER_FILE:
                break
    return found


# --- An SSH profile's workspace -------------------------------------------------

# Each script prints one record per line: base64 fields split by tabs, so any
# name survives. Sizes and dates come from GNU stat, else BSD stat (macOS).
# With $_in set to within, what asks about a file is stopped at $end too, and
# rec prints nothing then.
_STAT = r'''
look() {  # what $1 is ($2 as rec's), then stat with $3 and $4: one command, so within stops all of it
  if [ "$2" != l ] && [ -d "$1" ]; then printf 'd '; else printf 'f '; fi
  exec stat "$3" "$4" -- "$1"
}
meta() {  # d or f, the date and the size
  _ms=$(${_in-} look "$1" "$2" -c '%Y %s' 2>/dev/null) || _ms=$(${_in-} look "$1" "$2" -f '%m %z' 2>/dev/null) ||
    _ms="${_ms%% *} 0 0"
  printf '%s' "$_ms"
}
rec() {
  # $2 = l: a link shown as itself, not where it leads. $3: where a link
  # leads, sent along so a link to a secret stays out.
  _rt=${3:-}
  set -- "$1" $(meta "$1" "$2")
  if [ -n "${_in-}" ] && [ $(date +%s) -ge $end ]; then return 1; fi  # stopped, or as good as
  if [ -n "$_rt" ]; then
    printf '%s\t%s\t%s\t%s\t%s\n' "$(printf '%s' "$1" | base64 | tr -d '\r\n')" "$2" "$3" "$4" \
      "$(printf '%s' "$_rt" | base64 | tr -d '\r\n')"
  else
    printf '%s\t%s\t%s\t%s\n' "$(printf '%s' "$1" | base64 | tr -d '\r\n')" "$2" "$3" "$4"
  fi
}
'''
# $(...) drops the line breaks that end what it prints, and a folder's name may
# end in one: without it, the folder beside it of the same name would be read
# and changed. So names are cut in the shell itself, and what a command prints
# is kept to its last character by an x after it (${v%?x} drops the x and the
# command's own line break).
_FOLDERS = r'''
up() { case $1 in */*) up=${1%/*};; *) up=.;; esac; [ -n "$up" ] || up=/; }  # the folder $1 is in
at() { [ -d "$1" ] || return 2; cd -P -- "$1" 2>/dev/null && pwd -P && printf x || return 1; }
real() { real=$(${_in-} at "$1") || return; real=${real%?x}; }  # where folder $1 is; 2 when it isn't a folder
said() { printf '__CONDUIT_FS_PATH__:'; printf '%s' "$1" | base64 | tr -d '\r\n'; echo; }
'''
# A walk ends each path with // and a line break: no path from find holds //, so
# a name with a line break in it stays one name. A walk that stopped early says so.
_CUT = "//cut//"
# Runs a command until $end (seconds since 1970) at the latest; past 128, it was
# stopped, by the time or because nobody reads its output any more.
_WITHIN = r'''
within() {
  _left=$((end - $(date +%s))); [ $_left -gt 0 ] || return 143
  "$@" & _p=$!
  # A second at a time, so that nothing is left waiting on that machine for long.
  (while sleep 1 && kill -0 $_p; do _left=$((_left - 1)); [ $_left -gt 0 ] || kill $_p; done) >/dev/null 2>&1 3>&- &
  _w=$!; wait $_p; _r=$?; kill $_w; wait $_w; return $_r
}
'''
_UNBASE64 = "{ base64 -d 2>/dev/null || base64 -D; }"
# The date, size and path of many files at once: a command for each would take
# minutes for thousands of them. GNU's stat keeps what it read back until the
# end unless told not to, and one stopped at a file that hangs would lose it.
_STAT_MANY = r'''
if stdbuf -oL stat -c %Y / >/dev/null 2>&1; then within stdbuf -oL stat -c '%Y %s %n//' -- "$@"
elif stat -c %Y / >/dev/null 2>&1; then within stat -c '%Y %s %n//' -- "$@"
elif stat -f %m / >/dev/null 2>&1; then within stat -f '%m %z %N//' -- "$@"
else for f; do printf '0 0 %s//\n' "$f"; done; fi
'''
# BusyBox's grep can't end a path with a NUL (nor leave binary files out), so
# there each file is asked by itself. Each command is stopped by itself, not by
# find, and one that was ends the rest.
_GREP_MANY = r'''
if echo x | grep -q --null --line-buffered x 2>/dev/null; then
  within grep -IinFH --null --line-buffered -m "$most" -- "$needle" "$@"
else
  for f; do
    within grep -qiF -- "$needle" "$f"
    case $? in 0) ;; 1|2) continue;; *) exit 143;; esac
    [ "$(within head -c 4096 "$f" | tr -dc '\0' | wc -c)" -eq 0 ] || continue
    within grep -inF -m "$most" -- "$needle" "$f" | while IFS= read -r l; do printf '%s\0%s\n' "$f" "$l"; done
    [ $? -le 128 ] || exit 143
  done
  [ $(date +%s) -lt $end ] || exit 143
fi
'''
_ERROR = "__CONDUIT_FS_ERROR__:"
_PATH = "__CONDUIT_FS_PATH__:"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


class SshWorkspace:
    """An SSH profile's workspace, through Hermes' SSH adapter (``fs``): its
    path rules and its connection, with the operations it lacks in shell."""

    def __init__(self, fs: Any, sensitive: Callable[[str], bool] = default_sensitive,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._fs = fs
        self._sensitive = _trimmed_too(sensitive)
        self._clock = clock

    def _norm(self, raw: Any) -> str:
        text = _path_text(raw)
        try:
            # Hermes made the adapter's normalize public (hermes-agent 9d4724c,
            # 2026-11-11); hosts from before it only have _normalize.
            normalize = getattr(self._fs, "normalize", None) or self._fs._normalize
            # It trims a path, and a name's own last space with it, so it's
            # given something inside the path and the path is read off that.
            return posixpath.dirname(normalize(text.rstrip("/") + "/x"))
        except Exception as exc:  # the adapter's own refusal
            raise WorkspaceError(400, str(exc) or "Invalid path")

    def _run(self, script: str, timeout: Optional[int] = None, stdin: Optional[str] = None) -> List[str]:
        # Always bounded: a wedged host never keeps a worker thread.
        result = self._fs._execute(script, stdin_data=stdin, timeout=timeout or SSH_STEP_TIMEOUT_S)
        output = result.get("output", "") or ""
        for line in output.splitlines():
            if line.startswith(_ERROR):
                code = line[len(_ERROR):].strip()
                raise WorkspaceError(*{
                    "ENOENT": (404, "That file is no longer there"),
                    "EEXIST": (409, "Something with that name is already there"),
                    "ENOTDIR": (400, "That's not a folder"),
                    "EISDIR": (400, "Only files can be edited"),
                    "EACCES": (403, "Hermes can't do that here"),
                    "EOUTSIDE": (403, "That's outside this workspace"),
                    "ESTALE": (409, "This file changed since you opened it"),
                    "EINTO": (400, "A folder can't be copied into itself"),
                }.get(code, (500, "The SSH workspace couldn't do that")))
        if result.get("returncode") not in (0, None):
            raise WorkspaceError(502, "The SSH workspace request failed")
        return output.splitlines()

    def _inside(self, root: str, path: str) -> bool:
        return path == root or path.startswith(root.rstrip("/") + "/")

    def _said(self, lines: List[str]) -> str:
        """The path a script gave with ``said``, or "" without one."""
        for line in lines:
            if line.startswith(_PATH):
                try:
                    return base64.b64decode(line[len(_PATH):].strip(), validate=True).decode("utf-8", errors="replace")
                except (ValueError, binascii.Error):
                    break
        return ""

    def root(self, raw: Any) -> str:
        path = self._norm(raw)
        real = self._said(self._run(_FOLDERS + f'p={shlex.quote(path)}\n'
                                    f'[ -d "$p" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
                                    'real "$p" && said "$real"'))
        if not real.startswith("/"):
            raise WorkspaceError(502, "The SSH workspace request failed")
        return posixpath.normpath(real)

    def is_folder(self, raw: Any) -> bool:
        """Whether ``raw`` is a folder on the SSH machine (a reply's link,
        desktop issue 686): one bounded step, no root to check against."""
        path = self._norm(raw)
        lines = self._run(f'[ -d {shlex.quote(path)} ] && echo folder || echo other', timeout=SSH_FOLDER_CHECK_TIMEOUT_S)
        return "folder" in lines

    def _check(self, root: str, raw: Any, resolve: bool = True) -> str:
        path = self._norm(raw)
        if not self._inside(root, path):
            # Its real path may still be inside: a root reached through a link.
            parent = self._real_parent(path)
            path = posixpath.join(parent, posixpath.basename(path))
            if not self._inside(root, path):
                raise WorkspaceError(403, "That's outside this workspace")
        if self._sensitive(path) or (resolve and self._sensitive(self._resolved(root, path))):
            raise WorkspaceError(403, "Conduit doesn't open files that hold keys or passwords")
        return path

    def _resolved(self, root: str, path: str) -> str:
        """Where ``path`` really is: a link's target, or the real folder it
        sits in, so a link under an innocent name to a secret is refused."""
        return self._said(self._run(self._guard(root) + f'p={shlex.quote(path)}; r=\n'
                                    'if [ -L "$p" ] || [ -d "$p" ]; then follows "$p" >/dev/null 2>&1;'
                                    ' else up "$p"; real "$up" && r="${real%/}/${p##*/}"; fi\n'
                                    'said "$r"'))

    def _real_parent(self, path: str) -> str:
        return posixpath.normpath(self._said(self._run(
            _FOLDERS + f'real {shlex.quote(posixpath.dirname(path))} && said "$real" || echo {_ERROR}ENOENT')) or "/")

    def _guard(self, root: str) -> str:
        """Shell that refuses a path ($1) whose real folder leaves the root."""
        return (_FOLDERS + f'root={shlex.quote(root)}\n'
                'inside() { up "$1"; real "$up" || return 1;'
                ' case "$real/" in "$root"/*|"$root/") return 0;; esac; return 1; }\n'
                # Where $1 itself leads: a folder's real path, or a link's
                # target, which must stay inside too.
                'follows() { real "$1"; _fr=$?; if [ $_fr -eq 0 ]; then r=$real; elif [ $_fr -ne 2 ]; then return 1;'
                ' elif [ -L "$1" ]; then r=$(${_in-} realpath -- "$1" 2>/dev/null && printf x)'
                ' || r=$(${_in-} readlink -f -- "$1" 2>/dev/null && printf x) || r=; r=${r%?x};'
                # Neither on an older BSD: follow the chain with plain readlink.
                ' if [ -z "$r" ]; then _fl="$1"; _fn=0;'
                ' while [ -L "$_fl" ] && [ $_fn -lt 32 ]; do _ft=$(${_in-} readlink -- "$_fl" && printf x) || return 1; _ft=${_ft%?x};'
                ' while :; do case $_ft in ?*/) _ft=${_ft%/};; *) break;; esac; done;'
                ' case "$_ft" in /*) _fl="$_ft";; *) up "$_fl"; _fl="${up%/}/$_ft";; esac; _fn=$((_fn+1)); done;'
                ' [ -L "$_fl" ] && return 1;'
                ' up "$_fl"; real "$up" || return 1; r="${real%/}/${_fl##*/}"; fi;'
                ' [ -n "$r" ] || return 1;'
                ' else inside "$1"; return; fi;'
                ' case "$r/" in "$root"/*|"$root/") return 0;; esac; return 1; }\n')

    def _records(self, lines: List[str]) -> List[Dict[str, Any]]:
        entries = []
        for line in lines:
            parts = line.split("\t")
            if len(parts) not in (4, 5):
                continue
            try:
                path = base64.b64decode(parts[0], validate=True).decode("utf-8", errors="replace")
                mtime, size = float(parts[2]), int(parts[3])
                leads = base64.b64decode(parts[4], validate=True).decode("utf-8", errors="replace") \
                    if len(parts) == 5 else None
            except (ValueError, binascii.Error):
                continue
            if leads is not None and self._sensitive(leads):
                continue
            is_dir = parts[1] == "d"
            name = posixpath.basename(path)
            if name in HIDDEN_DIRS or self._sensitive(path):
                continue
            entries.append({"name": name, "path": path, "isDirectory": is_dir,
                            "size": None if is_dir else size, "mtime": mtime})
        return entries

    def sizes(self, paths: List[str]) -> Optional[Dict[str, Optional[int]]]:
        """Each path's size on the SSH machine, None for one that isn't a file
        there, in one bounded step (notifier issue 1372): the paths go base64
        on stdin, one a line, so any name survives. None when the machine
        doesn't answer, so the caller leaves its rows as they were. A path the
        answer leaves out (another account's ~name/..., a name that isn't
        UTF-8) is unknown, not gone."""
        wanted = list(dict.fromkeys(path for path in paths if path))
        if not wanted:
            return {}
        lines_in = []
        for path in wanted:
            # ~user/... is another account's home, which this step doesn't
            # resolve: left unknown, not gone, as is a name that isn't UTF-8.
            if path.startswith("~") and path != "~" and not path.startswith("~/"):
                continue
            try:
                lines_in.append(base64.b64encode(path.encode("utf-8")).decode("ascii") + "\n")
            except UnicodeEncodeError:
                continue
        if not lines_in:
            return {}
        stdin = "".join(lines_in)
        try:
            # The x keeps a name's trailing newlines through $(...); ~ is
            # the SSH machine's home; -L sizes a link's file, as os.stat
            # does on this host.
            lines = self._run('while IFS= read -r l; do [ -n "$l" ] || continue;'
                              ' p=$(printf \'%s\' "$l" | { base64 -d 2>/dev/null || base64 -D; } && printf x) || continue;'
                              ' p=${p%x}; case $p in "~") p=$HOME;; "~/"*) p=$HOME/${p#"~/"};; esac;'
                              ' if [ -f "$p" ]; then s=$(stat -L -c %s -- "$p" 2>/dev/null || stat -L -f %z -- "$p" 2>/dev/null);'
                              ' else s=-; fi; printf \'%s\\t%s\\n\' "$l" "${s:--}"; done',
                              timeout=SSH_FOLDER_CHECK_TIMEOUT_S, stdin=stdin)
        except Exception:  # noqa: BLE001 - no answer: nothing is known, nothing is gone
            return None
        found: Dict[str, Optional[int]] = {}
        for line in lines:
            encoded, _, size = line.partition("\t")
            try:
                path = base64.b64decode(encoded, validate=True).decode("utf-8")
            except (ValueError, binascii.Error):
                continue
            if path in wanted:
                found[path] = int(size) if size.isdigit() else None
        # A path the answer left out (a line lost on the way) stays unknown.
        return found

    def _entry(self, path: str) -> Optional[Dict[str, Any]]:
        lines = self._run(_STAT + f'rec {shlex.quote(path)}')
        found = self._records(lines)
        return found[0] if found else None

    def list_dir(self, root_raw: Any, path_raw: Any) -> Dict[str, Any]:
        root = self.root(root_raw)
        folder = self._check(root, path_raw)
        lines = self._run(_STAT + self._guard(root) + f'p={shlex.quote(folder)}\n'
                          f'[ -e "$p" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
                          f'[ -d "$p" ] || {{ echo {_ERROR}ENOTDIR; exit 1; }}\n'
                          f'follows "$p" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                          # One past the cap, so the answer can say it was cut.
                          f'n=0; for c in "$p"/* "$p"/.[!.]* "$p"/..?*; do [ -e "$c" ] || [ -L "$c" ] || continue;'
                          f' n=$((n+1)); [ $n -gt {MAX_ENTRIES + 1} ] && break;'
                          ' if [ ! -L "$c" ]; then rec "$c"; elif follows "$c"; then rec "$c" "" "$r"; else rec "$c" l; fi; done')
        entries = self._records(lines)
        truncated = len(entries) > MAX_ENTRIES or len(lines) > MAX_ENTRIES
        entries = entries[:MAX_ENTRIES]
        entries.sort(key=lambda item: (not item["isDirectory"], item["name"].lower(), item["name"]))
        return {"path": folder, "root": root, "entries": entries, "truncated": truncated}

    def _walk(self, root: str, tests: str, action: str, each: bool = False,
              rounds: Sequence[str] = ("",)) -> str:
        """Shell that gives what passes find's ``tests`` under ``root`` to
        ``action`` (as ``$@``; one at a time with ``each``), whose output is the
        script's, until ``$end``. Hidden folders are left out, and what holds
        keys or passwords, by the names known here: the rest of those is for
        the caller to drop. It walks once for each of ``rounds``, a test of its
        own, in the time it has.

        Level by level, as ``LocalWorkspace._walk`` does, so what a cap or the
        time leaves out is what lies deepest. A round reads each folder once. The
        level's folders wait in a variable, NUL after each, as base64: a shell
        can't keep a NUL, and any other byte can be part of a name."""
        skip = " -o ".join([*(f"-name {shlex.quote(name)}" for name in sorted(HIDDEN_DIRS)),
                            *(f"-iname {shlex.quote(name)}" for name in sorted(_SENSITIVE_DIRS))])
        tests += "".join(f" ! -iname {shlex.quote(name)}" for name in _SECRET_NAMES)
        ends = "\\;" if each else "+"
        # Nobody reading any more ends find too, not only this action.
        act = _WITHIN + "( " + action.strip() + '\n) >&3\n[ $? -le 128 ] || kill "$PPID"\n'
        script = "{\n"
        for test in rounds:
            look = (_WITHIN + f'within find "$@" -mindepth 1 -maxdepth 1 -type d \\( {skip} \\) -prune -o'
                    f" \\( ! -type d -o -print0 \\) {tests} {test} -exec sh -c {shlex.quote(act)} sh {{}} {ends}\n"
                    # 255 ends xargs, whatever else it still had to start.
                    f"[ $? -le 128 ] || {{ printf '\\n%s\\n' {_CUT} >&3; exit 255; }}\n")
            script += (f"level=$(printf '%s\\0' {shlex.quote(root)} | base64 | tr -d '\\r\\n')\n"
                       'while [ -n "$level" ]; do\n'
                       f"level=$(printf '%s' \"$level\" | {_UNBASE64}"
                       f" | xargs -0 sh -c {shlex.quote(look)} sh | base64 | tr -d '\\r\\n')\n"
                       "done\n")
        return script + "} 3>&1 >/dev/null 2>&1"

    def _timed(self, script: str, started: float, walks: int = 1) -> Optional[List[str]]:
        """What ``script`` prints, with ``$end`` set to when its walk stops: its
        share, with ``walks`` still to come, itself included, of what is left of
        a request that began at ``started``. None when that is nothing."""
        used = self._clock() - started
        seconds = int(min(SSH_WALK_TIME_S, (SSH_SEARCH_TIME_S - used) / walks))
        if seconds < 1:
            return None
        # In a subshell: what it exports stays out of Hermes' own session.
        return self._run(f"( end=$(($(date +%s) + {seconds})); export end\n{script}\n)",
                         timeout=int(SSH_SEARCH_TIME_S + SSH_WALK_SLACK_S - used))

    def _raw(self, script: str, started: float) -> Optional[bytes]:
        """What ``script`` prints, whole: a shell can't carry every byte, so it
        comes base64. Timed as ``_timed``."""
        lines = self._timed(f"{script} | base64 | tr -d '\\r\\n'; echo", started)
        if lines is None:
            return None
        try:
            return base64.b64decode("".join(lines).strip(), validate=True)
        except (ValueError, binascii.Error):
            raise WorkspaceError(502, "The SSH workspace request failed")

    def search(self, root_raw: Any, query: Any, contents: bool) -> Dict[str, Any]:
        started = self._clock()
        root = self.root(root_raw)
        needle = str(query or "").strip()
        if not needle or self._sensitive(root):  # a folder that holds keys isn't read
            return {"root": root, "names": [], "matches": [], "truncated": False}
        if len(needle) > 200:
            raise WorkspaceError(400, "That search is too long")
        # find's -iname treats *, ? and [ as patterns: escape them.
        pattern = "*" + "".join("\\" + ch if ch in "*?[]\\" else ch for ch in needle) + "*"
        walk = self._walk(root, f"-iname {shlex.quote(pattern)}", "printf '%s//\\n' \"$1\"", each=True)
        # In a case, * goes past a /: a file's name is held against the last part alone.
        secret_files = "|".join(map(_any_case, _SECRET_NAMES))
        in_secret_dirs = "|".join(f"*/{_any_case(name)}/*" for name in sorted(_SENSITIVE_DIRS))
        name_lines = self._timed(
            _STAT + _WITHIN + self._guard(root) + f"( {walk} ) | {{ n=0; f=; _in=within; all=$end; while IFS= read -r l; do f=$f$l;"
            " case $f in *//) f=${f%//};; *) f=\"$f\n\"; continue;; esac;"
            f" case $f in *//cut) echo {_CUT}; break;; esac;"
            # A name whose file doesn't answer is left out, not the ones after it.
            f" now=$(date +%s); [ $now -lt $all ] || {{ echo {_CUT}; break; }};"
            f" end=$((now + {SSH_ROW_TIME_S})); [ $end -lt $all ] || end=$all;"
            # A link goes with where it leads, so one to a secret stays out.
            ' k=; r=; if [ -L "$f" ]; then'
            f' if follows "$f"; then case $r/ in {in_secret_dirs}) f=; continue;; esac;'
            f' case ${{r##*/}} in {secret_files}) f=; continue;; esac; else k=l; r=; fi; fi;'
            # More than are listed: some can lead to a secret only Hermes knows,
            # and those are dropped below, before the others are counted.
            f" n=$((n+1)); [ $n -le {2 * SEARCH_MAX_RESULTS} ] || {{ echo {_CUT}; break; }};"
            f' rec "$f" "$k" "$r" || echo {_CUT}; f=; done; }}',
            started, walks=2 if contents else 1)
        names = self._records(name_lines or [])
        truncated = name_lines is None or _CUT in name_lines or len(names) > SEARCH_MAX_RESULTS
        names = names[:SEARCH_MAX_RESULTS]
        matches: List[Dict[str, Any]] = []
        if contents:
            walk = self._walk(root, "-type f", f"needle={shlex.quote(needle)} most={SEARCH_MAX_MATCHES_PER_FILE}\n" + _GREP_MANY,
                              # Larger files (in blocks of 512) last: one huge log
                              # would use up the time before the files beside it.
                              rounds=(f"-size -{SEARCH_MAX_FILE_BYTES // 512 + 1}", f"-size +{SEARCH_MAX_FILE_BYTES // 512}"))
            raw = self._raw(f"{walk} | head -c {SEARCH_MAX_OUTPUT_BYTES + 1}", started)
            truncated = truncated or raw is None or len(raw) > SEARCH_MAX_OUTPUT_BYTES
            by_path: Dict[str, Dict[str, Any]] = {}
            lowered = needle.lower()
            begun = ""
            # Without the byte past the limit, which only says that there was
            # more, and without a character that the limit cut in two.
            text_read = codecs.getincrementaldecoder("utf-8")("replace").decode(
                (raw or b"")[:SEARCH_MAX_OUTPUT_BYTES], final=len(raw or b"") <= SEARCH_MAX_OUTPUT_BYTES)
            for line in text_read.split("\n"):
                if line == _CUT:
                    truncated = True
                    break
                path, sep, rest = line.partition("\x00")
                if not sep:  # a path with a line break in it goes on in the next line
                    begun += line + "\n"
                    continue
                path, begun = begun + path, ""
                number_text, colon, text = rest.partition(":")
                if not colon or not number_text.isdigit():
                    continue
                number = int(number_text)
                if self._sensitive(path):
                    continue
                at = text.lower().find(lowered)
                if at < 0:
                    continue
                item = by_path.get(path)
                if item is None:
                    if len(by_path) >= SEARCH_MAX_RESULTS:
                        truncated = True
                        break
                    item = {"path": path, "name": posixpath.basename(path), "mtime": None, "lines": []}
                    by_path[path] = item
                    matches.append(item)
                item["lines"].append({"line": number, **_snippet(text, at, len(needle))})
        return {"root": root, "names": names, "matches": matches, "truncated": truncated}

    def recent(self, root_raw: Any, limit: int = RECENT_LIMIT) -> Dict[str, Any]:
        started = self._clock()
        root = self.root(root_raw)
        if self._sensitive(root):
            return {"root": root, "entries": [], "truncated": False}
        # One file past the cap, so the answer can say it was cut. Files are
        # counted, not lines: a name can hold a line break.
        raw = self._raw(f"{self._walk(root, '-type f', _STAT_MANY)}"
                        f" | LC_ALL=C awk '{{ print }} /\\/\\/$/ && ++n > {SEARCH_MAX_FILES} {{ exit }}'", started)
        # A walk that was stopped can end inside a line: only what // ends is a
        # file, and what follows the last one isn't.
        listed, cut, _ = (raw or b"").partition(f"\n{_CUT}\n".encode())
        records = listed.split(b"//\n")[:-1]
        files: List[Dict[str, Any]] = []
        for record in records[:SEARCH_MAX_FILES]:
            found = re.fullmatch(rb"(-?\d+) (\d+) (/.*)", record, re.DOTALL)
            if found is None:
                continue
            path = found[3].decode("utf-8", errors="replace")
            name = posixpath.basename(path)
            if name not in HIDDEN_DIRS and not self._sensitive(path):
                files.append({"name": name, "path": path, "isDirectory": False,
                              "size": int(found[2]), "mtime": float(found[1])})
        files.sort(key=lambda item: item["mtime"], reverse=True)
        return {"root": root, "entries": files[:max(1, min(limit, RECENT_LIMIT))],
                "truncated": raw is None or bool(cut) or len(records) > SEARCH_MAX_FILES}

    def _target(self, root: str, folder: Any, name: Any, own: str = "") -> str:
        parent = self._check(root, folder)
        target = posixpath.join(parent, _moved_name(name, own) if own else check_name(name))
        if self._sensitive(target):
            raise WorkspaceError(403, "Conduit doesn't create files that hold keys or passwords")
        return target

    def mkdir(self, root_raw: Any, folder: Any, name: Any) -> Dict[str, Any]:
        root = self.root(root_raw)
        target = self._target(root, folder, name)
        self._run(self._guard(root) + f't={shlex.quote(target)}\n'
                  f'up "$t"; [ -d "$up" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
                  f'inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                  f'[ -e "$t" ] || [ -L "$t" ] && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
                  f'mkdir -- "$t" || {{ echo {_ERROR}EACCES; exit 1; }}')
        return {"entry": self._entry(target)}

    def new_file(self, root_raw: Any, folder: Any, name: Any, content: str = "") -> Dict[str, Any]:
        root = self.root(root_raw)
        target = self._target(root, folder, name)
        data = (content or "").encode("utf-8")
        if len(data) > SAVE_MAX_BYTES:
            raise WorkspaceError(413, "That's too much text to save")
        self._write(root, target, data, create=True)
        return {"entry": self._entry(target)}

    def _write(self, root: str, target: str, data: bytes, create: bool, expected_mtime: Optional[float] = None,
               overwrite: bool = True, existing: bool = False) -> None:
        """Write ``data`` (sent base64 on stdin) beside ``target``, then move it
        into place. ``existing``: a save, of a file that must be there and lead
        nowhere outside the root."""
        check = f'[ -e "$t" ] || [ -L "$t" ] && {{ echo {_ERROR}EEXIST; exit 1; }}\n' if create or not overwrite else ""
        if existing:
            check += (f'[ -e "$t" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
                      f'follows "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                      # Through a link to its file, as this host's save writes: the link stays.
                      'if [ -L "$t" ]; then t="$r"; fi\n')
        stale = again = ""
        if expected_mtime is not None:
            # The date is whole seconds: the file as it is now (its inode,
            # size and date to the nanosecond, GNU's stat or BSD's) is what
            # the look right before landing compares.
            stale = (_STAT + f'set -- $(meta "$t" l); shift; [ "$1" = "{int(expected_mtime)}" ] || '
                     f'{{ echo {_ERROR}ESTALE; exit 1; }}\n'
                     'snap() { stat -c \'%i %s %y %z\' -- "$1" 2>/dev/null || stat -f \'%i %z %Fm %Fc\' -- "$1" 2>/dev/null'
                     ' || ls -lin -- "$1"; }\n'
                     'was=$(snap "$t")\n')
            again = f'[ "$(snap "$t")" = "$was" ] || {{ rm -f "$tmp"; echo {_ERROR}ESTALE; exit 1; }}\n'

        self._run(self._guard(root) + f't={shlex.quote(target)}\n'
                  f'up "$t"; [ -d "$up" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
                  f'inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                  f'[ -d "$t" ] && {{ echo {_ERROR}{"EISDIR" if existing else "EEXIST"}; exit 1; }}\n' + check + stale +
                  # A fresh name of mktemp's own: nothing already there is written through.
                  f'up "$t"; tmp=$(mktemp "$up/.conduit-XXXXXXXX") || {{ echo {_ERROR}EACCES; exit 1; }}\n'
                  # -D on an older macOS, which has no -d.
                  f'{{ base64 -d 2>/dev/null || base64 -D; }} > "$tmp" || {{ rm -f "$tmp"; echo {_ERROR}EACCES; exit 1; }}\n'
                  # mktemp's file is private: give it the file's own mode, or a new file's.
                  'm=$(stat -c %a -- "$t" 2>/dev/null || stat -f %Lp -- "$t" 2>/dev/null)\n'
                  'chmod "${m:-$(printf %o $((0666 & ~0$(umask))))}" "$tmp" 2>/dev/null\n' +
                  # Looked at again once the text is written, right before it
                  # lands: an edit made meanwhile is refused, not lost.
                  again +
                  (f'mv -f -- "$tmp" "$t" || {{ rm -f "$tmp"; echo {_ERROR}EACCES; exit 1; }}' if overwrite and not create else
                   # Never replaces what appeared since the check: mv -n leaves
                   # the temp file behind instead.
                   f'mv -n -- "$tmp" "$t" 2>/dev/null; [ -e "$tmp" ] && {{ rm -f "$tmp";'
                   f' if [ -e "$t" ] || [ -L "$t" ]; then echo {_ERROR}EEXIST; else echo {_ERROR}EACCES; fi; exit 1; }}; exit 0'),
                  stdin=base64.b64encode(data).decode("ascii") + "\n")

    def save(self, root_raw: Any, path: Any, content: str, expected_mtime: Optional[float]) -> Dict[str, Any]:
        _editable(path)
        root = self.root(root_raw)
        target = self._check(root, path)
        data = (content or "").encode("utf-8")
        if len(data) > SAVE_MAX_BYTES:
            raise WorkspaceError(413, "That's too much text to save")
        self._write(root, target, data, create=False, expected_mtime=expected_mtime, existing=True)
        return {"entry": self._entry(target)}

    def move(self, root_raw: Any, path: Any, folder: Any, name: Any, overwrite: bool = False) -> Dict[str, Any]:
        root = self.root(root_raw)
        source = self._check(root, path)
        if source == root:
            raise WorkspaceError(400, "The workspace folder itself can't be moved")
        target = self._target(root, folder, name, posixpath.basename(source))
        if target == source:
            return {"entry": self._entry(target)}
        if self._inside(source, posixpath.dirname(target)):
            raise WorkspaceError(400, "A folder can't go inside itself")
        exists = "" if overwrite else f'[ -e "$t" ] || [ -L "$t" ] && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
        self._run(self._guard(root) + f's={shlex.quote(source)}; t={shlex.quote(target)}\n'
                  f'inside "$s" && inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                  f'[ -e "$s" ] || [ -L "$s" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
                  # A link that leads out isn't moved, as on this host.
                  f'[ -L "$s" ] && ! follows "$s" && {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                  f'[ -d "$t" ] && [ ! -L "$t" ] && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
                  # A folder never replaces a file either.
                  f'[ -d "$s" ] && [ ! -L "$s" ] && {{ [ -e "$t" ] || [ -L "$t" ]; }} && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
                  + exists +
                  f'mv {"-f" if overwrite else "-n"} -- "$s" "$t" || {{ echo {_ERROR}EACCES; exit 1; }}\n'
                  f'[ -e "$s" ] || [ -L "$s" ] && {{ echo {_ERROR}EEXIST; exit 1; }}; exit 0')
        return {"entry": self._entry(target)}

    def duplicate(self, root_raw: Any, path: Any, to: Any = None) -> Dict[str, Any]:
        root = self.root(root_raw)
        source = self._check(root, path)
        if source == root:
            raise WorkspaceError(400, "The workspace folder itself can't be duplicated")
        folder = posixpath.dirname(source)
        if to is not None:
            # The script's resolved check (EINTO) decides a folder into
            # itself, so a link inside the source to elsewhere still works.
            folder = self._check(root, to)
        keep = folder != posixpath.dirname(source)
        # The first free copy name, picked on the host itself (whatever the
        # folder's size) right before the copy.
        candidates: List[str] = []

        def offered(candidate: str) -> bool:
            candidates.append(candidate)
            return len(candidates) < DUPLICATE_NAMES_TRIED

        copy_name(posixpath.basename(source), offered, keep_name=keep)
        quoted = " ".join(shlex.quote(candidate) for candidate in candidates)
        # The copy keeps links as links and leaves out what holds keys or
        # passwords, as this host's duplicate does.
        sidecars = [f"{name}{suffix}" for name in sorted(_SENSITIVE_FILES)
                    for suffix in ("-wal", "-shm", "-journal")]
        secrets_in_copy = " -o ".join(
            [f"-iname {shlex.quote(name)}" for name in sorted(_SENSITIVE_FILES | _SENSITIVE_DIRS) + sidecars]
            + ["-iname '.env.*'"])
        lines = self._run(self._guard(root) + f's={shlex.quote(source)}; f={shlex.quote(folder)}; t=\n'
                  f'follows "$s" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                  f'[ -d "$f" ] || {{ if [ -e "$f" ]; then echo {_ERROR}ENOTDIR; else echo {_ERROR}ENOENT; fi; exit 1; }}\n'
                  # Through links too: a folder never into itself or a folder in it.
                  'if [ -d "$s" ] && [ ! -L "$s" ]; then real "$s"; rs=$real; real "$f"; rf=$real;'
                  f' case "$rf/" in "$rs"/*) echo {_ERROR}EINTO; exit 1;; esac; fi\n'
                  f'for n in {quoted}; do [ -e "$f/$n" ] || [ -L "$f/$n" ] || {{ t="$f/$n"; break; }}; done\n'
                  f'[ -n "$t" ] || {{ echo {_ERROR}EEXIST; exit 1; }}\n'
                  f'inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                  'printf \'%s\' "$t" | base64 | tr -d \'\\r\\n\'; echo\n'
                  # Made in a private folder beside it, where a copy that
                  # fails partway, or can't lose its secrets, goes, and landed
                  # with mv -n: never over something that appeared since the
                  # name was picked, and nothing the copy didn't make is
                  # removed (notifier issue 834).
                  f'd=$(mktemp -d "$f/.conduit-XXXXXXXX") || {{ echo {_ERROR}EACCES; exit 1; }}\n'
                  'if [ -d "$s" ] && [ ! -L "$s" ]; then\n'
                  f'  mkdir -- "$d/c" && cp -R -P -p -- "$s"/. "$d/c"/ || {{ rm -rf -- "$d"; echo {_ERROR}EACCES; exit 1; }}\n'
                  f'  find "$d/c" -mindepth 1 \\( {secrets_in_copy} \\) -prune -exec rm -rf -- {{}} +\n'
                  f'  [ -z "$(find "$d/c" -mindepth 1 \\( {secrets_in_copy} \\) -print 2>/dev/null | head -n 1)" ] ||'
                  f' {{ rm -rf -- "$d"; echo {_ERROR}EACCES; exit 1; }}\n'
                  'else\n'
                  f'  cp -P -p -- "$s" "$d/c" || {{ rm -rf -- "$d"; echo {_ERROR}EACCES; exit 1; }}\n'
                  'fi\n'
                  # mv -n into a folder that appeared would move the copy
                  # inside it: a name taken by then is refused first.
                  f'if [ -e "$t" ] || [ -L "$t" ]; then rm -rf -- "$d"; echo {_ERROR}EEXIST; exit 1; fi\n'
                  'i=$(ls -di -- "$d/c" | awk \'NR==1{print $1}\')\n'
                  'mv -n -- "$d/c" "$t" 2>/dev/null\n'
                  f'if [ -e "$d/c" ] || [ -L "$d/c" ]; then rm -rf -- "$d"; echo {_ERROR}EEXIST; exit 1; fi\n'
                  # (The first line only: ls prints the name too, and a
                  # name may hold a line break.)
                  # A folder that appeared between that look and the move
                  # took the copy in as its "c": what's under the name isn't
                  # the copy, so the copy comes back out and goes.
                  'if [ "$(ls -di -- "$t" 2>/dev/null | awk \'NR==1{print $1}\')" != "$i" ]; then\n'
                  '  [ "$(ls -di -- "$t/c" 2>/dev/null | awk \'NR==1{print $1}\')" = "$i" ] && mv -- "$t/c" "$d/c"\n'
                  f'  rm -rf -- "$d"; echo {_ERROR}EEXIST; exit 1\n'
                  'fi\n'
                  'rm -rf -- "$d"; exit 0')
        try:
            target = base64.b64decode(next(line for line in lines if line.strip()).strip(), validate=True).decode("utf-8")
        except (StopIteration, ValueError, binascii.Error):
            raise WorkspaceError(500, "The SSH workspace couldn't say where the copy went")
        return {"entry": self._entry(target)}

    def delete(self, root_raw: Any, path: Any) -> Dict[str, Any]:
        root = self.root(root_raw)
        # Only the link goes, never what it points to: one to a secret can
        # be removed, as on this host.
        target = self._check(root, path, resolve=False)
        if target == root:
            raise WorkspaceError(400, "The workspace folder itself can't be deleted")
        self._run(self._guard(root) + f't={shlex.quote(target)}\n'
                  f'inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
                  f'[ -e "$t" ] || [ -L "$t" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
                  f'real "$t" && [ "$real" = "$root" ] && {{ echo {_ERROR}EACCES; exit 1; }}\n'
                  f'rm -rf -- "$t" || {{ echo {_ERROR}EACCES; exit 1; }}')
        return {"ok": True, "path": target}

    def upload(self, root_raw: Any, folder: Any, name: Any, data: bytes, overwrite: bool = False) -> Dict[str, Any]:
        root = self.root(root_raw)
        target = self._target(root, folder, name)
        if len(data) > UPLOAD_MAX_BYTES:
            raise WorkspaceError(413, "That file is too large to upload")
        self._write(root, target, data, create=False, overwrite=overwrite)
        return {"entry": self._entry(target)}

    # Artifacts: Delete from Host, as on this host: every path in one step, base64
    # on stdin, so any name survives and a page of files is one round trip.

    _ARTIFACTS = _FOLDERS + (
        'tab=$(printf \'\\t\')\n'
        'plain() { printf \'%s\' "$1" | { base64 -d 2>/dev/null || base64 -D; } && printf x; }\n'
        'coded() { printf \'%s\' "$1" | base64 | tr -d \'\\r\\n\'; }\n'
        # GNU stat, else BSD's; neither follows a link.
        'version() { { stat -c \'%d:%i:%s:%y:%z\' -- "$1" 2>/dev/null || stat -f \'%d:%i:%z:%Fm:%Fc\' -- "$1" 2>/dev/null; }'
        ' | tr \' \' _; }\n'
        # Sets $r, the entry itself in its real folder, and $k, a link or a file.
        'entry() { up "$1"; [ -d "$up" ] || { k=gone; return 1; };'
        ' real "$up" || { k=no_access; return 1; };'
        ' r="${real%/}/${1##*/}";'
        ' if [ -L "$r" ]; then k=l; elif [ ! -e "$r" ]; then k=gone; return 1;'
        ' elif [ -f "$r" ]; then k=f; else k=not_file; return 1; fi; }\n')

    def _artifact_paths(self, ids: List[str]) -> tuple:
        """Each id's path there, and why the others are refused unasked."""
        paths: Dict[str, str] = {}
        refused: Dict[str, str] = {}
        for raw in ids:
            try:
                if not raw.startswith(("/", "~/")):
                    raise _Refused("failed")
                path = self._norm(raw)
                path.encode("utf-8")
                if self._sensitive(path):
                    raise _Refused("protected")
                paths[raw] = path
            except _Refused as exc:
                refused[raw] = exc.code
            except (WorkspaceError, UnicodeEncodeError):
                refused[raw] = "failed"
        return paths, refused

    def check_artifacts(self, ids: Any, timeout: Optional[int] = None) -> Dict[str, Any]:
        wanted = _artifact_ids(ids)
        paths, refused = self._artifact_paths(wanted)
        answers: Dict[str, Dict[str, Any]] = {}
        if paths:
            encoded = {_b64(path): path for path in paths.values()}
            lines = self._run(self._ARTIFACTS + 'while IFS= read -r l; do [ -n "$l" ] || continue;'
                              ' p=$(plain "$l") || continue; p=${p%x};'
                              ' if entry "$p"; then v=$(version "$r"); s=${v#*:*:}; s=${s%%:*};'
                              ' printf \'%s\\t%s\\t%s\\t%s\\t%s\\n\' "$l" "$k" "$(coded "$r")" "$s" "$v";'
                              ' else printf \'%s\\t%s\\n\' "$l" "$k"; fi; done',
                              timeout=timeout, stdin="".join(f"{line}\n" for line in encoded))
            for line in lines:
                parts = line.split("\t")
                if parts[0] not in encoded:
                    continue
                answers[encoded[parts[0]]] = self._checked(parts)
        files = []
        for raw in wanted:
            found = answers.get(paths[raw], {"refused": "failed"}) if raw in paths else {"refused": refused[raw]}
            files.append({"id": raw, **found})
        return {"files": files}

    def _checked(self, parts: List[str]) -> Dict[str, Any]:
        if len(parts) != 5:
            code = parts[1] if len(parts) == 2 else ""
            return {"refused": code if code in {"gone", "not_file", "no_access"} else "failed"}
        try:
            real = base64.b64decode(parts[2], validate=True).decode("utf-8")
        except (ValueError, binascii.Error):
            return {"refused": "failed"}
        if self._sensitive(real):
            return {"refused": "protected"}
        if _is_saved_copy(real):
            return {"refused": "saved_copy"}
        if not _VERSION_RE.fullmatch(parts[4]):
            return {"refused": "failed"}  # no stat there: which file it is can't be told
        link = parts[1] == "l"
        return {"path": real, "link": link, "version": parts[4],
                **({"size": int(parts[3])} if not link and parts[3].isdigit() else {})}

    def delete_artifacts(self, files: Any) -> Dict[str, Any]:
        versions = _artifact_versions(files)
        results: Dict[str, str] = {}
        doomed: Dict[str, List[str]] = {}
        began = time.monotonic()
        try:
            looked = self.check_artifacts(list(versions), timeout=ARTIFACT_LOOK_TIMEOUT_S)["files"]
        except Exception:  # noqa: BLE001 - the machine didn't say: nothing was sent to delete
            looked = [{"id": raw, "refused": "failed"} for raw in versions]
        left = int(ARTIFACT_DELETE_BUDGET_S - (time.monotonic() - began))
        if left < SSH_FOLDER_CHECK_TIMEOUT_S:
            # Too late to delete and still say how it went.
            looked = [file if "refused" in file else {"id": file["id"], "refused": "failed"} for file in looked]
        for file in looked:
            if "refused" in file:
                results[file["id"]] = file["refused"]
            elif file["version"] != versions[file["id"]]:
                results[file["id"]] = "changed"
            else:
                doomed.setdefault(_b64(file["path"]), []).append(file["id"])
        if doomed:
            stdin = "".join(f"{path}\t{versions[ids[0]]}\n" for path, ids in doomed.items())
            # Looked at once more right before it goes. rm without -r: never
            # a folder that took the file's place.
            script = (self._ARTIFACTS + 'while IFS="$tab" read -r l want; do [ -n "$l" ] || continue;'
                      ' p=$(plain "$l") || continue; p=${p%x};'
                      ' if ! entry "$p"; then o=$k; elif [ "$r" != "$p" ] || [ "$(version "$r")" != "$want" ]; then o=changed;'
                      ' else rm -f -- "$r" </dev/null 2>/dev/null;'
                      ' if [ -e "$r" ] || [ -L "$r" ]; then o=no_access; else o=deleted; fi; fi;'
                      ' printf \'%s\\t%s\\n\' "$l" "$o"; done')
            try:
                output = self._fs._execute(script, stdin_data=stdin, timeout=min(left, SSH_STEP_TIMEOUT_S)).get("output") or ""
            except Exception:  # noqa: BLE001 - sent, and the machine never said how it went
                output = ""
            said = dict(line.split("\t", 1) for line in output.splitlines() if "\t" in line)
            for path, ids in doomed.items():
                status = said.get(path, "").strip()
                if status not in {"deleted", "gone", "changed", "not_file", "no_access"}:
                    status = "unknown"
                for raw in ids:
                    results[raw] = status
        return {"results": [{"id": raw, "status": results[raw]} for raw in versions]}
