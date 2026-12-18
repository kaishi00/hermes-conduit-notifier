"""Chat list previews: each chat's newest message the chat shows, for the
list's second line (hermes-conduit#3717). Hermes' listing only carries its
first prompt."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
CHAT_PREVIEWS_MAX_BODY_BYTES = 64 * 1024
# A list asks with its catalog reads, only for the chats that moved.
_chat_previews_limiter = core._MintLimiter(240, 60.0, message="Too many preview reads; try again shortly")


def read_latest_preview(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict) or not isinstance(body.get("ids"), list):
        raise core.TokenError(400, "Expected a JSON object with ids")
    module = core._plugin_package_module("chat_unread")
    hermes = core._plugin_package_module("pulse_hermes")
    from hermes_constants import get_hermes_home

    try:
        return {"sessions": module.latest_preview(get_hermes_home(), body["ids"])}
    except hermes.HermesUnreadable:
        raise core.TokenError(503, "Hermes' chats can't be read right now")


@router.post("/sessions/latest-preview")
async def post_latest_preview(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """Per chat id in ``ids``, its newest message the chat shows:
    ``{"role", "text", "at"}`` (a prompt as typed, whitespace folded, at most
    300 characters, without a summary a compaction folded into it; a note
    written between turns as ``"role": "note"``, a cron report as its job's
    name and the report), or null
    when it has none; a chat it can't tell for (past 200 ids, newest 1,000
    shown rows that are all silence markers or prompts with no words left,
    such as only pictures) is left out."""
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, CHAT_PREVIEWS_MAX_BODY_BYTES)
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return {"ok": True, **(await core._run_scoped(
            profile, core._limited(_chat_previews_limiter, profile, lambda: read_latest_preview(body))))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("latest-preview", exc, feature="Chat list previews")
