"""Guests: the owner's family and friends who reach the owner's bots through
the guest lane without a Hermes of their own (guest access, stage 2).

The routes are the owner's, for Conduit on the iPhone and the desktop:
invites, the guest list with each guest's usage and Always allows, changing
a guest, revoking one or removing one of their devices, and which Shared
chats a guest started. The guest loop (guest_loop.py) runs in the process
serving the dashboard: it starts when this module loads there, and from any
guest route, as Linked Rooms' loop does.

Every refusal carries a ``code`` (``unknown_bot``, ``unknown_guest``,
``unknown_device``, ``invalid``…). Nothing a route answers carries a secret
or a token, except the invite's own URL the owner asked for, and nothing is
logged but codes.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse

from . import core

logger = core.logger
router = core.router

NO_STORE = {"Cache-Control": "no-store"}
GUESTS_LIMIT = 60
GUESTS_WINDOW_S = 60.0
GUESTS_MAX_BODY_BYTES = 8 * 1024
# An invite, a revoke and removing a device wait on the rooms mailbox (up to
# 15 s a call), and a revoke on the guest's turns closing (up to 15 s more).
# They get a small pool of their own, as Linked Rooms' calls do.
GUESTS_WORKERS = 4
GUESTS_TIMEOUT_S = 50.0
MAX_CHAT_IDS = 200
MAX_CHAT_ID = 128
# A records or mailbox refusal's code, as an HTTP status.
_STATUS = {"invalid": 400, "unknown_bot": 400, "unknown_guest": 404, "unknown_device": 404, "revoked": 409,
           "too_many_invites": 409, "too_many_guests": 409, "bot_not_ready": 409, "unreadable": 503, "mailbox_unavailable": 502,
           "run_still_going": 503, "stale_bot": 409, "grant_changed": 409, "unavailable": 503}
_PATCH_FIELDS = {"name", "mode", "bots", "cap_per_day", "commands", "grant_revision"}

_guests_limiter = core._MintLimiter(GUESTS_LIMIT, GUESTS_WINDOW_S, message="Too many guest requests; try again shortly")
_guests_executor = ThreadPoolExecutor(max_workers=GUESTS_WORKERS, thread_name_prefix="conduit-guests")


class _Refused(Exception):
    def __init__(self, code: str, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status or _STATUS.get(code, 400)


def _module(name: str) -> Any:
    return core._plugin_package_module(name)


def _root() -> Path:
    return _module("room_identity").root_home(core._calls_home())


LOST_TURNS_TIMEOUT_S = 20.0


def _settle_on_gateway(chat: str, bot: str, guests: list) -> bool:
    """Gives up guests' lost turns in a chat through the gateway that holds
    it: a standalone dashboard's lane has no chats of its own. As the
    dashboard's owner, the way its forwarded routes go. False when no gateway
    answered (none is started for this)."""
    try:
        origin, ticket = core._chats_gateway_ticket(core._chats_gateway_home(), start=False)
        key = core._forward_key(True) if origin else None
        if not origin or not key:
            return False
        status, _, content = core._chats_gateway_call(
            f"{origin}/api/plugins/{core.PLUGIN_NAME}/guests/lost-turns", "POST",
            json.dumps({"chat": chat, "bot": bot, "guests": guests}).encode(),
            {"content-type": "application/json", "x-hermes-gateway-ticket": ticket, core.FORWARD_KEY_HEADER: key},
            LOST_TURNS_TIMEOUT_S)
        return status == 200 and json.loads(content).get("settled") is True
    except Exception as exc:  # noqa: BLE001 - the lane tries again
        logger.info("Conduit: a guest's lost turn couldn't be settled on the gateway (%s)", type(exc).__name__)
        return False


class _OnGateway:
    """The guest lane's gateway half (guest_desk), asked from a standalone
    dashboard as its owner, the way its forwarded routes go."""

    def _target(self) -> tuple:
        desk = _module("guest_desk")
        try:
            origin, ticket = core._chats_gateway_ticket(core._chats_gateway_home(), start=False)
            key = core._forward_key(True) if origin else None
        except Exception as exc:  # noqa: BLE001 - nothing was sent
            raise desk.NotReached(type(exc).__name__) from None
        if not origin or not key:
            raise desk.NotReached("no gateway")
        return (f"{origin}/api/plugins/{core.PLUGIN_NAME}/guests/turns/",
                {"content-type": "application/json", "x-hermes-gateway-ticket": ticket, core.FORWARD_KEY_HEADER: key})

    def run(self, spec: dict, sink: Callable[[str, dict], Any]) -> Optional[str]:
        desk, turns = _module("guest_desk"), _module("guest_turns")
        url, headers = self._target()
        request = urllib.request.Request(url + "run", data=json.dumps(spec).encode(), method="POST", headers=headers)
        try:
            answer = core._chats_gateway_opener.open(request, timeout=turns.FRAME_TIMEOUT_S)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (404, 405):  # a gateway whose plugin is older: it has no such route
                raise desk.NotReached(str(exc.code)) from None
            # It answered, and said no: that turn mustn't be sent another way.
            logger.info("Conduit: the gateway refused a guest's turn (%s)", exc.code)
            return "turn_failed"
        except ConnectionRefusedError as exc:
            raise desk.NotReached("refused") from exc
        except OSError as exc:
            if isinstance(getattr(exc, "reason", None), ConnectionRefusedError):
                raise desk.NotReached("refused") from None
            return "stream_lost"  # it may have been taken
        with answer:
            while True:
                try:
                    line = answer.readline()
                except (OSError, http.client.HTTPException):
                    return "stream_lost"
                if not line.endswith(b"\n"):
                    return "stream_lost"
                if not line.strip():
                    continue  # a keepalive
                try:
                    said = json.loads(line)
                    if "end" in said:
                        return said["end"]
                    sink(said["event"], said["data"])
                except turns.GuestTurnError as exc:
                    return exc.code  # the lane let it go: closing this stream ends the turn there
                except (ValueError, KeyError, TypeError):
                    return "stream_lost"

    def _ask(self, what: str, body: dict) -> dict:
        desk, turns = _module("guest_desk"), _module("guest_turns")
        try:
            url, headers = self._target()
            status, _, content = core._chats_gateway_call(url + what, "POST", json.dumps(body).encode(), headers,
                                                          LOST_TURNS_TIMEOUT_S)
        except (desk.NotReached, OSError, http.client.HTTPException) as exc:
            logger.info("Conduit: the gateway wasn't reached for a guest's turn (%s)", type(exc).__name__)
            raise turns.GuestTurnError("api_server_off", "the gateway didn't answer") from None
        try:
            answer = json.loads(content) if status == 200 else None
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise turns.GuestTurnError("approval_failed", f"the gateway answered {status}")
        return answer

    def answer(self, turn_id: str, request_id: str, choice: str) -> bool:
        return self._ask("answer", {"turn": turn_id, "request": request_id, "choice": choice}).get("taken") is True

    def stop(self, profile: str, turn_id: str, run_id: str) -> bool:
        return self._ask("stop", {"turn": turn_id, "bot": profile, "run": run_id}).get("stopped") is True


def _start_guest_loop() -> None:
    """Starts this process's guest loop when it serves the dashboard."""
    if "hermes_cli.web_server" not in sys.modules:
        return  # not the dashboard (tests, a plugin host process): a guest route starts it
    try:
        root = _root()
        loops = _module("guest_loop")
        loops.settle_on_gateway = _settle_on_gateway
        _module("guest_desk").remote = _OnGateway()
        loops.start(root, root)
    except Exception:  # noqa: BLE001 - the guests only, never the routes
        logger.warning("Conduit plugin: couldn't start the guest lane's loop; a guest route tries again",
                       exc_info=True)


def _loop() -> Any:
    """The loop the routes act through: this process's own (started) in the
    dashboard, so a revoke stops the turns where they run; elsewhere one that
    only does the work."""
    _start_guest_loop()
    return _module("guest_handlers")._loop_for(_root(), None)


def _refusal(exc: _Refused) -> JSONResponse:
    """``code`` at the top, as the plugin's other routes answer, and in
    ``detail`` too, which is what Conduit's dashboard bridge passes on: the
    app's guest screens word each code themselves."""
    return JSONResponse({"detail": {"code": exc.code, "message": str(exc)}, "code": exc.code},
                        status_code=exc.status, headers=NO_STORE)


async def _route(request: Request, action: Callable[[Any], Any], route: str, *, mailbox: bool = False) -> Any:
    """Runs ``action(loop)`` off the event loop, behind the limit. A records
    refusal answers with its code; a mailbox that didn't answer, 502."""
    core._owner_only(request, "Guest access")
    records = _module("guest_records")
    # Network failures are OSErrors too (URLError, timeouts, resets): the mailbox's, unlike a local file's.
    mailbox_errors = (_module("room_mailbox").MailboxError, _module("guest_lane").GuestLaneError,
                      urllib.error.URLError, TimeoutError, ConnectionError)
    ledger_errors = (sqlite3.Error, _module("guest_ledger").LedgerReadError)

    def run() -> Any:
        try:
            return action(_loop())
        except records.GuestRecordError as exc:
            raise _Refused(exc.code, exc.message) from None
        except ledger_errors as exc:
            logger.warning("Guest ledger unavailable for a %s (%s)", route, type(exc).__name__)
            raise _Refused("unavailable", "The guests' turn ledger can't be read right now; try again shortly",
                           503) from None
        except mailbox_errors as exc:
            logger.info("A guest %s's mailbox call failed (%s)", route, getattr(exc, "code", type(exc).__name__))
            raise _Refused("mailbox_unavailable", "The rooms mailbox didn't answer; try again in a minute") from None
        except OSError as exc:
            # A local file (records, ledger, requests): not the mailbox, which has its own errors above.
            logger.warning("Guest %s couldn't use its local files (%s)", route, type(exc).__name__)
            raise _Refused("storage_unavailable", "The guests' files on this host can't be read or written",
                           500) from None

    try:
        await core._run_scoped(None, lambda: _guests_limiter.acquire(core._limiter_key(None)))
        if mailbox:
            return await asyncio.wait_for(core._run_scoped(None, run, _guests_executor), timeout=GUESTS_TIMEOUT_S)
        return await core._run_scoped(None, run)
    except _Refused as exc:
        return _refusal(exc)
    except asyncio.TimeoutError:
        logger.warning("A guest %s for Conduit timed out after %ss", route, GUESTS_TIMEOUT_S)
        return _refusal(_Refused("timed_out", "It's taking longer than it should; it finishes on its own, so look "
                                              "at the guests again in a minute", 504))
    except core.TokenError as exc:
        return _refusal(_Refused(exc.code or "refused", str(exc), exc.status))
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected(route, exc, feature="Guests")


def _object(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise _Refused("invalid", "Expected a JSON object")
    return body


def _text(value: Any, field: str, *, optional: bool = False) -> Optional[str]:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise _Refused("invalid", f"{field} is text")
    return value


def _revision(fields: dict) -> Optional[str]:
    if "grant_revision" not in fields:
        return None  # clients predating grant revisions
    value = fields["grant_revision"]
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise _Refused("invalid", "grant_revision must be the current guest's revision")
    return value


def _bots(value: Any) -> tuple:
    if not isinstance(value, list) or not value or not all(isinstance(bot, str) for bot in value):
        raise _Refused("invalid", "bots is a list of the bots' profile names")
    return tuple(value)


def _id(value: str, field: str = "guest") -> str:
    # A device's id is its envelope link id (room_envelope.LINK_ID), longer than a guest's.
    pattern = _module("room_envelope").LINK_ID if field == "device" else _module("guest_records").ID
    if not pattern.fullmatch(value):
        raise _Refused("invalid", f"That isn't a {field} id")
    return value


async def _checked(build: Callable[[], Any]) -> Any:
    """``build()``'s checks before the route runs: a refusal answers here."""
    try:
        return build()
    except _Refused as exc:
        return _refusal(exc)


def _guest(loop: Any, guest_id: str) -> Any:
    guest = loop.records.get(guest_id)
    if guest is None:
        raise _Refused("unknown_guest", "That guest isn't here")
    return guest


# --- Routes ----------------------------------------------------------------------


@router.post("/guests/invites")
async def post_guest_invite(request: Request, response: Response) -> Any:
    """A one-time invite for a new guest, or another device of ``guest_id``'s:
    ``{url, link, invite: {id, name, bots, mode, expires_at}}``. ``url`` is the
    ``conduit://guest#`` form older apps read; ``link`` is the same invite as
    ``https://hermesconduit.app/join#…``, tappable anywhere, which current apps
    show and put in the QR code. Either is good for one join within 24 hours.
    ``owner`` is who the guest sees it's from (``Your host`` when left out)."""
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, GUESTS_MAX_BODY_BYTES)

    def build() -> tuple:
        fields = _object(body)
        guest_id = _text(fields.get("guest_id"), "guest_id", optional=True)
        if "grant_revision" in fields and guest_id is None:
            raise _Refused("invalid", "Only an existing guest has a grant_revision")
        return (_text(fields.get("name"), "name"), fields.get("mode"), _bots(fields.get("bots")), _revision(fields),
                guest_id if guest_id is None else _id(guest_id), _text(fields.get("owner"), "owner", optional=True))

    checked = await _checked(build)
    if isinstance(checked, JSONResponse):
        return checked
    name, mode, bots, revision, guest_id, owner = checked
    handlers = _module("guest_handlers")
    return await _route(request, lambda loop: handlers.invite_link(loop.root, name, mode, bots, guest_id=guest_id,
                                                          owner=owner, grant_revision=revision, loop=loop), "invite", mailbox=True)


@router.get("/guests")
async def get_guests(request: Request, response: Response) -> Any:
    """Every guest with their devices, usage today and this month (turns, and
    tokens where Hermes reported them), Always allows and whether they're
    revoked (a revoke still finishing), ``private_sessions``: the Private
    guest chats the owner's chat lists leave out, and ``shared_sessions``:
    who started each Shared chat a guest did."""
    response.headers["Cache-Control"] = "no-store"
    handlers = _module("guest_handlers")
    return await _route(request, lambda loop: handlers.owner_view(loop.records, loop.ledger), "list")


@router.get("/guests/chat-authors")
async def get_guest_chat_authors(request: Request, response: Response, ids: str = "") -> Any:
    """``{chat id: {guest, name}}`` for the Shared chats among ``ids`` (comma
    separated) that a guest started, so the owner's chat shows who."""
    response.headers["Cache-Control"] = "no-store"

    def build() -> list:
        chat_ids = [part.strip() for part in ids.split(",") if part.strip()]
        if not chat_ids or len(chat_ids) > MAX_CHAT_IDS or any(len(c) > MAX_CHAT_ID for c in chat_ids):
            raise _Refused("invalid", f"ids is 1 to {MAX_CHAT_IDS} chat ids, comma separated")
        return chat_ids

    checked = await _checked(build)
    if isinstance(checked, JSONResponse):
        return checked
    handlers = _module("guest_handlers")
    return await _route(request, lambda loop: handlers.chat_authors(loop.records, loop.ledger, checked), "chat-authors")


@router.patch("/guests/{guest_id}")
async def patch_guest(guest_id: str, request: Request, response: Response) -> Any:
    """Changes a guest's ``name``, ``mode`` (their new chats only), ``bots``
    ``cap_per_day`` (turns a day; null for no cap) or ``commands`` (whether
    their turns may run commands, code and scheduled jobs on this host; off
    unless turned on). A field left out stays. Send the current ``grant_revision``
    with ``bots`` to refuse a stale edit rather than overwrite a newer grant."""
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, GUESTS_MAX_BODY_BYTES)

    def build() -> dict:
        _id(guest_id)
        fields = _object(body)
        if not fields or set(fields) - _PATCH_FIELDS:
            raise _Refused("invalid", "Change name, mode, bots (with optional grant_revision), cap_per_day or commands")
        changes: dict = {}
        if "grant_revision" in fields:
            if "bots" not in fields:
                raise _Refused("invalid", "Only a bots change takes a grant_revision")
            changes["grant_revision"] = _revision(fields)
        if "name" in fields:
            changes["name"] = _text(fields["name"], "name")
        if "mode" in fields:
            changes["mode"] = _text(fields["mode"], "mode")
        if "bots" in fields:
            changes["bots"] = _bots(fields["bots"])
        if "cap_per_day" in fields:
            changes["cap_per_day"] = fields["cap_per_day"]
        if "commands" in fields:
            if not isinstance(fields["commands"], bool):
                raise _Refused("invalid", "commands is true or false")
            changes["commands"] = fields["commands"]
        return changes

    checked = await _checked(build)
    if isinstance(checked, JSONResponse):
        return checked
    handlers = _module("guest_handlers")

    def change(loop: Any) -> dict:
        # A bot newly given must serve guests; one the guest already has stays as it is.
        # Checked under the records' lock, against the bots this change replaces.
        def vet_additions(had: tuple, given: tuple) -> None:
            added = [bot for bot in given if bot not in had]
            if added:
                handlers.refuse_unready(loop.home, added)
                # A previously removed bot may now be a different profile. Its
                # old Always approvals must not silently accompany a new grant.
                for bot in added:
                    for row in loop.ledger.allowed(guest_id, bot):
                        loop.ledger.disallow(guest_id, bot, row["pattern"])

        guest = loop.records.update(guest_id, **checked, vet_bots=vet_additions)
        return {"ok": True, "guest": handlers.guest_row(guest, loop.ledger)}

    return await _route(request, change, "change")


@router.delete("/guests/{guest_id}/allowed")
async def delete_guest_allowed(guest_id: str, request: Request, response: Response, bot: str = "",
                               pattern: str = "") -> Any:
    """Clears one of a guest's Always allows on one bot: the next such
    approval asks them again."""
    response.headers["Cache-Control"] = "no-store"

    def build() -> None:
        _id(guest_id)
        if not bot or not pattern:
            raise _Refused("invalid", "Name the bot and the pattern")

    checked = await _checked(build)
    if isinstance(checked, JSONResponse):
        return checked
    handlers = _module("guest_handlers")

    def clear(loop: Any) -> dict:
        _guest(loop, guest_id)
        loop.ledger.disallow(guest_id, bot, pattern)
        return {"ok": True, "guest": handlers.guest_row(_guest(loop, guest_id), loop.ledger)}

    return await _route(request, clear, "allowed")


@router.delete("/guests/{guest_id}")
async def delete_guest(guest_id: str, request: Request, response: Response, delete_chats: str = "0") -> Any:
    """Revokes a guest on every device at once: their running turns stop,
    each device is told, and they're forgotten. ``delete_chats=1`` also
    deletes their Private chats; otherwise those stay, still Private. A
    revoke that can't finish leaves the guest revoked (they can't send), and
    revoking again, or the next start of the dashboard, finishes it."""
    response.headers["Cache-Control"] = "no-store"

    def build() -> bool:
        _id(guest_id)
        if delete_chats not in ("0", "1"):
            raise _Refused("invalid", "delete_chats is 0 or 1")
        return delete_chats == "1"

    checked = await _checked(build)
    if isinstance(checked, JSONResponse):
        return checked
    handlers = _module("guest_handlers")

    def revoke(loop: Any) -> dict:
        _guest(loop, guest_id)
        handlers.revoke(loop.root, guest_id, delete_chats=checked, loop=loop)
        return {"ok": True}

    return await _route(request, revoke, "revoke", mailbox=True)


@router.delete("/guests/{guest_id}/devices/{device_id}")
async def delete_guest_device(guest_id: str, device_id: str, request: Request, response: Response) -> Any:
    """Ends one of a guest's devices; the guest and their other devices
    stay. Only the running replies it asked for stop: one another device
    asked for goes on, but only while this process runs it (just after a
    restart those can stop too)."""
    response.headers["Cache-Control"] = "no-store"

    def build() -> None:
        _id(guest_id)
        _id(device_id, "device")

    checked = await _checked(build)
    if isinstance(checked, JSONResponse):
        return checked
    handlers = _module("guest_handlers")

    def remove(loop: Any) -> dict:
        _guest(loop, guest_id)
        handlers.remove_device(loop.root, guest_id, device_id, loop=loop)
        return {"ok": True}

    return await _route(request, remove, "device", mailbox=True)


@router.post("/guests/lost-turns")
async def post_guest_lost_turns(request: Request, response: Response) -> Any:
    """Gives up what a gateway restart cut off of these guests' messages in a
    chat, asked by a lane in another process (``_settle_on_gateway``). Which
    those are is read here, so nothing else in the chat can be named."""
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "Guest access")
    body = await core._read_json_body(request, GUESTS_MAX_BODY_BYTES)

    def build() -> tuple:
        fields = _object(body)
        chat, bot, guests = _text(fields.get("chat"), "chat"), _text(fields.get("bot"), "bot"), fields.get("guests")
        if not chat or len(chat) > 256 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", bot or "") \
                or not isinstance(guests, list) \
                or not all(isinstance(guest, str) and guest for guest in guests):
            raise _Refused("invalid", "chat, bot and guests are needed")
        return chat, bot, guests

    checked = await _checked(build)
    if isinstance(checked, JSONResponse):
        return checked
    chat, bot, guests = checked

    def settle() -> dict:
        try:
            home = _module("guest_chats")._profile_home(_root(), bot)
            lost = _module("guest_admissions").lost_runs(home, guests, chat)
        except (ValueError, OSError, sqlite3.Error):
            return {"settled": False}
        discard = _module("gateway_chats").discard_lost
        return {"settled": all([discard(session, bot, runs) for session, runs in lost.items()])}

    return await core._run_scoped(None, settle, _guests_executor)


# --- A guest's turn for a lane in another process (_OnGateway) --------------------------------

# The most a message with its pictures takes (guest_files.IMAGE_PART_BYTES each, in base64).
GUEST_TURN_MAX_BYTES = 96 * 1024 * 1024
_TURN_KEEPALIVE_S = 5.0
_BOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _turn_fields(body: Any, *names: str) -> tuple:
    fields = _object(body)
    values = tuple(fields.get(name) for name in names)
    if not all(isinstance(value, str) and 0 < len(value) <= 256 for value in values) \
            or not _module("guest_protocol").TURN_ID.match(fields.get("turn") or "") \
            or ("bot" in names and not _BOT.fullmatch(fields["bot"])):
        raise _Refused("invalid", ", ".join(names) + " are needed")
    return values


@router.post("/guests/turns/run")
async def post_guest_turn_run(request: Request) -> Any:
    """Runs a guest's turn for a standalone dashboard's lane, its events one
    JSON line each, then ``{"end": code or null}``. The turn has to be running
    in this installation's guest ledger, for this guest, bot and chat: nothing
    else can be sent through here. The stream closing ends it."""
    from fastapi.responses import StreamingResponse

    core._owner_only(request, "Guest access")
    body = await core._read_json_body(request, GUEST_TURN_MAX_BYTES)

    def build() -> tuple:
        turn_id, bot, chat = _turn_fields(body, "turn", "bot", "chat")
        message, author, timeout = body.get("message"), body.get("author"), body.get("timeout")
        parts = message if isinstance(message, list) else [{"type": "text", "text": message}]
        if not parts or not all(isinstance(part, dict) and (
                part.get("type") == "image_url" or (part.get("type") == "text" and isinstance(part.get("text"), str)))
                for part in parts) \
                or not isinstance(author, dict) or not isinstance(author.get("id"), str) \
                or not isinstance(author.get("name"), str) or not isinstance(body.get("host"), bool) \
                or not isinstance(timeout, (int, float)) or not 0 < timeout <= 3600:
            raise _Refused("invalid", "message, author, host and timeout are needed")
        home = _module("guest_chats")._profile_home(_root(), bot)
        turn = _module("guest_ledger").turn_for_hooks(home, turn_id)
        if turn is None or turn.state not in ("running", "waiting") or turn.run_id \
                or (turn.guest_id, turn.profile, turn.chat_id) != (author["id"], bot, chat):
            raise _Refused("not_yours", "no such guest's turn is waiting to run", 409)
        return home, turn, message, author, body["host"], float(timeout)

    try:
        home, turn, message, author, host, timeout = await core._run_scoped(None, build, _guests_executor)
    except _Refused as exc:
        return _refusal(exc)
    desk, turns = _module("guest_desk"), _module("guest_turns")
    loop = asyncio.get_running_loop()
    said: "asyncio.Queue[dict]" = asyncio.Queue()
    gone = threading.Event()

    def put(row: dict) -> None:
        try:
            loop.call_soon_threadsafe(said.put_nowait, row)
        except RuntimeError:  # the server is stopping
            gone.set()

    def sink(name: str, data: dict) -> None:
        if gone.is_set():
            raise turns.GuestTurnError("lost")
        if name != "keepalive":
            put({"event": name, "data": data})

    def work() -> None:
        code: Optional[str] = "turn_failed"
        try:
            deadline = time.monotonic() + timeout
            if host:
                code = desk.run_host(turn.id, home, turn.profile, turn.chat_id, message, author, sink, deadline)
            else:
                code = desk.run_api(turn.id, turns.api_endpoint(home, turn.profile), turn.chat_id, message, author, sink,
                                    deadline)
        except turns.GuestTurnError as exc:
            code = exc.code
        except Exception as exc:  # noqa: BLE001 - the lane hears it end
            logger.warning("Conduit: a guest's turn for a dashboard's lane raised (%s)", type(exc).__name__)
        finally:
            put({"end": code})

    async def lines() -> Any:
        threading.Thread(target=work, name=f"guest-turn-{turn.id}", daemon=True).start()
        try:
            while True:
                try:
                    row = await asyncio.wait_for(said.get(), _TURN_KEEPALIVE_S)
                except asyncio.TimeoutError:
                    yield b"\n"
                    continue
                yield json.dumps(row).encode() + b"\n"
                if "end" in row:
                    return
        finally:
            gone.set()

    return StreamingResponse(lines(), media_type="application/x-ndjson", headers=NO_STORE)


@router.post("/guests/turns/answer")
async def post_guest_turn_answer(request: Request, response: Response) -> Any:
    """A guest's answer to an approval of a turn ``run`` has here."""
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "Guest access")
    body = await core._read_json_body(request, GUESTS_MAX_BODY_BYTES)
    checked = await _checked(lambda: _turn_fields(body, "turn", "request", "choice"))
    if isinstance(checked, JSONResponse):
        return checked
    return {"taken": _module("guest_desk").answer(*checked)}


@router.post("/guests/turns/stop")
async def post_guest_turn_stop(request: Request, response: Response) -> Any:
    """Stops a guest's turn in a chat the owner started, by its own run."""
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "Guest access")
    body = await core._read_json_body(request, GUESTS_MAX_BODY_BYTES)
    checked = await _checked(lambda: _turn_fields(body, "turn", "bot", "run"))
    if isinstance(checked, JSONResponse):
        return checked
    turn_id, bot, run_id = checked

    def stop() -> dict:
        home = _module("guest_chats")._profile_home(_root(), bot)
        try:
            return {"stopped": _module("guest_desk").stop(home, bot, turn_id, run_id)}
        except (sqlite3.Error, OSError):
            return {"stopped": False}

    return await core._run_scoped(None, stop, _guests_executor)


_start_guest_loop()
