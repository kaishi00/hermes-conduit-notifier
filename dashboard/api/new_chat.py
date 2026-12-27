"""/new: tells Hermes' plugins that a chat was left for a new one.

Hermes runs the ``on_session_reset`` hook when its own clients and its
messaging channels start over with /new, and plugins act on it (one carries a
hand-off note into the new chat, hermes-conduit issue 5498). Conduit makes the
new chat itself, so Hermes never learned that it replaced another.

Hermes can also run the hook as a client closes the old chat
(``session.detach`` or ``session.close`` with ``reset_to_session_id``), but
that ends the chat and stops its background agents, and says nothing at all
while another device has it open. In Conduit the chat left behind stays as it
was, so this runs the hook alone, with the arguments Hermes gives it.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from concurrent.futures import Future
from typing import Any, Callable, Dict, Optional, Tuple

from fastapi import HTTPException, Request, Response

from . import chats, core, voice_calls, watch_jobs

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
MAX_BODY_BYTES = 4 * 1024
MAX_ID_CHARS = 256
# A slow plugin keeps running past this; the answer doesn't wait for it.
HOOK_WAIT_S = 10.0
# Hooks running at once. Past this a /new goes untold, so plugins that never return can't pile up threads.
MAX_HOOKS = 4
_hook_slots = threading.BoundedSemaphore(MAX_HOOKS)
_limiter = core._MintLimiter(60, 60.0, message="Too many new chats; try again shortly")


def _ids(body: Any) -> Tuple[str, str]:
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object")
    old, new = body.get("old_session_id"), body.get("new_session_id")
    for value in (old, new):
        if not isinstance(value, str) or not value or len(value) > MAX_ID_CHARS:
            raise core.TokenError(400, "old_session_id and new_session_id must name the two chats")
    if old == new:
        raise core.TokenError(400, "A chat can't replace itself")
    return old, new


def _authority_stored_id(authority: Any, session_id: str) -> str:
    """The id the chat's rows are under now (a compaction can move them),
    which is the one Hermes' tools and hooks are given."""
    try:
        find = getattr(sys.modules.get("gateway.session_viewer_close"), "_physical_target", None)
        if callable(find):
            return str(find(authority, session_id) or session_id)
        found = core._authority_agent(session_id)
        return str(getattr(found[1], "session_id", None) or session_id) if found else session_id
    except Exception:  # noqa: BLE001 — the id Conduit sent is right for all but a compacted chat
        core.logger.warning("conduit_push: couldn't look up the stored id of chat %s", session_id, exc_info=True)
        return session_id


def _on_authority(old: str, new: str) -> Optional[Tuple[Any, str, str, str]]:
    left, made = core._authority_session(old), core._authority_session(new)
    if left is None or made is None or left[1] is not made[1]:
        return None  # one isn't open here, or they are two profiles' chats
    authority = left[1]
    platform = getattr(getattr(getattr(left[2], "source", None), "platform", None), "value", None)
    return (core._authority_scope(authority), str(platform or "local"),
            _authority_stored_id(authority, old), _authority_stored_id(authority, new))


def _on_dashboard(old: str, new: str) -> Optional[Tuple[Any, str, str, str]]:
    server = watch_jobs._tui_session_api()
    sessions = getattr(server, "_sessions", None)
    left, made = (sessions.get(old), sessions.get(new)) if sessions is not None else (None, None)
    if not isinstance(left, dict) or not isinstance(made, dict) or left.get("profile_home") != made.get("profile_home"):
        return None

    def stored(session: dict, session_id: str) -> str:
        return str(getattr(session.get("agent"), "session_id", None) or session.get("session_key") or session_id)

    return (chats._predict_profile_scope(left), str(left.get("source") or "tui"), stored(left, old), stored(made, new))


def new_chat_hook(body: Any) -> Optional[Callable[[], None]]:
    """What runs the hook for the two chats, or None when they aren't both
    open here in one profile."""
    old, new = _ids(body)
    find = _on_authority if core._gateway_runner() is not None else _on_dashboard
    try:
        found = find(old, new)
    except Exception:  # noqa: BLE001 — best effort: Hermes keeping its chats another way mustn't fail each /new
        core.logger.warning("conduit_push: couldn't look up the chats /new swapped", exc_info=True)
        return None
    if found is None:
        return None
    scope, platform, old_id, new_id = found

    def run() -> None:
        with scope:
            voice_calls._fire_voice_hook("on_session_reset", session_id=new_id, reason="new_session",
                                         platform=platform, old_session_id=old_id, new_session_id=new_id)

    return run


def _start_hook(hook: Callable[[], None]) -> Optional["Future[None]"]:
    """Runs the hook on a daemon thread, not an executor's: that one is joined
    at exit, so a plugin that never returns would hold up a restart. None when
    MAX_HOOKS are still running."""
    if not _hook_slots.acquire(blocking=False):
        return None
    done: "Future[None]" = Future()
    done.set_running_or_notify_cancel()  # So giving up on the wait doesn't cancel it.

    def run() -> None:
        try:
            hook()
        except BaseException as exc:  # noqa: BLE001 — the route reports it
            done.set_exception(exc)
        else:
            done.set_result(None)
        finally:
            _hook_slots.release()

    try:
        threading.Thread(target=run, daemon=True, name="conduit-new-chat-hook").start()
    except BaseException:
        _hook_slots.release()
        raise
    return done


@router.post("/sessions/replaced")
@core.follows_chats
async def post_session_replaced(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """The user typed /new in ``old_session_id`` and Conduit made
    ``new_session_id`` for it. ``told``: Hermes' plugins were told, or are
    still being told past HOOK_WAIT_S."""
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        await core._scoped_acquire(_limiter, profile)
        body = await core._read_json_body(request, MAX_BODY_BYTES)
        hook = await asyncio.to_thread(new_chat_hook, body)
        if hook is None:
            return {"ok": True, "told": False}
        running = _start_hook(hook)
        if running is None:
            core.logger.warning("conduit_push: %d on_session_reset hooks are still running; this /new goes untold", MAX_HOOKS)
            return {"ok": True, "told": False}
        try:
            await asyncio.wait_for(asyncio.wrap_future(running), HOOK_WAIT_S)
        except asyncio.TimeoutError:
            core.logger.warning("conduit_push: a plugin's on_session_reset is taking over %ss; not waiting", HOOK_WAIT_S)
        except Exception:  # noqa: BLE001 — the new chat is made either way, and a retry would tell the others twice
            core.logger.warning("conduit_push: Hermes' on_session_reset hook failed", exc_info=True)
            return {"ok": True, "told": False}
        return {"ok": True, "told": True}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("session-replaced", exc, feature="New chat")
