"""The bot directory, as the user sees it: each bot's Holds list (what it registered, its visibility and how
current it is, with Remove and a visibility pick) and the category policy table (who may discover each
category). The store and its rules are directory_store.py; the tool is directory_tool.py.

These routes are the user's: they may widen what a bot could only narrow. The directory stays a discovery
mechanism only; nothing here gives any bot a resource.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
DIRECTORY_MAX_BODY_BYTES = 8 * 1024
_directory_limiter = core._MintLimiter(120, 60.0, message="Too many directory changes; try again shortly")


def _here() -> Any:
    """This profile as the directory sees it, with the other bots on this host."""
    tool = core._plugin_package_module("directory_tool")
    sharing = core._plugin_package_module("profile_sharing")
    titles = core._plugin_package_module("session_titles")
    home = Path(core._calls_home())
    store = core._plugin_package_module("directory_store")
    profile = home.name if home.parent.name == "profiles" and home.name else "default"
    bots = [(name, path, titles._bot_name(path)) for name, path in sharing.profile_homes(home)]
    return tool, store, tool.Here(home=home, me=profile, name=titles._bot_name(home), bots=bots, ago=_ago)


def _ago(when: float) -> str:
    import time

    seconds = max(0, int(time.time() - float(when or 0)))
    if seconds < 3600:
        return "just now" if seconds < 60 else f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def _row(tool: Any, store: Any, here: Any, directory: Any, entry: Dict[str, Any], policy: Dict[str, Any]
         ) -> Dict[str, Any]:
    level, bots = directory.visibility(entry, policy)
    return {"id": entry["id"], "title": entry["title"], "summary": entry["summary"], "relation": entry["relation"],
            "category": entry["category"], "category_name": store.CATEGORY_NAMES.get(entry["category"], ""),
            "sensitive": entry["sensitive"], "aliases": entry["aliases"], "via": entry["via"],
            "visibility": {"level": level, "bots": sorted(bots), "own": entry["visibility"],
                           "set_by": entry["visibility_by"]},
            "confirmed_at": entry["confirmed_at"], "confirmed_how": entry["confirmed_how"],
            "needs_confirmation": store.needs_confirmation(entry), "check_days": entry["check_days"],
            "checked_at": entry["checked_at"] or None, "check_ok": entry["check_ok"],
            "flag": entry["flag"] or None, "flag_detail": entry["flag_detail"] or None,
            "found": entry["found"], "asked": entry["asked"], "source": entry["source"],
            "created_at": entry["created_at"], "updated_at": entry["updated_at"], "rev": entry["rev"],
            "state": tool._state(here, entry)}


def _bots(here: Any) -> list:
    return [{"profile": here.me, "name": here.name}] + [{"profile": profile, "name": name}
                                                         for profile, _, name in here.bots]


def read_holds() -> Dict[str, Any]:
    tool, store, here = _here()
    directory = here.directory
    policy = directory.policy()
    entries = directory.owned(here.me)
    return {"bot": {"profile": here.me, "name": here.name}, "limit": store.MAX_LIVE,
            "entries": [_row(tool, store, here, directory, entry, policy) for entry in entries],
            "bots": _bots(here)}


def remove_hold(body: Any) -> Dict[str, Any]:
    tool, store, here = _here()
    entry_id = body.get("id") if isinstance(body, dict) else None
    if not isinstance(entry_id, str) or not entry_id:
        raise core.TokenError(400, "id is required")
    directory = here.directory
    entry = directory.get(entry_id)
    if entry is None or entry["owner"] != here.me:
        raise core.TokenError(404, "This bot has no such entry")
    try:
        directory.remove(None, entry_id)
    except store.DirectoryError as exc:
        raise core.TokenError(404, str(exc))
    directory.count("user_removed")
    return {"removed": entry_id}


def set_hold_visibility(body: Any) -> Dict[str, Any]:
    tool, store, here = _here()
    if not isinstance(body, dict) or not isinstance(body.get("id"), str):
        raise core.TokenError(400, "id and visibility are required")
    directory = here.directory
    entry = directory.get(body["id"])
    if entry is None or entry["owner"] != here.me or entry["deleted"]:
        raise core.TokenError(404, "This bot has no such entry")
    try:
        changed = directory.update(None, body["id"], {"visibility": body.get("visibility"),
                                                      "bots": body.get("bots") or []}, by="user")
    except store.DirectoryError as exc:
        raise core.TokenError(400, str(exc))
    return {"entry": _row(tool, store, here, directory, changed, directory.policy())}


def read_policy() -> Dict[str, Any]:
    _, store, here = _here()
    policy = here.directory.policy()
    return {"categories": [policy[category] for category in store.CATEGORIES], "levels": list(store.LEVELS),
            "bots": _bots(here)}


def save_policy(body: Any) -> Dict[str, Any]:
    _, store, here = _here()
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object")
    bots = body.get("bots") or []
    if not isinstance(bots, list):
        raise core.TokenError(400, "bots is a list of profiles")
    try:
        return {"category": here.directory.set_policy(str(body.get("category") or ""), str(body.get("level") or ""),
                                                      [str(bot) for bot in bots])}
    except store.DirectoryError as exc:
        raise core.TokenError(400, str(exc))


async def _route(request: Request, profile: Optional[str], run: Any) -> Dict[str, Any]:
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(_directory_limiter, profile, run)))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("directory", exc, feature="Bot directory")


@router.get("/directory/holds")
async def get_directory_holds(request: Request, response: Response, profile: Optional[str] = None
                              ) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _route(request, profile, read_holds)


@router.post("/directory/holds/remove")
async def post_directory_holds_remove(request: Request, response: Response, profile: Optional[str] = None
                                      ) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, DIRECTORY_MAX_BODY_BYTES)
    return await _route(request, profile, lambda: remove_hold(body))


@router.post("/directory/holds/visibility")
async def post_directory_holds_visibility(request: Request, response: Response, profile: Optional[str] = None
                                          ) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, DIRECTORY_MAX_BODY_BYTES)
    return await _route(request, profile, lambda: set_hold_visibility(body))


@router.get("/directory/policy")
async def get_directory_policy(request: Request, response: Response, profile: Optional[str] = None
                               ) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _route(request, profile, read_policy)


@router.post("/directory/policy")
async def post_directory_policy(request: Request, response: Response, profile: Optional[str] = None
                                ) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, DIRECTORY_MAX_BODY_BYTES)
    return await _route(request, profile, lambda: save_policy(body))
