"""Control from Hermes: Conduit for desktop runs a bot's actions on the user's
computer (the ``conduit_user_computer`` tool, pc_control_tool.py).

The tool queues each action in the profile's home (pc_control_store.py);
Conduit on the computer asks ``GET /pc/next`` for work, holding the request
open until something arrives, runs it, and answers on ``POST /pc/result``.
Plain HTTP, since a profile served by its own plugin host refuses WebSockets.
``POST /pc/stop`` is Stop, on the computer or the phone, and
``DELETE /pc/computer`` turns control off there. Conduit polls only the
profiles whose bots the user allowed on that computer.

A chat's first action asks the user on the computer and, as a confirm prompt
(present_store.ask_pc), on their phone. The computer reads the phone's copy on
``GET /pc/ask`` while its dialog is up and answers it on ``POST /pc/ask``; the
first answer counts. ``GET /pc/state`` tells the phone which chat is
controlling which computer, for its line with Stop.

Run on this computer (Hermes' own ``device.authorize``, which reaches only
the computer) asks the same way, the other way round: Conduit for desktop
keeps a copy for the phone on ``POST /pc/asks`` when its dialog opens, follows
and answers it on the same ``/pc/ask``, with Allow Once as ``scope`` "once",
and takes it back on ``DELETE /pc/ask`` when Hermes withdraws the ask
(notifier#1748: the phone and the computer are one user).
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core, notifications, self_update

logger = core.logger
router = core.router

PC_WAIT_MAX_S = 25.0
PC_POLL_S = 0.1
# One poll per allowed bot is always open, and each returns as soon as there
# is work: a bot's capture, click, capture runs a few a second.
PC_LIMIT = 600
PC_WINDOW_S = 60.0
# A screenshot of a 4K screen is under 2 MB; base64 adds a third.
PC_RESULT_MAX_BYTES = 12 * 1024 * 1024
PC_SMALL_MAX_BYTES = 4096
# Run on this computer's ask: its summary and up to 4,000 characters of what it runs.
PC_ASK_MAX_BYTES = 64 * 1024
# /pc/next says Stop was pressed when it was pressed this soon before the poll,
# so a Stop between two polls isn't missed.
PC_STOP_SEEN_S = 3.0

_pc_limiter = core._MintLimiter(PC_LIMIT, PC_WINDOW_S, message="Too many computer control requests; try again shortly")
_pc_store_module: Any = None
_pc_store_lock = threading.Lock()


def _pc_store_class() -> Any:
    """pc_control_store.py in the plugin's folder, loaded once."""
    global _pc_store_module
    with _pc_store_lock:
        if _pc_store_module is None:
            path = os.path.join(core._plugin_root(), "pc_control_store.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_pc_control_store", path)
            if spec is None or spec.loader is None:
                raise core.TokenError(501, "This plugin install is missing pc_control_store.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _pc_store_module = module
        return _pc_store_module


def _store() -> Any:
    return _pc_store_class().PcControlStore(core._calls_home())


async def _pc_route(profile: Optional[str], response: Response, fn: Callable[[], Dict[str, Any]],
                    route: str, acquired: bool = False) -> Dict[str, Any]:
    """``acquired``: the route already took its limiter slot, before reading its body."""
    response.headers["Cache-Control"] = "no-store"
    try:
        run = fn if acquired else core._limited(_pc_limiter, profile, fn)
        return {"ok": True, **(await core._run_scoped(profile, run))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        error = getattr(_pc_store_module, "PcControlError", None)
        if error is not None and isinstance(exc, error):
            raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
        raise core._unexpected(route, exc, feature="Control from Hermes")


@router.get("/pc/next")
async def get_pc_next(response: Response, computer: str, name: str = "", platform: str = "",
                      wait: float = PC_WAIT_MAX_S, can: str = "", profile: Optional[str] = None) -> Dict[str, Any]:
    """The actions waiting for this computer, waiting up to ``wait`` seconds
    for one. Each call also says the computer is online, under ``name``, and
    what it can do (``can``: "point" from the Conduit with Show me where)."""
    def first() -> Dict[str, Any]:
        store = _store()
        store.note_computer(computer, name, platform, can)
        # The poll's own word on what it can run, not the computer's last one (notifier#1752 review).
        features = _pc_store_class().features_of(can)
        return {"store": store, "features": features, "requests": store.claim(computer, features)}

    started = time.time()
    found = await _pc_route(profile, response, first, "next")
    store, features, requests = found.pop("store"), found.pop("features"), found["requests"]
    remaining = max(0.0, min(PC_WAIT_MAX_S, float(wait or 0)))

    def stopped() -> bool:
        # Stop pressed elsewhere (the phone) while this poll was open, or just before it.
        return store.stopped_at(computer) >= started - PC_STOP_SEEN_S

    # The store's home was resolved inside the profile's scope; sleeping holds
    # no worker thread and disk checks stay off the event loop.
    ticks = 0
    while not requests and remaining > 0:
        await asyncio.sleep(PC_POLL_S)
        remaining -= PC_POLL_S
        ticks += 1
        if await asyncio.to_thread(store.has_waiting, computer):
            requests = await asyncio.to_thread(store.claim, computer, features)
        elif ticks % 10 == 0 and await asyncio.to_thread(stopped):
            break
    return {"ok": True, "requests": requests, "stopped": await asyncio.to_thread(stopped)}


@router.post("/pc/result")
async def post_pc_result(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    # The scope and a limiter slot come before the body: a refused caller costs no 12 MB read.
    await core._scoped_acquire(_pc_limiter, profile)
    body = await core._read_json_body(request, PC_RESULT_MAX_BYTES)
    if not isinstance(body, dict) or not isinstance(body.get("result"), dict):
        raise HTTPException(status_code=400, detail="Send {computer, id, result}")

    def answer() -> Dict[str, Any]:
        return {"taken": _store().answer(body.get("id"), body["result"],
                                         computer=_pc_store_class().clean_id(body.get("computer"), "computer"))}

    return await _pc_route(profile, response, answer, "result", acquired=True)


@router.post("/pc/stop")
async def post_pc_stop(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    await core._scoped_acquire(_pc_limiter, profile)
    body = await core._read_json_body(request, PC_SMALL_MAX_BYTES)
    computer = body.get("computer") if isinstance(body, dict) else None
    return await _pc_route(profile, response, lambda: {"stopped": _store().stop(computer)}, "stop", acquired=True)


@router.delete("/pc/computer")
async def delete_pc_computer(response: Response, computer: str, profile: Optional[str] = None) -> Dict[str, Any]:
    def forget() -> Dict[str, Any]:
        _store().forget_computer(computer)
        return {}

    return await _pc_route(profile, response, forget, "computer")


def _present() -> Any:
    return notifications._present_store().PresentStore(core._calls_home())


def _ask_status(status: str) -> str:
    return {"confirmed": "allowed", "declined": "denied"}.get(status, status if status in ("waiting", "gone")
                                                             else "closed")


@router.get("/pc/ask")
async def get_pc_ask(response: Response, computer: str, id: str, profile: Optional[str] = None) -> Dict[str, Any]:
    """The phone's copy of a computer's ask: ``waiting``, ``allowed``,
    ``denied``, ``closed`` (it ran out or was taken back) or ``gone``."""
    def read() -> Dict[str, Any]:
        clean = _pc_store_class().clean_id
        computer_id, prompt_id = clean(computer, "computer"), clean(id, "ask id")
        found = _present().pc_ask(prompt_id)
        if found is None or found["pc"]["computer"] != computer_id:
            return {"status": "gone"}
        return {"status": _ask_status(found["status"]), **({"scope": found["scope"]} if found.get("scope") else {})}

    return await _pc_route(profile, response, read, "ask")


@router.post("/pc/ask")
async def post_pc_ask(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """The computer's own answer to its ask: the first answer counts, so the
    answer that stands comes back (the phone may have answered first)."""
    await core._scoped_acquire(_pc_limiter, profile)
    body = await core._read_json_body(request, PC_SMALL_MAX_BYTES)
    if not isinstance(body, dict) or body.get("answer") not in ("allowed", "denied") \
            or body.get("scope", "chat") not in ("once", "chat"):
        raise HTTPException(status_code=400, detail="Send {computer, id, answer: allowed or denied, scope?: once}")

    def settle() -> Dict[str, Any]:
        clean = _pc_store_class().clean_id
        computer_id, prompt_id = clean(body.get("computer"), "computer"), clean(body.get("id"), "ask id")
        present = _present()
        status = present.settle_pc(prompt_id, body["answer"] == "allowed", computer=computer_id,
                                   once=body.get("scope") == "once")
        found = present.pc_ask(prompt_id) if status == "confirmed" else None
        return {"status": _ask_status(status), **({"scope": found["scope"]} if found and found.get("scope") else {})}

    return await _pc_route(profile, response, settle, "ask", acquired=True)


RUN_SUMMARY_MAX = 300


def _run_preview(summary: str, detail: str, chat: str) -> str:
    """What the phone shows under Run on this computer's ask: the chat, what the bot asks to do and, when it says
    more, what it runs or writes, as written (every Markdown mark escaped), within the prompt's 2,000 characters."""
    lines = [f"Chat: {chat}"] if chat else []
    if summary:
        lines.append(summary if len(summary) <= RUN_SUMMARY_MAX else summary[:RUN_SUMMARY_MAX - 1] + "…")
    if detail and detail != summary:
        room = 1990 - sum(len(line) + 2 for line in lines)
        shown = ""
        for char in detail:
            piece = "\\" + char if char in _MARKS else char
            if len(shown) + len(piece) > room - 1:
                shown += "…"
                break
            shown += piece
        if room > 40:
            lines.append(shown)
    return "\n\n".join(lines)


# Escaped in what the bot runs, so a command's `*`, `_` or backticks show as typed, not as Markdown.
_MARKS = frozenset("\\`*_{}[]()#+-.!|~<>&")


@router.post("/pc/asks")
async def post_pc_asks(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """Run on this computer's ask, kept for the phone while the computer's dialog is up: ``{computer, name,
    request, bot, session, call, summary, detail}``. Its id, or "" when no Conduit that answers these
    exchanges here (the computer still asks); a 400 when there is nothing to show. The phone hears it at once."""
    await core._scoped_acquire(_pc_limiter, profile)
    body = await core._read_json_body(request, PC_ASK_MAX_BYTES)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Send {computer, request, name, bot, session, summary}")

    def text(key: str, limit: int) -> str:
        value = body.get(key)
        return " ".join(value.split())[:limit] if isinstance(value, str) else ""

    def keep() -> Dict[str, Any]:
        clean = _pc_store_class().clean_id
        computer = clean(body.get("computer"), "computer")
        name, bot = text("name", 80) or "this computer", text("bot", 80) or "Hermes"
        detail = body.get("detail") if isinstance(body.get("detail"), str) else ""
        title = f"Allow {bot[:30]} to work on {name[:30]}?"
        session = body.get("session") if isinstance(body.get("session"), str) else ""
        try:
            chat = core._plugin_package_module("session_titles").title(session) if session else ""
        except Exception:  # noqa: BLE001 — the ask goes without its chat's name
            chat = ""
        preview = _run_preview(text("summary", 2000), detail.strip()[:4000], chat[:120])
        module = notifications._present_store()
        try:
            prompt = module.PresentStore(core._calls_home()).ask_run(
                title, preview, session_id=session or None,
                pc={"computer": computer, "request": body.get("request"), "name": name, "bot": text("bot", 80),
                    "call": body.get("call")})
        except module.PresentError as exc:
            # A body with nothing to show is the caller's to fix; anything else means no phone takes it now.
            if exc.code in ("invalid", "no_preview", "no_title"):
                raise core.TokenError(400, str(exc))
            return {"id": ""}
        _wake_phone(prompt["id"], str(prompt.get("title") or title),
                    text("summary", 200) or " ".join(detail.split())[:200] or chat[:120])
        return {"id": prompt["id"]}

    return await _pc_route(profile, response, keep, "asks", acquired=True)


def _wake_phone(prompt_id: str, title: str, body: str) -> None:
    """The ask's notification, so the phone hears it now rather than at its next exchange. Never fails the ask."""
    try:
        client = self_update._plugin_client()
        events = core._plugin_package_module("events")
        titles = core._plugin_package_module("session_titles")
        client.enqueue(events.push_event("phone.changes", identifier=f"present:{prompt_id}",
                                         profile=titles.current_profile("default"), profile_name=titles.bot_name(),
                                         title=title, body=body, mode="alert"))
    except Exception:  # noqa: BLE001 — a phone that misses it picks it up at its next exchange
        logger.warning("conduit_push: could not wake the phone for Run on this computer's ask", exc_info=True)


@router.delete("/pc/ask")
async def delete_pc_ask(response: Response, computer: str, id: str, profile: Optional[str] = None) -> Dict[str, Any]:
    """Hermes withdrew Run on this computer's ask (answered, timed out, the turn stopped): it leaves the phone."""
    def withdraw() -> Dict[str, Any]:
        clean = _pc_store_class().clean_id
        computer_id, prompt_id = clean(computer, "computer"), clean(id, "ask id")
        present = _present()
        found = present.pc_ask(prompt_id)
        if found is None or found["pc"]["computer"] != computer_id:
            return {"status": "gone"}
        return {"status": _ask_status(present.withdraw_pc(prompt_id))}

    return await _pc_route(profile, response, withdraw, "ask")


@router.get("/pc/state")
async def get_pc_state(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """Which chat is controlling which computer now, for the phone's line
    with Stop (``POST /pc/stop``): each computer's id and name, the chat's
    session and title, and when it last acted."""
    return await _pc_route(profile, response, lambda: {"controlling": _store().controlling()}, "state")
