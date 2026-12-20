"""Composer drafts and starred chats: the drafts and starred chats the user
keeps on every Conduit signed in to this profile (chat_sync_store)."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
CHAT_SYNC_LIMIT = 120
CHAT_SYNC_WINDOW_S = 60.0
# The store's whole file, with room for the request around it.
CHAT_SYNC_MAX_BODY_BYTES = 600 * 1024

_chat_sync_limiter = core._MintLimiter(CHAT_SYNC_LIMIT, CHAT_SYNC_WINDOW_S,
                                      message="Too many chat syncs; try again shortly")


def _store() -> Any:
    module = core._plugin_package_module("chat_sync_store")
    return module, module.ChatSyncStore(core._calls_home())


def read_chat_sync() -> Dict[str, Any]:
    module, store = _store()
    try:
        return store.snapshot()
    except module.ChatSyncError as exc:
        raise core.TokenError(503, str(exc))


def save_chat_sync(body: Any) -> Dict[str, Any]:
    module, store = _store()
    try:
        return store.sync(body)
    except module.ChatSyncError as exc:
        raise core.TokenError(413 if exc.code in ("too_large", "too_many") else 400, str(exc))


async def _route(profile: Optional[str], run: Any) -> Dict[str, Any]:
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(_chat_sync_limiter, profile, run)))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("chat-sync", exc, feature="Chat sync")


@router.get("/chats/sync")
async def get_chats_sync(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _route(profile, read_chat_sync)


@router.post("/chats/sync")
async def post_chats_sync(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, CHAT_SYNC_MAX_BODY_BYTES)
    return await _route(profile, lambda: save_chat_sync(body))
