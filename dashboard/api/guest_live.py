"""Guests' Live calls: this host's OpenAI key, and the bots an owner allows them on.

The guest lane (guest_live.py in the plugin's folder) asks here for a GPT-Live
call and for the host's own socket to it. The key never leaves this process:
the guest's device gets OpenAI's WebRTC answer and nothing else. Always the
OpenAI API, never the owner's ChatGPT sign-in, whose terms are for its owner.

A bot takes guests' Live calls when its profile allows API-billed calls
(``voice.gpt_live.conduit_api_billing``), the same switch the owner's own use.
``conduit_api_daily_calls`` counts for guests only when the owner set it; the
plugin's own default doesn't limit them.

- ``GET /guests/live?bots=a,b``: per bot, whether calls are on and possible.
- ``POST /guests/live`` ``{bot, enabled}``: the owner's switch.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import urllib.parse
from typing import Any, Callable, Dict, Optional, Union

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from . import core, gpt_live, grok_live, guest_watch_live, guests

logger = core.logger
router = core.router

# What the guest's device may see on the call's data channel. It may send nothing.
SERVER_EVENTS = ("session.started", "session.closed", "session.paused", "session.resumed", "error",
                 "session.input_transcript.delta", "session.output_transcript.delta", "session.delegation.created")
# After a minute of silence the call waits at OpenAI's lower rate; speech wakes it.
IDLE_TIMEOUT_S = 60
ATTACH_TRIES = 4
ATTACH_TIMEOUT_S = 10.0
MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_BOTS = 64
_BOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def _lane() -> Any:
    return core._plugin_package_module("guest_live")


class Session:
    """The host's socket to one call. Used from one thread, with an event loop of its own."""

    def __init__(self, session_id: str, answer: str = "") -> None:
        self.id = session_id
        self.answer = answer
        self._loop = asyncio.new_event_loop()
        self._ws: Any = None
        # Where, and with which key: a reconnect of this call never reads them again.
        self.origin: Optional[tuple] = None

    def attach(self, base_url: str, key: str) -> "Session":
        self.origin = (base_url, key)
        address = urllib.parse.urlsplit(base_url)
        url = f"wss://{address.netloc}{address.path}/live/sessions/{urllib.parse.quote(self.id, safe='')}/attach"

        async def connect() -> Any:
            for attempt in range(ATTACH_TRIES):
                try:
                    return await grok_live._connect_realtime(url, {"Authorization": f"Bearer {key}"},
                                                             MAX_FRAME_BYTES, ATTACH_TIMEOUT_S)
                except grok_live.RealtimeUpstreamRefused as exc:
                    if exc.status != 503 or attempt == ATTACH_TRIES - 1:
                        raise
                    await asyncio.sleep(0.25 * 2 ** attempt)

        try:
            self._ws = self._loop.run_until_complete(connect())
        except grok_live.RealtimeUpstreamRefused as exc:
            self._loop.close()
            if exc.status in (404, 410):
                raise _lane().Gone() from None
            raise
        except BaseException:
            self._loop.close()
            raise
        return self

    def recv(self, timeout: float) -> Optional[dict]:
        """The next event, ``None`` when none came in time, ``Closed`` when the socket went."""
        async def read() -> Any:
            return await asyncio.wait_for(self._ws.recv(), timeout)

        try:
            raw = self._loop.run_until_complete(read())
        except (asyncio.TimeoutError, TimeoutError):
            return None
        except Exception as exc:  # noqa: BLE001 - `websockets` says it in its own exceptions
            raise _lane().Closed(type(exc).__name__) from None
        try:
            event = json.loads(raw)
        except ValueError:
            return None
        return event if isinstance(event, dict) else None

    def send(self, event: dict) -> None:
        try:
            self._loop.run_until_complete(self._ws.send(json.dumps(event)))
        except Exception as exc:  # noqa: BLE001
            raise _lane().Closed(type(exc).__name__) from None

    def close(self) -> None:
        if self._loop.is_closed():
            return
        try:
            if self._ws is not None:
                self._loop.run_until_complete(asyncio.wait_for(self._ws.close(), 2.0))
        except Exception:  # noqa: BLE001 - it's going away
            pass
        finally:
            self._loop.close()


def _own_limit(live: Dict[str, Any]) -> Optional[int]:
    """The daily number the owner set, or None: the plugin's default is no limit on guests."""
    value = live.get(gpt_live.GPT_LIVE_API_DAILY_KEY)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def state(live: Dict[str, Any]) -> Dict[str, Any]:
    """``{enabled, available, reason}``: whether the owner's switch is on, and whether a call could start with it on.
    ``reason`` is ``no_key``, ``other_service`` or ``no_calls``."""
    enabled, reason = gpt_live._gpt_live_api_enabled(live), None
    try:
        _key, _base, host = gpt_live._gpt_live_api_credentials(live)
        if host != gpt_live.GPT_LIVE_API_HOST:
            reason = "other_service"  # only OpenAI's own API is known to let the host hold and end the call
    except core.TokenError:
        reason = "no_key"
    if reason is None and _own_limit(live) == 0:
        reason = "no_calls"
    return {"enabled": enabled, "available": reason is None, "reason": reason}


def session_config(live: Dict[str, Any], instructions: str, person: str) -> Dict[str, Any]:
    model, voice = gpt_live._gpt_live_api_model_voice(live)
    return {
        "model": model,
        "instructions": instructions,
        "audio": {"output": {"voice": gpt_live._session_voice(voice)}},
        "delegation": {"type": "client"},
        "store": False,
        "safety_identifier": person,
        "wake_policy": {"type": "speech"},
        "idle_timeout_s": IDLE_TIMEOUT_S,
        "client": {"data_channel": {"allowed_client_events": [],
                                    "allowed_server_events": [{"type": name} for name in SERVER_EVENTS]}},
    }


class Provider:
    """What guest_live.py asks of OpenAI, each in the bot's own settings and keys."""

    def __init__(self, post: Optional[Callable[..., tuple]] = None, attach: Optional[Callable[..., Any]] = None) -> None:
        self._post = post or (lambda *args: gpt_live._post_sdp(*args))
        self._attach = attach or (lambda session, base_url, key: session.attach(base_url, key))
        # Per guest, the same as for the owner's own calls: it stops a device asking in a loop, not a person.
        self._starts = core._MintLimiter(gpt_live.GPT_LIVE_LIMIT, gpt_live.GPT_LIVE_WINDOW_S)

    def ready(self, bot: str) -> bool:
        with core._profile_scope(bot):
            found = state(gpt_live._gpt_live_settings())
        return found["enabled"] and found["available"]

    def allowed(self, bot: str) -> bool:
        """Whether a call that's on may go on: the owner's switch alone."""
        with core._profile_scope(bot):
            return gpt_live._gpt_live_api_enabled(gpt_live._gpt_live_settings())

    def carries(self, bot: str) -> bool:
        return guest_watch_live.ready(bot)

    def carry(self, bot: str, on_lost: Callable[[], None]) -> Any:
        """The sound of a Watch's call, whose errors are the lane's."""
        lane = _lane()

        class Carrier(guest_watch_live.Carrier):
            def offer(self) -> str:
                try:
                    return super().offer()
                except guest_watch_live.CarryError as exc:
                    raise lane.LiveError(exc.code) from None

            def join(self, answer: str, over: Any = None) -> None:
                try:
                    super().join(answer, over)
                except guest_watch_live.CarryError as exc:
                    raise lane.LiveError(exc.code) from None

        try:
            return Carrier(bot, on_lost)
        except guest_watch_live.CarryError as exc:
            raise lane.LiveError(exc.code) from None

    def open(self, bot: str, offer: Union[str, Callable[[], str]], instructions: str, person: str,
             on_session: Callable[[str, tuple], None]) -> Session:
        lane = _lane()
        with core._profile_scope(bot):
            live = gpt_live._gpt_live_settings()
            found = state(live)
            if not found["enabled"] or not found["available"]:
                raise lane.LiveError("live_off")
            try:
                self._starts.acquire(person)
            except core.TokenError:
                raise lane.LiveError("live_failed") from None
            key, base_url, _host = gpt_live._gpt_live_api_credentials(live)
            limit, slot, slot_key = _own_limit(live), None, core._limiter_key(bot)
            if limit is not None:
                try:
                    slot = gpt_live._gpt_live_api_daily.acquire(slot_key, limit=limit)
                except core.TokenError:
                    raise lane.LiveError("live_limit") from None
            if callable(offer):
                # A Watch's, which takes a helper and a place at the relay: only for a call within its limits.
                try:
                    offer = offer()
                except BaseException:
                    if slot is not None:
                        gpt_live._gpt_live_api_daily.release(slot_key, slot)
                    raise
            body = {"session": session_config(live, instructions, person), "transport": {"type": "webrtc", "sdp": offer}}
            try:
                status, text, _location = self._post(f"{base_url}/live/sessions", {"Authorization": f"Bearer {key}"}, body)
                if not 200 <= status < 300:
                    logger.warning("Conduit: OpenAI refused a guest's Live call: HTTP %s", status)
                    raise core.TokenError(502, "refused")
            except core.TokenError as exc:
                # An answer lost after OpenAI said yes keeps its place in the day's count: it may have been billed.
                if slot is not None and not isinstance(exc, gpt_live._GPTLiveAnsweredError):
                    gpt_live._gpt_live_api_daily.release(slot_key, slot)
                raise lane.LiveError("live_failed") from None
        session_id, answer = _answer(text)
        if session_id is None:
            raise lane.LiveError("live_failed")
        on_session(session_id, (base_url, key))
        if not answer:
            raise lane.LiveError("live_failed")  # made, but nobody can join it: the lane closes it
        try:
            # Before the guest gets the answer: a call the host can't end is never handed over.
            return self._attach(Session(session_id, answer), base_url, key)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Conduit: a guest's Live call couldn't be held by this host (%s)", type(exc).__name__)
            raise lane.LiveError("live_failed") from None

    def reopen(self, bot: str, session_id: str, origin: Optional[tuple] = None) -> Session:
        """The host's socket to a call again: with ``origin`` as it was opened, else (after a restart)
        with the bot's key now, and only to OpenAI. A bot whose voice uses another service since has
        only that service's key in its settings, so the call is reached with the host's own OpenAI key."""
        if origin is not None:
            return self._attach(Session(session_id), *origin)
        lane = _lane()
        with core._profile_scope(bot):
            live = gpt_live._gpt_live_settings()
            try:
                moved = gpt_live._gpt_live_api_base_url(live)[1] != gpt_live.GPT_LIVE_API_HOST
            except core.TokenError:
                moved = True
            key, base_url, _host = gpt_live._gpt_live_api_credentials({} if moved else live)
        try:
            return self._attach(Session(session_id), base_url, key)
        except lane.Gone:
            if moved:  # maybe another account's key: "no such call" doesn't say it's closed
                raise lane.LiveError("live_failed") from None
            raise


def _answer(text: str) -> tuple:
    """(session id, SDP answer) of ``POST /v1/live/sessions``: None without a session, "" without a usable answer."""
    try:
        body = json.loads(text)
    except (ValueError, RecursionError):
        body = None
    session = body.get("session") if isinstance(body, dict) else None
    transport = body.get("transport") if isinstance(body, dict) else None
    session_id = session.get("id") if isinstance(session, dict) else None
    sdp = transport.get("sdp") if isinstance(transport, dict) else None
    if (not isinstance(session_id, str) or not session_id.isprintable()
            or not 0 < len(session_id) <= gpt_live.GPT_LIVE_API_SESSION_ID_MAX):
        return None, ""
    return session_id, sdp if isinstance(sdp, str) and sdp.startswith("v=0") else ""


def install() -> None:
    _lane().provider = Provider()


# --- The owner's switch ------------------------------------------------------------------


def _bot(value: Any) -> str:
    if not isinstance(value, str) or not _BOT.fullmatch(value):
        raise guests._Refused("invalid", "Name a bot")
    return value


def _known(loop: Any, bot: str) -> None:
    if bot not in loop.records._profile_names():
        raise guests._Refused("unknown_bot", "That bot isn't on this host")


def _state(bot: str) -> Dict[str, Any]:
    with core._profile_scope(bot):
        return state(gpt_live._gpt_live_settings())


@router.get("/guests/live")
async def get_guests_live(request: Request, response: Response, bots: str = "") -> Any:
    response.headers["Cache-Control"] = "no-store"

    def build() -> list:
        names = list(dict.fromkeys(_bot(part.strip()) for part in bots.split(",") if part.strip()))
        if not names or len(names) > MAX_BOTS:
            raise guests._Refused("invalid", f"bots is 1 to {MAX_BOTS} bots, comma separated")
        return names

    checked = await guests._checked(build)
    if isinstance(checked, JSONResponse):
        return checked

    def read(loop: Any) -> dict:
        found = {}
        for bot in checked:
            _known(loop, bot)
            found[bot] = _state(bot)
        return {"bots": found}

    return await guests._route(request, read, "live")


@router.post("/guests/live")
async def post_guests_live(request: Request, response: Response) -> Any:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, guests.GUESTS_MAX_BODY_BYTES)

    def build() -> tuple:
        fields = guests._object(body)
        if set(fields) != {"bot", "enabled"} or not isinstance(fields["enabled"], bool):
            raise guests._Refused("invalid", "Send bot and enabled (true or false)")
        return _bot(fields["bot"]), fields["enabled"]

    checked = await guests._checked(build)
    if isinstance(checked, JSONResponse):
        return checked
    bot, enabled = checked

    def change(loop: Any) -> dict:
        _known(loop, bot)
        setup = core._plugin_package_module("room_setup")
        path = loop.profile_home(bot) / "config.yaml"
        with core._profile_scope(bot):
            hermes = setup.Hermes.load()
            managed = hermes.managed()
            if managed:
                raise guests._Refused("managed", managed, 409)
            config = copy.deepcopy(hermes.read_config(path) or {})
            voice = config.setdefault("voice", {})
            live = voice.setdefault("gpt_live", {}) if isinstance(voice, dict) else None
            if not isinstance(live, dict):
                raise guests._Refused("invalid", "voice.gpt_live in this bot's Hermes config isn't a section", 409)
            if live.get(gpt_live.GPT_LIVE_API_SWITCH) is not enabled:
                live[gpt_live.GPT_LIVE_API_SWITCH] = enabled
                hermes.write_config(path, config)
        return {"ok": True, "bot": bot, **_state(bot)}

    return await guests._route(request, change, "live-switch")


try:
    install()
except Exception:  # noqa: BLE001 - guests' Live calls only, never the routes
    logger.warning("Conduit plugin: guests' Live calls are off: their module didn't load", exc_info=True)
