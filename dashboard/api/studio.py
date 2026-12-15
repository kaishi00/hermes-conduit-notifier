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

``/studio/films``: each film's copy on this host, so the phone follows a
film while its computer is off. The computer sends the film's record
(``PUT /studio/films/{film}``) and small previews (``PUT .../preview``) and
applies the inbox of what the person did on the phone (``GET .../inbox``,
``POST .../inbox/{entry}``, ``GET .../upload/{entry}``); ``/studio/next``
names its films with something waiting. The phone reads ``GET
/studio/films``, ``GET /studio/films/{film}`` and ``GET .../preview``, and
adds to the inbox (``POST .../act``, ``POST .../upload``, ``DELETE
.../inbox/{entry}``). A hosted Hermes keeps none: a film lives on the
person's own machines (Eric, 2026-12-14).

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

from . import core, workspace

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


def _films() -> Any:
    return _studio_store_class().FilmStore(core._calls_home())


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
        films = _films()
        return {"store": store, "films_store": films, "stamp": films.inbox_stamp(),
                "requests": store.claim(computer), "films": films.waiting_films(computer)}

    found = await _studio_route(response, first, "next")
    store, films_store, stamp = found.pop("store"), found.pop("films_store"), found.pop("stamp")
    requests, films = found["requests"], found["films"]
    remaining = max(0.0, min(STUDIO_WAIT_MAX_S, float(wait or 0)))
    # The store's folder was resolved in scope; sleeping holds no worker thread
    # and disk checks stay off the event loop.
    while not requests and not films and remaining > 0:
        await asyncio.sleep(STUDIO_POLL_S)
        remaining -= STUDIO_POLL_S
        if await asyncio.to_thread(store.has_waiting, computer):
            requests = await asyncio.to_thread(store.claim, computer)
        now = await asyncio.to_thread(films_store.inbox_stamp)
        if now != stamp:
            stamp = now
            films = await asyncio.to_thread(films_store.waiting_films, computer)
    return {"ok": True, "requests": requests, "films": films}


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
    # Refused before the call is claimed; _stream_into checks again for its other routes.
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="That file is too large for Studio", headers=NO_CACHE)
    path = await _studio_route(response, lambda: {"path": _claimed_blob(computer, id, "down", "fetch")}, "blob",
                               acquired=True)
    target = path["path"]
    partial = target.with_name(target.name + ".part")
    try:
        written = await _stream_into(request, partial, limit)
        await _off_loop(os.replace, partial, target)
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



# --- films: each film's copy on this host --------------------------------------

STUDIO_VIEW_BODY_BYTES = 4 * 1024 * 1024 + 64 * 1024
STUDIO_ACT_BODY_BYTES = 80 * 1024
STUDIO_SETTLE_BODY_BYTES = 4 * 1024
_HOSTED = "This Hermes is hosted, so Studio keeps films on your computer only"


def _films_here() -> None:
    """A hosted Hermes keeps no film: a film lives on the person's own
    machines (Eric, 2026-12-14). An install whose files policy can't be read
    is treated as hosted."""
    try:
        boundary = workspace._managed_boundary()
    except workspace._BoundaryUnknown:
        boundary = "unknown"
    if boundary is not None:
        raise HTTPException(status_code=403, detail=_HOSTED, headers=NO_CACHE)


def _studio_error(exc: Exception, route: str) -> HTTPException:
    if isinstance(exc, HTTPException):
        exc.headers = {**(exc.headers or {}), **NO_CACHE}
        return exc
    if isinstance(exc, core.TokenError):
        return HTTPException(status_code=exc.status, detail=str(exc), headers=NO_CACHE)
    error = getattr(_studio_store_module, "StudioError", None)
    if error is not None and isinstance(exc, error):
        return HTTPException(status_code=exc.status, detail=str(exc), headers=NO_CACHE)
    return core._unexpected(route, exc, feature="Conduit Studio")


async def _films_route(request: Request, response: Response, fn: Callable[[], Dict[str, Any]], route: str,
                       acquired: bool = False) -> Dict[str, Any]:
    _owner_only(request)
    _films_here()
    return await _studio_route(response, fn, route, acquired=acquired)


# How much of an upload is gathered before one write off the event loop.
_STREAM_WRITE_BYTES = 1 << 20


async def _off_loop(fn: Callable[..., Any], *args: Any, undo: Optional[Callable[[Any], Any]] = None) -> Any:
    """``fn(*args)`` on a worker thread. A cancel (an upload timing out)
    can't stop the worker, so this waits for it to finish before the cancel
    goes on, and ``undo`` takes back what it made (closes the file it
    opened, for the caller to remove): no file opens after its caller gave
    up, and no write runs on past its file's close."""
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            # The worker failed: read below, after any cancel it came under.
            pass
    if cancelled:
        failed = None if task.cancelled() else task.exception()
        if failed is not None:
            # The cancel wins, but a disk error under it is still worth a line.
            logger.warning("Studio disk step failed while its upload was cancelled: %r", failed)
        elif undo is not None and not task.cancelled():
            try:
                undo(task.result())
            except Exception as exc:  # never in place of the cancel
                logger.warning("Studio couldn't undo a cancelled disk step: %r", exc)
        raise asyncio.CancelledError
    return task.result()


async def _stream_into(request: Request, part: Any, limit: int, *, whole: bool = True) -> int:
    """The request's body into ``part``, refused past ``limit`` bytes; the
    caller removes ``part`` on failure. The disk work (open, each write of up
    to a megabyte, close) runs off the event loop, which serves every
    client's routes while a blob of up to a gigabyte comes in (#1567)."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="That file is too large for Studio", headers=NO_CACHE)
    written = 0
    pending = bytearray()
    file = await _off_loop(open, part, "wb", undo=lambda opened: opened.close())
    try:
        async for chunk in request.stream():
            written += len(chunk)
            if written > limit:
                raise HTTPException(status_code=413, detail="That file is too large for Studio", headers=NO_CACHE)
            pending += chunk
            if len(pending) >= _STREAM_WRITE_BYTES:
                batch, pending = bytes(pending), bytearray()
                await _off_loop(file.write, batch)
        if pending:
            await _off_loop(file.write, bytes(pending))
    finally:
        await _off_loop(file.close)
    # A sender that went away mid-body ends the stream quietly: a short file is never kept as whole.
    # Only a declared length can tell (a chunked body that stops reads as complete); ``whole=False``
    # leaves a short body's verdict to a caller with a better one, such as a move's listed size and
    # hash. A declared length past ``limit`` is refused before reading either way.
    if whole and declared and declared.isdigit() and written < int(declared):
        raise HTTPException(status_code=400, detail="That file didn't all arrive", headers=NO_CACHE)
    return written


def _unlink_quietly(path: Any) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# The film's computer.

@router.put("/studio/films/{film}")
async def put_studio_film(request: Request, response: Response, film: str, computer: str) -> Dict[str, Any]:
    """The film's record from the computer it lives on: ``{title, view}``."""
    _owner_only(request)
    _films_here()
    await core._scoped_acquire(_studio_limiter, None)
    body = await core._read_json_body(request, STUDIO_VIEW_BODY_BYTES)
    if not isinstance(body, dict) or not isinstance(body.get("view"), dict):
        raise HTTPException(status_code=400, detail="Send {title, view}", headers=NO_CACHE)
    return await _studio_route(response, lambda: _films().put_view(film, computer, body.get("title"), body["view"]),
                               "films", acquired=True)


@router.delete("/studio/films/{film}")
async def delete_studio_film(request: Request, response: Response, film: str, computer: str) -> Dict[str, Any]:
    """The film is gone from its computer: its copy here goes too."""
    return await _films_route(request, response, lambda: {"forgot": _films().forget(film, computer)}, "films")


@router.get("/studio/films/{film}/previews")
async def get_studio_film_previews(request: Request, response: Response, film: str,
                                   computer: str) -> Dict[str, Any]:
    def previews() -> Dict[str, Any]:
        store = _films()
        store._owned(_studio_store_class().clean_id(film, "film"), computer)
        return {"previews": store.previews(film)}

    return await _films_route(request, response, previews, "films")


@router.put("/studio/films/{film}/preview")
async def put_studio_film_preview(request: Request, response: Response, film: str, computer: str, f: str,
                                  mime: str = "") -> Dict[str, Any]:
    """A small copy the phone plays of the film's file ``f``."""
    _owner_only(request)
    _films_here()
    await core._scoped_acquire(_studio_limiter, None)
    found = await _studio_route(response, lambda: {"part": _films().preview_part(film, computer, f)}, "films",
                                acquired=True)
    part = found["part"]
    try:
        await _stream_into(request, part, _studio_store_class().MAX_PREVIEW_BYTES)
        return await _studio_route(response, lambda: {"preview": _films().commit_preview(film, computer, f, part,
                                                                                          mime)},
                                   "films", acquired=True)
    finally:
        _unlink_quietly(part)


@router.delete("/studio/films/{film}/preview")
async def delete_studio_film_preview(request: Request, response: Response, film: str, computer: str,
                                     f: str) -> Dict[str, Any]:
    return await _films_route(request, response, lambda: {"dropped": _films().drop_preview(film, computer, f)},
                              "films")


@router.get("/studio/films/{film}/inbox")
async def get_studio_film_inbox(request: Request, response: Response, film: str, computer: str) -> Dict[str, Any]:
    """What the person did on the phone, oldest first, for the computer to apply."""
    return await _films_route(request, response, lambda: {"entries": _films().entries(film, computer)}, "films")


@router.post("/studio/films/{film}/inbox/{entry}")
async def post_studio_film_inbox(request: Request, response: Response, film: str, entry: str,
                                 computer: str) -> Dict[str, Any]:
    """The computer applied an entry (``{ok: true}``) or couldn't (``{ok: false, why}``)."""
    _owner_only(request)
    _films_here()
    await core._scoped_acquire(_studio_limiter, None)
    body = await core._read_json_body(request, STUDIO_SETTLE_BODY_BYTES)
    if not isinstance(body, dict) or not isinstance(body.get("ok"), bool):
        raise HTTPException(status_code=400, detail="Send {ok, why}", headers=NO_CACHE)
    return await _studio_route(
        response, lambda: {"settled": _films().settle(film, computer, entry, body["ok"], body.get("why") or "")},
        "films", acquired=True)


@router.get("/studio/films/{film}/upload/{entry}")
async def get_studio_film_upload(request: Request, film: str, entry: str, computer: str) -> Any:
    """A file from the phone, for the computer the film lives on."""
    _owner_only(request)
    _films_here()
    await core._scoped_acquire(_studio_limiter, None)
    try:
        path = await core._run_scoped(None, lambda: _films().upload_path(film, computer, entry))
    except Exception as exc:
        raise _studio_error(exc, "films")
    if path is None:
        raise HTTPException(status_code=404, detail="No such Studio file", headers=NO_CACHE)
    return FileResponse(path, media_type="application/octet-stream", headers=NO_CACHE)


# The phone.

@router.get("/studio/films")
async def get_studio_films(request: Request, response: Response) -> Dict[str, Any]:
    """Every film kept here, newest first, with its computer and what waits for it."""
    return await _films_route(request, response, lambda: {"films": _films().films()}, "films")


@router.get("/studio/films/{film}")
async def get_studio_film(request: Request, response: Response, film: str) -> Dict[str, Any]:
    """The film's record as Studio shows it, its previews and its inbox."""
    def one() -> Dict[str, Any]:
        found = _films().film(film)
        if found is None:
            raise HTTPException(status_code=404, detail="No such film", headers=NO_CACHE)
        return {"film": found}

    return await _films_route(request, response, one, "films")


@router.get("/studio/films/{film}/preview")
async def get_studio_film_preview(request: Request, film: str, f: str) -> Any:
    """A small copy of the film's file ``f``; ranges for the phone's player."""
    _owner_only(request)
    _films_here()
    await core._scoped_acquire(_studio_limiter, None)
    try:
        found = await core._run_scoped(None, lambda: _films().preview_path(film, f))
    except Exception as exc:
        raise _studio_error(exc, "films")
    if found is None:
        raise HTTPException(status_code=404, detail="No such preview", headers=NO_CACHE)
    path, entry = found
    return FileResponse(path, media_type=entry.get("mime") or "application/octet-stream", headers=NO_CACHE)


@router.post("/studio/films/{film}/act")
async def post_studio_film_act(request: Request, response: Response, film: str) -> Dict[str, Any]:
    """Something the person did on the phone, ``{act, seen}``: waits in the
    inbox for the film's computer. ``seen`` is the record's ``updated`` the
    phone showed, so the computer can tell an act made on an older picture."""
    _owner_only(request)
    _films_here()
    await core._scoped_acquire(_studio_limiter, None)
    body = await core._read_json_body(request, STUDIO_ACT_BODY_BYTES)
    if not isinstance(body, dict) or not isinstance(body.get("act"), dict):
        raise HTTPException(status_code=400, detail="Send {act, seen}", headers=NO_CACHE)
    return await _studio_route(response, lambda: {"entry": _films().add_entry(film, body["act"],
                                                                            seen=body.get("seen"))},
                               "films", acquired=True)


@router.post("/studio/films/{film}/upload")
async def post_studio_film_upload(request: Request, response: Response, film: str, name: str,
                                  need: str = "") -> Dict[str, Any]:
    """A file from the phone for the film's Shelf, as the person's own (for
    the needed shot ``need``)."""
    _owner_only(request)
    _films_here()
    await core._scoped_acquire(_studio_limiter, None)
    found = await _studio_route(response, lambda: {"part": _films().upload_part(film)}, "films", acquired=True)
    part = found["part"]
    try:
        await _stream_into(request, part, _studio_store_class().MAX_BLOB_BYTES)
        return await _studio_route(response, lambda: {"entry": _films().add_upload(film, part, name, need)},
                                   "films", acquired=True)
    finally:
        _unlink_quietly(part)


@router.delete("/studio/films/{film}/inbox/{entry}")
async def delete_studio_film_inbox(request: Request, response: Response, film: str, entry: str) -> Dict[str, Any]:
    """The person took back something the computer hasn't applied yet."""
    return await _films_route(request, response, lambda: {"withdrawn": _films().withdraw(film, entry)}, "films")
