"""Conduit Studio: Conduit for desktop runs a bot's ``conduit_studio`` calls
against a production on the user's computer (studio_tool.py).

The tool queues each call in the host's root home (studio_store.py), one
queue for every profile; Conduit asks ``GET /studio/next`` for work, holding
the request open until something arrives, runs it, and answers on
``POST /studio/result``. A publish's file is downloaded from
``GET /studio/blob`` and a fetch's uploaded to ``POST /studio/blob``, each
only while its call is the asking computer's. ``DELETE /studio/computer``:
Studio turned off there. ``POST /studio/note?profile=``: a note in that
profile's Bot Chat, no turn, saying where a film stands.

The queue holds every profile's calls, so these routes answer the
dashboard's owner only, never a ticket minted for one profile.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import threading
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response
from fastapi.responses import FileResponse

from . import core

logger = core.logger
router = core.router

STUDIO_WAIT_MAX_S = 25.0
STUDIO_POLL_S = 0.1
STUDIO_LIMIT = 600
STUDIO_WINDOW_S = 60.0
# An answer carries a few frames as JPEG.
STUDIO_RESULT_MAX_BYTES = 24 * 1024 * 1024
STUDIO_CHUNK_BYTES = 1024 * 1024

_studio_limiter = core._MintLimiter(STUDIO_LIMIT, STUDIO_WINDOW_S,
                                    message="Too many Studio requests; try again shortly")
_studio_store_module: Any = None
_studio_store_lock = threading.Lock()
NO_CACHE = {"Cache-Control": "no-store"}


def _studio_store_class() -> Any:
    """studio_store.py in the plugin's folder, loaded once."""
    global _studio_store_module
    with _studio_store_lock:
        if _studio_store_module is None:
            path = os.path.join(core._plugin_root(), "studio_store.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_studio_store", path)
            if spec is None or spec.loader is None:
                raise core.TokenError(501, "This plugin install is missing studio_store.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _studio_store_module = module
        return _studio_store_module


def _store() -> Any:
    return _studio_store_class().StudioStore(core._calls_home())


def _owner_only(request: Request) -> None:
    if core._native_ticket_home(request) is not None:
        raise HTTPException(status_code=403, detail="Conduit Studio answers the dashboard's owner only",
                            headers=NO_CACHE)


async def _studio_route(response: Response, fn: Callable[[], Dict[str, Any]], route: str,
                        acquired: bool = False) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        run = fn if acquired else core._limited(_studio_limiter, None, fn)
        return {"ok": True, **(await core._run_scoped(None, run))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_CACHE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_CACHE}
        raise
    except Exception as exc:
        error = getattr(_studio_store_module, "StudioError", None)
        if error is not None and isinstance(exc, error):
            raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_CACHE)
        raise core._unexpected(route, exc, feature="Conduit Studio")


@router.get("/studio/next")
async def get_studio_next(request: Request, response: Response, computer: str, name: str = "", platform: str = "",
                          wait: float = STUDIO_WAIT_MAX_S) -> Dict[str, Any]:
    """The calls waiting for this computer, from any profile's bot, waiting up
    to ``wait`` seconds for one. Each call also says Studio is open there."""
    _owner_only(request)

    def first() -> Dict[str, Any]:
        store = _store()
        store.note_computer(computer, name, platform)
        return {"store": store, "requests": store.claim(computer)}

    found = await _studio_route(response, first, "next")
    store, requests = found.pop("store"), found["requests"]
    remaining = max(0.0, min(STUDIO_WAIT_MAX_S, float(wait or 0)))
    # The store's folder was resolved in scope; sleeping holds no worker thread
    # and disk checks stay off the event loop.
    while not requests and remaining > 0:
        await asyncio.sleep(STUDIO_POLL_S)
        remaining -= STUDIO_POLL_S
        if await asyncio.to_thread(store.has_waiting, computer):
            requests = await asyncio.to_thread(store.claim, computer)
    return {"ok": True, "requests": requests}


@router.post("/studio/result")
async def post_studio_result(request: Request, response: Response) -> Dict[str, Any]:
    _owner_only(request)
    await core._scoped_acquire(_studio_limiter, None)
    body = await core._read_json_body(request, STUDIO_RESULT_MAX_BYTES)
    if not isinstance(body, dict) or not isinstance(body.get("result"), dict):
        raise HTTPException(status_code=400, detail="Send {computer, id, result}", headers=NO_CACHE)

    def answer() -> Dict[str, Any]:
        clean = _studio_store_class().clean_id
        return {"taken": _store().answer(body.get("id"), body["result"], computer=clean(body.get("computer"), "computer"))}

    return await _studio_route(response, answer, "result", acquired=True)


def _claimed_blob(computer: str, id: str, kind: str, tool: str) -> Any:
    clean = _studio_store_class().clean_id
    store = _store()
    claimed = store.claimed(clean(id, "request id"), clean(computer, "computer"))
    if claimed is None or claimed.get("tool") != tool:
        raise HTTPException(status_code=404, detail="No such Studio file", headers=NO_CACHE)
    return store.blob_path(id, kind)


@router.get("/studio/blob")
async def get_studio_blob(request: Request, computer: str, id: str) -> Any:
    """A publish's file, for the computer that took the call."""
    _owner_only(request)
    await core._scoped_acquire(_studio_limiter, None)
    try:
        path = await core._run_scoped(None, lambda: _claimed_blob(computer, id, "up", "publish"))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_CACHE)
    except HTTPException:
        raise
    except Exception as exc:
        error = getattr(_studio_store_module, "StudioError", None)
        if error is not None and isinstance(exc, error):
            raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_CACHE)
        raise core._unexpected("blob", exc, feature="Conduit Studio")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="No such Studio file", headers=NO_CACHE)
    return FileResponse(path, media_type="application/octet-stream", headers=NO_CACHE)


@router.post("/studio/blob")
async def post_studio_blob(request: Request, response: Response, computer: str, id: str) -> Dict[str, Any]:
    """A shelf file for a fetch, from the computer that took the call,
    written beside the call for the tool to move."""
    _owner_only(request)
    await core._scoped_acquire(_studio_limiter, None)
    limit = _studio_store_class().MAX_BLOB_BYTES
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="That file is too large for Studio", headers=NO_CACHE)
    path = await _studio_route(response, lambda: {"path": _claimed_blob(computer, id, "down", "fetch")}, "blob",
                               acquired=True)
    target = path["path"]
    partial = target.with_name(target.name + ".part")
    written = 0
    try:
        with open(partial, "wb") as file:
            async for chunk in request.stream():
                written += len(chunk)
                if written > limit:
                    raise HTTPException(status_code=413, detail="That file is too large for Studio",
                                        headers=NO_CACHE)
                file.write(chunk)
        os.replace(partial, target)
        clean = _studio_store_class().clean_id
        still = await _studio_route(
            response, lambda: {"live": _store().claimed(clean(id, "request id"), clean(computer, "computer")) is not None},
            "blob", acquired=True)
        if not still["live"]:
            try:
                os.unlink(target)  # the tool gave up on the call while the file came in
            except OSError:
                pass
            raise HTTPException(status_code=410, detail="That call is over", headers=NO_CACHE)
    finally:
        try:
            os.unlink(partial)
        except OSError:
            pass
    return {"ok": True, "bytes": written}


@router.delete("/studio/computer")
async def delete_studio_computer(request: Request, response: Response, computer: str) -> Dict[str, Any]:
    _owner_only(request)

    def forget() -> Dict[str, Any]:
        _store().forget_computer(computer)
        return {}

    return await _studio_route(response, forget, "computer")


# What Studio tells the person and the bot in the bot's Bot Chat: a note
# there, no turn (cron_bot_chat.bot_chat_note), once per key. Conduit for
# desktop writes one when film work moves to the bot's chat for the film and
# when the person approves a cut, so the Bot Chat says where a film stands.
STUDIO_NOTE_MAX_CHARS = 2000
STUDIO_NOTE_KEY_MAX = 160
STUDIO_NOTE_MAX_BYTES = 16 * 1024
_NOTE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]*")


@router.post("/studio/note")
async def post_studio_note(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    _owner_only(request)
    await core._scoped_acquire(_studio_limiter, None)
    body = await core._read_json_body(request, STUDIO_NOTE_MAX_BYTES)
    key = body.get("key") if isinstance(body, dict) else None
    text = body.get("text") if isinstance(body, dict) else None
    if (not isinstance(key, str) or len(key) > STUDIO_NOTE_KEY_MAX or not _NOTE_KEY.fullmatch(key)
            or not isinstance(text, str) or not text.strip() or len(text) > STUDIO_NOTE_MAX_CHARS):
        raise HTTPException(status_code=400, detail=f"Send {{key, text}}: key is letters, digits and :._- up to "
                            f"{STUDIO_NOTE_KEY_MAX}, text 1 to {STUDIO_NOTE_MAX_CHARS} characters", headers=NO_CACHE)

    def note() -> Dict[str, Any]:
        cron_bot_chat = core._plugin_package_module("cron_bot_chat")
        if not cron_bot_chat.bot_chat_note_supported():
            raise core.TokenError(501, "This Hermes can't write a note into a chat")
        error = cron_bot_chat.bot_chat_note(core._calls_home(), text.strip(), f"conduit-studio:{key}",
                                            {"conduit_studio_note": True})
        if error is not None:
            raise core.TokenError(409, f"The note wasn't written: {error}")
        return {}

    response.headers["Cache-Control"] = "no-store"
    try:
        return {"ok": True, **(await core._run_scoped(profile, note))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_CACHE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_CACHE}
        raise
    except Exception as exc:
        raise core._unexpected("note", exc, feature="Conduit Studio")
