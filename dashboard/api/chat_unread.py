"""Unread chats: when each chat last got a row the chat shows (chat_unread),
so a background turn's hidden rows don't make a chat unread."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
CHAT_UNREAD_MAX_BODY_BYTES = 64 * 1024
# A list asks with its catalog reads, only for the chats that look unread.
_chat_unread_limiter = core._MintLimiter(240, 60.0, message="Too many unread checks; try again shortly")


def read_last_visible(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict) or not isinstance(body.get("ids"), list):
        raise core.TokenError(400, "Expected a JSON object with ids")
    module = core._plugin_package_module("chat_unread")
    hermes = core._plugin_package_module("pulse_hermes")
    from hermes_constants import get_hermes_home

    try:
        # Only a client that reads ``running`` can be given answers with a
        # running turn held back: another would keep one as a read.
        running: Optional[set] = set() if body.get("hold_running") is True else None
        sessions = module.last_visible(get_hermes_home(), body["ids"], running)
        return {"sessions": sessions} if running is None else {"sessions": sessions, "running": sorted(running)}
    except hermes.HermesUnreadable:
        raise core.TokenError(503, "Hermes' chats can't be read right now")


@router.post("/sessions/last-visible")
async def post_last_visible(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """Per chat id in ``ids``, when it last got a row the chat shows (seconds
    since the epoch, the host's clock), or null when it has none; a chat it
    can't tell for (past 200 ids, an odd row, newest 1,000 shown rows that are
    all silence markers) is left out. With ``hold_running`` true in the body,
    ``running`` lists the chats whose turn is running, answered without what
    that turn has written so far."""
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, CHAT_UNREAD_MAX_BODY_BYTES)
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return {"ok": True, **(await core._run_scoped(
            profile, core._limited(_chat_unread_limiter, profile, lambda: read_last_visible(body))))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("last-visible", exc, feature="Unread chats")
