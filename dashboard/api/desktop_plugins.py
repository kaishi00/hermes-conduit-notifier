"""Hermes Desktop plugins on this host, for Conduit for desktop to run
(hermes-conduit-notifier issue 1409): ``GET /desktop-plugins`` lists them and
``GET /desktop-plugins/source`` hands one's ``plugin.js``.

Hermes serves the same files at ``/api/desktop-plugins/*`` from its Webapp
only, and only on a Hermes newer than 1.0.0; these routes answer on every
host the plugin runs on. They read and never write: Hermes Desktop and the
Webapp copy a package's desktop half into ``<root>/desktop-plugins/``, and
where neither has run, the half is read from the package where it lies
(``<home>/plugins/<name>/plugin.js`` or ``.../desktop/plugin.js``, the default
home first, as Hermes' own copy picks it).

The plugin's own half (boards drawn in Hermes Desktop) is left out: Conduit
draws those itself.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, Response

from . import core

router = core.router

DESKTOP_PLUGINS_DIR = "desktop-plugins"
PACKAGE_MARKER = ".hermes-package.json"
ENTRY = "plugin.js"
# Hermes Desktop's PLUGIN_SOURCE_MAX_BYTES: a plugin loads whole or not at all.
SOURCE_MAX_BYTES = 16 * 1024 * 1024
MAX_PLUGINS = 200
OWN_PACKAGE = "conduit_push"
# Hermes' catalog names: a folder name, never a path.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
NO_STORE = {"Cache-Control": "no-store"}


def _hermes_root() -> Path:
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except (ImportError, AttributeError):  # an older Hermes: one home
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())


def _dirs(folder: Path) -> List[str]:
    try:
        return sorted(entry.name for entry in os.scandir(folder) if entry.is_dir())
    except OSError:
        return []


def _entry(folder: Path) -> Optional[Path]:
    """``folder``'s plugin.js when it is a regular file of its own: a linked
    folder is followed, as Hermes Desktop follows one, a linked file never
    (it could name any file on the host)."""
    try:
        entry = folder.resolve(strict=True) / ENTRY
        if not stat.S_ISREG(os.lstat(entry).st_mode):
            return None
    except OSError:
        return None
    return entry


def find_plugins() -> Dict[str, Tuple[Path, Optional[str]]]:
    """Each desktop plugin's entry file and the agent package it is the half
    of (None for a standalone one), by folder name."""
    root = _hermes_root()
    found: Dict[str, Tuple[Path, Optional[str]]] = {}
    app_root = root / DESKTOP_PLUGINS_DIR
    for name in _dirs(app_root):
        if not _NAME.fullmatch(name) or name == OWN_PACKAGE:
            continue
        entry = _entry(app_root / name)
        if entry is not None:
            found[name] = (entry, name if os.path.lexists(app_root / name / PACKAGE_MARKER) else None)
    homes = [root, *(root / "profiles" / profile for profile in _dirs(root / "profiles"))]
    for home in homes:
        for name in _dirs(home / "plugins"):
            if name in found or not _NAME.fullmatch(name) or name == OWN_PACKAGE:
                continue
            for source in (home / "plugins" / name, home / "plugins" / name / "desktop"):
                entry = _entry(source)
                if entry is not None:
                    found[name] = (entry, name)
                    break
    return found


def list_plugins() -> Dict[str, Any]:
    plugins = []
    # The cap counts the rows listed: one that can't be read gives its place to the next.
    for name, (entry, package) in sorted(find_plugins().items()):
        if len(plugins) >= MAX_PLUGINS:
            break
        try:
            size = os.stat(entry).st_size
        except OSError:
            continue
        plugins.append({"name": name, "package": package, "bytes": size})
    return {"plugins": plugins}


def read_source(name: Any) -> Dict[str, Any]:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise core.TokenError(400, "Not a desktop plugin's name")
    entry, package = find_plugins().get(name, (None, None))
    if entry is None:
        raise core.TokenError(404, "No such desktop plugin on this host")
    try:
        fd = os.open(entry, _OPEN_FLAGS)
    except OSError:
        raise core.TokenError(404, "No such desktop plugin on this host")
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        # Swapped for a link or a device between the listing and the open: not the file that was listed.
        if not stat.S_ISREG(info.st_mode):
            raise core.TokenError(404, "No such desktop plugin on this host")
        if info.st_size > SOURCE_MAX_BYTES:
            raise core.TokenError(413, "The plugin's file is larger than 16 MB")
        data = handle.read(SOURCE_MAX_BYTES + 1)
    if len(data) > SOURCE_MAX_BYTES:
        raise core.TokenError(413, "The plugin's file is larger than 16 MB")
    return {"name": name, "package": package, "bytes": len(data), "text": data.decode("utf-8-sig", errors="replace")}


async def _answer(route: str, run: Any) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(run)
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except Exception as exc:
        raise core._unexpected(route, exc, feature="Desktop plugins")


@router.get("/desktop-plugins")
async def get_desktop_plugins(response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _answer("desktop-plugins", list_plugins)


@router.get("/desktop-plugins/source")
async def get_desktop_plugin_source(response: Response, name: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _answer("desktop-plugins/source", lambda: read_source(name))
