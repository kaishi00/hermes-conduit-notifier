"""Owner-only participation in an explicitly chosen Teams meeting; no media capture."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from fastapi import HTTPException, Request, Response

from . import core, link_status

router = core.router
_limiter = core._MintLimiter(40, 60.0, message="Too many meeting operations; wait a moment")


def _default_scope(request):
    # The upstream SDK may append the dashboard's selected management profile.
    query = list(request.query_params.multi_items())
    return not query or query == [("profile", "default")]


def _run(action, body):
    module = core._plugin_package_module("teams_meeting")
    try:
        cfg = module.Config.load(os.environ)
        if cfg is None:
            if action == "status":
                return {"enabled": False}
            raise module.Refusal("Teams meeting participation is not enabled on this host.", 409)
        root = link_status._host_root()
        if Path(core._calls_home()).resolve() != root.resolve():
            raise module.Refusal("Use the owner dashboard in its default host profile.", 403)
        return module.Meeting(root, cfg).run(action, body)
    except module.Refusal as error:
        raise HTTPException(error.status, str(error), headers={"Cache-Control": "no-store"}) from None
    except (sqlite3.Error, OSError):
        raise HTTPException(503, "The meeting receipt is unavailable. Check the Teams roster before retrying.",
                            headers={"Cache-Control": "no-store"}) from None


@router.get("/meeting-participant")
async def get_meeting_participant(request: Request, response: Response):
    core._owner_only(request, "Meeting participation")
    response.headers["Cache-Control"] = "no-store"
    if not _default_scope(request):
        raise HTTPException(403, "Use the default host profile.", headers={"Cache-Control": "no-store"})
    return await core._run_scoped(None, lambda: _run("status", None))


@router.post("/meeting-participant/{action}")
async def change_meeting_participant(action: str, request: Request, response: Response):
    core._owner_only(request, "Meeting participation")
    response.headers["Cache-Control"] = "no-store"
    if (action not in ("join", "leave", "refresh", "reconcile") or
        request.headers.get("content-type", "").split(";")[0].lower().strip() != "application/json" or
        request.headers.get("x-conduit-meeting-intent") != "owner" or not _default_scope(request)):
        raise HTTPException(400, "Use the meeting controls on the owner dashboard.",
                            headers={"Cache-Control": "no-store"})
    body = await core._read_json_body(request, 2048)
    try:
        return await core._run_scoped(None, core._limited(_limiter, None, lambda: _run(action, body)))
    except core.TokenError as exc:
        raise HTTPException(exc.status, str(exc), headers={"Cache-Control": "no-store"}) from None
