"""Bots' pictures: a revision for each bot's picture file, so Conduit reads a
picture again once it changes on the host (desktop issue 2086)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Request, Response

from . import core

router = core.router


# --- Bots' picture revisions ---------------------------------------------------
#
# Hermes keeps a bot's picture as its profile's assets/avatar.<ext>
# (profiles.set_asset) and its roster rows say only `has_avatar`, with no
# revision, and nothing is broadcast when the file changes. So a picture a
# host-side script swaps (one that matches what the bot is doing, say) showed
# in Conduit only after a restart. Conduit asks this route for the names it
# shows, on each roster read and on a short round while a window is open, and
# reads a bot's picture again only when its revision moves. A revision is a
# stat: the format, mtime and size of the file profiles.get_asset would read
# (its order: png, jpg, webp), never the bytes.

# Hermes' asset formats, in the order profiles.get_asset looks for them.
_ASSET_EXTS = ("png", "jpg", "webp")
# Hermes' profile ids (hermes_constants.PROFILE_ID_RE), "default" included.
_PROFILE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
# More names than any roster holds; the rest are left out.
MAX_NAMES = 200


def picture_revision(home: Path) -> Optional[str]:
    """``<ext>:<mtime ns>:<size>`` of the profile's picture, None without one."""
    for ext in _ASSET_EXTS:
        path = home / "assets" / f"avatar.{ext}"
        # As Hermes' has_avatar counts one: any file, empty included, so the
        # roster and the revisions agree on which bots have a picture.
        try:
            if path.is_file():
                stat = path.stat()
                return f"{ext}:{stat.st_mtime_ns}:{stat.st_size}"
        except OSError:
            continue
    return None


def _names(raw: str) -> List[str]:
    seen: List[str] = []
    for part in raw.split(","):
        name = part.strip().lower()
        if _PROFILE_ID.match(name) and name not in seen:
            seen.append(name)
        if len(seen) >= MAX_NAMES:
            break
    return seen


def picture_revisions(names: List[str], ticket_home: Optional[str]) -> Dict[str, Optional[str]]:
    """Each named profile's revision. A Hermes Desktop ticket, one profile's
    principal, gets its own profile's only; a name Hermes can't place is left out."""
    revisions: Dict[str, Optional[str]] = {}
    for name in names:
        if ticket_home is not None and not core._job_profile_on_home(name, ticket_home):
            continue
        try:
            home = Path(core._profile_dir(name))
        except Exception:  # noqa: BLE001 — Hermes can't place the name
            continue
        if home.is_dir():
            revisions[name] = picture_revision(home)
    return revisions


@router.get("/profiles/avatars")
async def get_picture_revisions(request: Request, response: Response, names: str = "") -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    ticket_home = core._native_ticket_home(request)
    revisions = await asyncio.get_running_loop().run_in_executor(
        None, picture_revisions, _names(names), ticket_home)
    return {"revisions": revisions}
