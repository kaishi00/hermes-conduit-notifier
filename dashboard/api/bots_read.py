"""Read Bot Chats and group chats: how far the user has read each one, for the
unread dots of every Conduit on this Hermes (bots_read_store)."""

from __future__ import annotations

import time
from typing import Any, Callable, Dict

from fastapi import HTTPException, Request, Response

from . import core

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
BOTS_READ_MAX_BODY_BYTES = 256 * 1024
# Each device reads them about once a minute, and writes as chats are read.
_bots_read_limiter = core._MintLimiter(240, 60.0, message="Too many read marks; try again shortly")


def _store() -> Any:
    module = core._plugin_package_module("bots_read_store")
    # One file for the whole Hermes: devices on different profiles list the
    # same bots and rooms.
    root = core._plugin_package_module("room_settings").root_home(core._calls_home())
    return module, module.BotsReadStore(root)


def read_bots_read() -> Dict[str, Any]:
    _, store = _store()
    try:
        return store.read()
    except OSError:
        raise core.TokenError(503, "The read marks can't be read right now")


def save_bots_read(body: Any, received: float) -> Dict[str, Any]:
    module, store = _store()
    try:
        return store.note(body, received)
    except module.BotsReadError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "The read marks can't be saved right now")


async def _route(run: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return {"ok": True, **(await core._run_scoped(None, core._limited(_bots_read_limiter, None, run)))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("bots-read", exc, feature="Read Bot Chats")


@router.get("/bots/read")
async def get_bots_read(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "What the user has read")
    return await _route(read_bots_read)


@router.post("/bots/read")
async def post_bots_read(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "What the user has read")
    received = time.time()
    body = await core._read_json_body(request, BOTS_READ_MAX_BODY_BYTES)
    return await _route(lambda: save_bots_read(body, received))
