"""Which plugin versions this Hermes installs: the stable one that came with
the person's Conduit, or every one (hermes-conduit issue 5289).

Hermes updates a plugin installed from git with ``git pull``, each night on its
own and when asked, and pull follows whatever the checkout's branch tracks. So
"stable" makes the branch track that version's tag (``v0.340.0``, which the
release workflow pushes with every version) in place of main: Hermes' update
then brings the plugin up to that version and finds nothing newer until Conduit
names a later one. A host already at that version or past it follows itself
until then, so it never downgrades and its update says current: Hermes clones
no history, so git can't tell that an older tag is behind the checkout and
fails the pull (notifier#2029). The choice is kept in the root Hermes home and
put back on the checkout when the plugin loads, so a reinstall keeps it.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

from fastapi import HTTPException, Request, Response

from . import capabilities, core

logger = core.logger
router = core.router

NO_STORE = {"Cache-Control": "no-store"}
CHANNEL_FILE = "update-channel.json"
CHANNEL_MAX_BODY_BYTES = 4096
MAIN = "refs/heads/main"
ORIGIN = "origin"
ITSELF = "."  # git's name for the repository it runs in
OWN_BRANCH = "main"  # the one Hermes' clone is on; any other is the person's own
_VERSION = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}")
_MANIFEST_VERSION = re.compile(rf"""^version:\s*["']?({_VERSION.pattern})["']?\s*(?:#.*)?$""", re.MULTILINE)
_TAG = re.compile(r"refs/tags/v[0-9]+(?:\.[0-9]+){2}")
GIT_LIMIT_S = 10.0
ASK_ORIGIN_LIMIT_S = 20.0
_lock = threading.RLock()
_limiter = core._MintLimiter(30, 60.0, message="Too many plugin version changes; try again shortly")


def parts(version: str) -> tuple:
    return tuple(int(part) for part in version.split("."))


def checked(version: Any) -> str:
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise core.TokenError(400, "version must be a plugin version, like 0.340.0")
    return version


def _tag(version: str) -> str:
    return f"refs/tags/v{version}"


# --- What the person chose ----------------------------------------------------


def _path() -> Path:
    return core._forward_key_path().with_name(CHANNEL_FILE)


def chosen() -> Dict[str, Any]:
    """``{"channel": "stable" | "latest" | None, "version": the stable one's}``."""
    try:
        kept = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, ImportError):
        kept = None
    kept = kept if isinstance(kept, dict) else {}
    if kept.get("channel") == "latest":
        return {"channel": "latest", "version": None}
    version = kept.get("version")
    if kept.get("channel") == "stable" and isinstance(version, str) and _VERSION.fullmatch(version):
        return {"channel": "stable", "version": version}
    return {"channel": None, "version": None}


def _keep(choice: Dict[str, Any]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, spare = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(choice, handle)
        os.replace(spare, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(spare)
        raise


# --- The checkout -------------------------------------------------------------


def _checkout() -> Path:
    # A profile's copy is a link to the main install, which every profile follows.
    return Path(os.path.realpath(core._plugin_root()))


def _git(*args: str, limit_s: float = GIT_LIMIT_S) -> subprocess.CompletedProcess:
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("git")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    # Only this checkout, whatever repository the dashboard was started in.
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(name, None)
    return subprocess.run([git, "-C", str(_checkout()), *args], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace", timeout=limit_s,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _branch() -> Optional[str]:
    """The branch the checkout is on, without running git (capabilities asks each time)."""
    try:
        head = (_checkout() / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else None


def _held_by_hermes() -> bool:
    """Whether Hermes moves this install some other way: pinned to a commit by
    hand, or from its catalog. Pull never runs there."""
    root = _checkout()
    try:
        records = json.loads((root.parent / ".install-metadata.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True  # unreadable: Hermes refuses to update from it too
    record = records.get(root.name) if isinstance(records, dict) else None
    return isinstance(record, dict) and (record.get("pinned") is True or isinstance(record.get("catalog"), dict))


def supported() -> bool:
    return not capabilities.is_managed() and _branch() == OWN_BRANCH and not _held_by_hermes()


def _tracked(branch: str) -> Tuple[Optional[str], Optional[str]]:
    """The remote and the ref the branch follows."""
    found = _git("config", "--local", "--get-regexp", rf"^branch\.{re.escape(branch)}\.(remote|merge)$")
    lines = found.stdout.splitlines() if found.returncode == 0 else []
    kept = dict(line.split(" ", 1) for line in lines if " " in line)
    return kept.get(f"branch.{branch}.remote"), kept.get(f"branch.{branch}.merge")


def _reached(version: str) -> bool:
    """Whether the checkout's commit is ``version`` or a later one. One that can't be read isn't.
    The commit's, since the file on disk can have the person's edits, which Hermes' pull keeps
    aside: a version typed there is not the one installed."""
    found = _git("show", "HEAD:./plugin.yaml")
    installed = _MANIFEST_VERSION.search(found.stdout) if found.returncode == 0 else None
    return installed is not None and parts(installed.group(1)) >= parts(version)


def _track(version: Optional[str]) -> bool:
    """Makes the checkout's branch follow ``version``'s tag, or main for None.
    False on a checkout this leaves alone: one on a branch of the person's own.
    Raises when git's settings can't be read or written: what the branch follows
    is then as it was, and a pull there could pass for the update asked for."""
    branch = _branch()
    if branch is None or not supported():
        return False
    try:
        remote, ref = _tracked(branch)
        if ref is None or (ref != MAIN and not _TAG.fullmatch(ref)):
            return False
        if version is not None and remote in (ORIGIN, ITSELF) and _reached(version):
            to_remote, to_ref = ITSELF, MAIN
        else:
            to_remote = ORIGIN if remote == ITSELF else remote
            to_ref = MAIN if version is None else _tag(version)
    except FileNotFoundError:  # no git: Hermes' pull has none either, and says so
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise _unset(exc) from exc
    steps = [("remote", remote, to_remote), ("merge", ref, to_ref)]
    # Half way, a pull must not go to the origin's main. With the remote set
    # first on the way to itself, and last on the way back, it can't.
    if to_remote != ITSELF:
        steps.reverse()
    tried = []
    for name, was, to in steps:
        if was == to:
            continue
        tried.append((name, was))
        try:
            found = _git("config", "--local", f"branch.{branch}.{name}", to)
            problem = None if found.returncode == 0 else found.stderr.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            problem = exc
        if problem is not None:
            # The last one too: a git that didn't answer may still have written it.
            for back, before in reversed(tried):
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    _git("config", "--local", f"branch.{branch}.{back}", before)
            raise _unset(problem)
    return True


def _unset(problem: Any) -> core.TokenError:
    said = str(problem) if isinstance(problem, str) else type(problem).__name__
    logger.warning("Conduit plugin: couldn't change what the plugin's checkout follows: %s", said[:300])
    return core.TokenError(503, f"This Hermes couldn't change which plugin version its copy follows: {said[:200] or 'git failed'}")


def apply() -> bool:
    """Puts what the person chose on the checkout (main while they chose nothing)."""
    with _lock:
        choice = chosen()
        return _track(choice["version"] if choice["channel"] == "stable" else None)


def _published(version: str) -> bool:
    """Whether the checkout's origin has ``version``'s tag. Raises when it can't be asked."""
    try:
        code = _git("ls-remote", "--exit-code", "origin", _tag(version), limit_s=ASK_ORIGIN_LIMIT_S).returncode
    except (OSError, subprocess.SubprocessError):  # no git, or no answer in time
        code = None
    if code not in (0, 2):  # 2: reached, and no such ref
        raise core.TokenError(503, "This Hermes couldn't reach the plugin's repository; try again shortly")
    return code == 0


def view() -> Optional[Dict[str, Any]]:
    """What /capabilities says of it; None where Hermes moves the plugin another way."""
    try:
        return chosen() if supported() else None
    except Exception:  # noqa: BLE001 — not knowing offers nothing
        logger.debug("Conduit plugin: couldn't tell which versions this host installs", exc_info=True)
        return None


def choose(body: Any) -> Dict[str, Any]:
    """Keeps the person's choice. A stable version never goes back to an
    earlier one: two Conduits of different builds each name their own, and the
    newer one's stands."""
    channel = body.get("channel") if isinstance(body, dict) else None
    if channel not in ("stable", "latest"):
        raise core.TokenError(400, "channel must be stable or latest")
    version = checked(body.get("version")) if channel == "stable" else None
    if not supported():
        raise core.TokenError(409, "Hermes doesn't update this copy of the plugin from its repository, so there's no version to choose")
    with _lock:
        before = chosen()
        if version is not None and before["channel"] == "stable" and parts(before["version"]) >= parts(version):
            version = before["version"]
        choice = {"channel": channel, "version": version}
        if version is not None and choice != before and not _published(version):
            raise core.TokenError(404, f"Plugin {version} isn't published as a version to stay on")
        _keep(choice)
        applied = False
        try:
            applied = apply()
        finally:
            if not applied:
                _keep(before)
        if not applied:
            raise core.TokenError(409, "This copy of the plugin follows a branch of its own, so Conduit leaves it there")
        return choice


def _go_to(version: Optional[str]) -> Optional[str]:
    """Sets the checkout to follow ``version``, or main for None. Why it couldn't, else None."""
    try:
        if version is not None and supported() and not _published(version):
            return f"Plugin {version} isn't published as a version to install"
        with _lock:
            _track(version)
    except core.TokenError as exc:
        return str(exc)
    except (OSError, subprocess.SubprocessError):
        logger.warning("Conduit plugin: couldn't set what the update follows", exc_info=True)
        if version is not None:
            return f"This Hermes couldn't look for plugin {version}"
    return None


@contextlib.contextmanager
def updating_to(version: Optional[str]) -> Iterator[Optional[str]]:
    """What Hermes' pull follows while it runs: ``version``, or main when none
    is named (an update asked for by a Conduit that names none means the newest).
    The person's choice is back on the checkout after it. Yields why it can't go
    there, or None."""
    refused = _go_to(version)
    if refused is not None:
        yield refused
        return
    try:
        yield None
    finally:
        # The update stands without it, and the next start puts the choice back.
        with contextlib.suppress(OSError, subprocess.SubprocessError, core.TokenError):
            apply()


def _apply_at_start() -> None:
    try:
        if chosen()["channel"]:
            apply()
    except Exception:  # noqa: BLE001 — a fault here mustn't stop the dashboard
        logger.warning("Conduit plugin: couldn't put back which versions this host installs", exc_info=True)


threading.Thread(target=_apply_at_start, name="conduit-update-channel", daemon=True).start()


@router.post("/self/channel")
async def post_self_channel(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if core._native_ticket_home(request) is not None:
        raise HTTPException(status_code=403, detail="Plugin versions answer the dashboard's owner only", headers=NO_STORE)
    body = await core._read_json_body(request, CHANNEL_MAX_BODY_BYTES)
    try:
        return {"ok": True, "update_channel": await core._run_scoped(None, core._limited(_limiter, None, lambda: choose(body)))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("plugin version choice", exc, feature="Plugin versions")
