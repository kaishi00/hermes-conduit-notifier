"""Gradium S2S (speech-to-speech translation): Conduit's socket relayed to Gradium.

The relay adds this host's GRADIUM_API_KEY on the way to
wss://api.gradium.ai/api/speech/s2s. The key never reaches Conduit.

Unlike the agent live modes, S2S is a passive interpreter: Conduit sends
one ``setup`` frame naming the target language and voice, then streams
24 kHz PCM16 microphone audio; Gradium answers with translated text
frames and 48 kHz PCM16 audio frames. The relay forwards frames both
ways and never reads the audio.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import HTTPException, Response, WebSocket

from . import core, gemini_qwen_live, grok_live

logger = core.logger
router = core.router

# --- Gradium S2S ------------------------------------------------------------
# Gradium S2S exists only as wss://api.gradium.ai/api/speech/s2s with the
# x-api-key header. The free plan bills 15 credits/sec, so the whole 20k
# monthly tier is ~22 minutes: the relay caps open sockets and idle time the
# same way Grok Live's does, and Conduit's Interpreter mode shows the
# session length as it grows. Target languages are Gradium's S2S set;
# Gradium rejects a voice that doesn't belong to the target language, which
# is why the setup's voice_id is host config, not phone choice.

GRADIUM_S2S_URL = "wss://api.gradium.ai/api/speech/s2s"
GRADIUM_S2S_MODEL = "s2s-translate"
GRADIUM_S2S_STT_MODEL = "stt-translate"
GRADIUM_S2S_TTS_MODEL = "default"
GRADIUM_S2S_INPUT_FORMAT = "pcm"
GRADIUM_S2S_OUTPUT_FORMAT = "pcm"
GRADIUM_S2S_DEFAULT_TARGET_LANGUAGE = "en"
# Marlowe (en-US): the same library voice the Hermes Gradium TTS provider
# defaults to, so one voice id serves both surfaces.
GRADIUM_S2S_DEFAULT_VOICE_ID = "Bla6SbVMczYnOhfK"
# Gradium S2S target languages (docs.gradium.ai/guides/speech-to-speech).
GRADIUM_S2S_TARGET_LANGUAGES = ("en", "fr", "de", "es", "pt")
GRADIUM_S2S_VOICE_ENV_VAR = "CONDUIT_GRADIUM_S2S_VOICE_ID"
GRADIUM_S2S_LANGUAGE_ENV_VAR = "CONDUIT_GRADIUM_S2S_TARGET_LANGUAGE"
GRADIUM_S2S_CONNECT_TIMEOUT_S = 15.0
# A session whose Conduit is gone (no FIN) releases its slot after this long
# idle: see grok_live.RealtimeIdleWatch for what counts as being in use.
GRADIUM_S2S_IDLE_S = 60.0
# An S2S session is one long socket (the whole conversation), so the cap is
# on opens per window, not per minute of call.
GRADIUM_S2S_LIMIT = 10
GRADIUM_S2S_WINDOW_S = 60.0
GRADIUM_S2S_MAX_OPEN_PER_PROFILE = 2
GRADIUM_S2S_MAX_OPEN = 4
GRADIUM_S2S_HOST_LIMIT = 30
GRADIUM_S2S_STATUS_LIMIT = 30
# Conduit sends 80 ms PCM16 frames (~4 KB); Gradium's audio frames are
# larger. Same frame bounds as Grok Live's relay.
GRADIUM_S2S_MAX_CLIENT_FRAME_BYTES = grok_live.GROK_LIVE_MAX_CLIENT_FRAME_BYTES
GRADIUM_S2S_MAX_SERVER_FRAME_BYTES = grok_live.GROK_LIVE_MAX_SERVER_FRAME_BYTES
# Close codes Conduit reads. 4xxx means "won't change on retry" except the
# two transient ones (Gradium unreachable, Gradium dropped mid-session).
GRADIUM_CLOSE_NO_CREDENTIAL = 4503
GRADIUM_CLOSE_UNAUTHORIZED = 4401
GRADIUM_CLOSE_REFUSED = 4400
GRADIUM_CLOSE_UNREACHABLE = 4502
GRADIUM_CLOSE_FAILED = 4500
GRADIUM_S2S_SETUP_TIMEOUT_S = GRADIUM_S2S_CONNECT_TIMEOUT_S + 10

_gradium_s2s_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="conduit-gradium-s2s")
_gradium_s2s_status_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="conduit-gradium-s2s-status")
_gradium_s2s_limiter = core._MintLimiter(
    GRADIUM_S2S_LIMIT, GRADIUM_S2S_WINDOW_S,
    message="Too many Gradium S2S connections; try again shortly")
_gradium_s2s_host_limiter = core._MintLimiter(
    GRADIUM_S2S_HOST_LIMIT, GRADIUM_S2S_WINDOW_S,
    message="Too many Gradium S2S connections on this host; try again shortly")
GRADIUM_S2S_AUTH_FAILURE_LIMIT = 30
_gradium_s2s_auth_failure_limiter = core._MintLimiter(
    GRADIUM_S2S_AUTH_FAILURE_LIMIT, GRADIUM_S2S_WINDOW_S,
    message="Too many refused Gradium S2S connections")
_gradium_s2s_status_limiter = core._MintLimiter(
    GRADIUM_S2S_STATUS_LIMIT, GRADIUM_S2S_WINDOW_S,
    message="Too many Gradium S2S status checks; try again shortly")
# Open relays by limiter key. Only touched on the event loop, so no lock.
_gradium_s2s_open: Dict[str, int] = {}

# One library voice per target language, for the status reply Conduit
# shows. Host config overrides voice_id globally (CONDUIT_GRADIUM_S2S_VOICE_ID
# or voice.gradium_s2s.voice_id); the per-language voices below are the
# defaults when none is set.
GRADIUM_S2S_LANGUAGE_VOICES = {
    "en": "Bla6SbVMczYnOhfK",   # Marlowe (en-US)
    "fr": "0fvH6XAKvA748v2v",   # Tiphaine (fr)
    "de": "MxhgvuHuUER7qjmL",   # Jule (de)
    "es": "EttFEG1C64bU6J3t",   # Lucio (es-ES)
    "pt": "PFqBlOXTW2ah2iBK",   # Taina (pt-BR)
}

GRADIUM_S2S_NO_CREDENTIAL = ("Interpreter (Gradium S2S) needs a Gradium key on "
                             "the Hermes host: set GRADIUM_API_KEY in ~/.hermes/.env "
                             "(free at https://gradium.ai/api).")


def _gradium_s2s_settings() -> Dict[str, Any]:
    """The profile's ``voice.gradium_s2s`` block (profile-scoped by _run_scoped), or {}."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except ImportError:
        return {}
    except Exception as exc:
        logger.warning("Gradium S2S could not read the Hermes config: %s", type(exc).__name__)
        return {}
    voice = config.get("voice") if isinstance(config, dict) else None
    s2s = voice.get("gradium_s2s") if isinstance(voice, dict) else None
    return s2s if isinstance(s2s, dict) else {}


def _gradium_s2s_voice_id(value: Any, fallback: str) -> str:
    """A Gradium voice id (opaque library id), falling back when blank or malformed."""
    text = str(value or "").strip()
    return text if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", text) else fallback


def _gradium_s2s_target_language(value: Any, fallback: str = GRADIUM_S2S_DEFAULT_TARGET_LANGUAGE) -> str:
    text = str(value or "").strip().lower()
    return text if text in GRADIUM_S2S_TARGET_LANGUAGES else fallback


def gradium_s2s_setup(live: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """(voice_id, target_language) for the S2S setup frame.

    The voice must belong to the target language, so an explicit voice_id
    wins only with its own language when the config names one; otherwise
    the language's library voice is used.
    """
    live = _gradium_s2s_settings() if live is None else live
    language = _gradium_s2s_target_language(
        gemini_qwen_live._env_value(GRADIUM_S2S_LANGUAGE_ENV_VAR)
        or live.get("target_language"))
    configured = _gradium_s2s_voice_id(
        gemini_qwen_live._env_value(GRADIUM_S2S_VOICE_ENV_VAR) or live.get("voice_id"), "")
    if configured:
        return configured, language
    return GRADIUM_S2S_LANGUAGE_VOICES.get(language, GRADIUM_S2S_DEFAULT_VOICE_ID), language


def gradium_s2s_setup_frame(voice_id: str, target_language: str) -> Dict[str, Any]:
    """The first frame Gradium expects: the session's models and target."""
    return {
        "type": "setup",
        "model_name": GRADIUM_S2S_MODEL,
        "stt_model_name": GRADIUM_S2S_STT_MODEL,
        "tts_model_name": GRADIUM_S2S_TTS_MODEL,
        "input_format": GRADIUM_S2S_INPUT_FORMAT,
        "output_format": GRADIUM_S2S_OUTPUT_FORMAT,
        "voice_id": voice_id,
        "json_config": {"target_language": target_language},
    }


def gradium_s2s_credentials() -> str:
    """The host's Gradium API key; TokenError(503) when there is none."""
    key = (gemini_qwen_live._env_value("GRADIUM_API_KEY") or "").strip()
    if not key:
        raise core.TokenError(503, GRADIUM_S2S_NO_CREDENTIAL)
    return key


def gradium_s2s_status() -> Dict[str, Any]:
    """Whether the host can serve S2S, for Conduit's Interpreter mode."""
    try:
        gradium_s2s_credentials()
    except core.TokenError as exc:
        return {"ok": True, "available": False, "reason": str(exc)}
    voice_id, language = gradium_s2s_setup()
    return {
        "ok": True,
        "available": True,
        "voice_id": voice_id,
        "target_language": language,
        "target_languages": list(GRADIUM_S2S_TARGET_LANGUAGES),
        "input_sample_rate": 24000,
        "output_sample_rate": 48000,
    }


def _gradium_s2s_socket_setup(profile: Optional[str]) -> Tuple[str, Dict[str, Any]]:
    """(api key, setup frame) for one socket; runs scoped, in a worker."""
    return gradium_s2s_credentials(), gradium_s2s_setup_frame(*gradium_s2s_setup())


@router.get("/gradium-s2s/status")
async def get_gradium_s2s_status(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"ok": True, **(await asyncio.wait_for(
            core._run_scoped(profile, gradium_s2s_status, _gradium_s2s_status_executor),
            timeout=GRADIUM_S2S_SETUP_TIMEOUT_S))}
    except asyncio.TimeoutError:
        logger.warning("Gradium S2S status for Conduit timed out")
        raise HTTPException(status_code=504, detail="Gradium S2S status timed out",
                            headers={"Cache-Control": "no-store"})
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc),
                            headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("status", exc, feature="Gradium S2S")


async def _ws_authorized(ws: WebSocket) -> bool:
    """The dashboard's own WebSocket auth (the one /api/audio/speak-stream uses)."""
    try:
        from hermes_cli.web_server_chat import _ws_auth_ok, _ws_request_is_allowed
    except ImportError:
        logger.warning("Gradium S2S socket refused: this Hermes has no dashboard WebSocket auth")
        return False
    try:
        for check in (_ws_auth_ok, _ws_request_is_allowed):
            result = check(ws)
            if inspect.isawaitable(result):
                result = await result
            if not result:
                return False
    except Exception as exc:
        logger.warning("Gradium S2S socket auth check failed: %s", type(exc).__name__)
        return False
    core._note_signed_in(ws)
    return True


def _close_reason(text: str) -> str:
    data = str(text or "").encode("utf-8", "replace")[:120]
    return data.decode("utf-8", "ignore")


def _gradium_refusal(status: int) -> Tuple[int, str]:
    if status in (401, 403):
        return GRADIUM_CLOSE_NO_CREDENTIAL, (
            "Gradium refused the host's key; check GRADIUM_API_KEY on the Hermes host.")
    if status == 429:
        return grok_live.GROK_CLOSE_RATE_LIMITED, "Gradium is rate-limiting this host; try again shortly."
    return GRADIUM_CLOSE_UNREACHABLE, "Could not reach Gradium"


def _forwardable_close(code: Optional[int], reason: str) -> Tuple[int, str]:
    """Gradium's close read the way Conduit reads Grok's: refusals stay
    refusals, quota/policy (1008) is final, everything else is a drop."""
    if code is None:
        return 1005, reason
    if code == 1008:
        return GRADIUM_CLOSE_REFUSED, reason or "Gradium refused the session"
    if code >= 5000:
        return code, reason
    if 400 <= code < 500:
        return GRADIUM_CLOSE_UNREACHABLE, reason or "Gradium refused the connection"
    return code, reason


async def _connect_gradium(headers: Dict[str, str]) -> Any:
    """Opens the S2S socket to Gradium with the host's key."""
    return await grok_live._connect_realtime(
        GRADIUM_S2S_URL, headers, GRADIUM_S2S_MAX_SERVER_FRAME_BYTES,
        GRADIUM_S2S_CONNECT_TIMEOUT_S)


@router.websocket("/gradium-s2s/socket")
async def gradium_s2s_socket(ws: WebSocket) -> None:
    authorized = await _ws_authorized(ws)
    if not authorized:
        try:
            _gradium_s2s_auth_failure_limiter.acquire("")
        except core.TokenError:
            await ws.close(code=GRADIUM_CLOSE_UNAUTHORIZED)
            return
    # Accepted before refusing: a close before the accept reaches Conduit as
    # a bare HTTP 403, and every refusal below should say why.
    await ws.accept()
    profile = (ws.query_params.get("profile") or "").strip() or None

    async def refuse(code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await ws.close(code=code, reason=_close_reason(reason))

    if not authorized:
        await refuse(GRADIUM_CLOSE_UNAUTHORIZED, "Dashboard sign-in required")
        return
    try:
        profile = await core._conduit_route_profile(ws, profile)
    except HTTPException as exc:
        await refuse(GRADIUM_CLOSE_FAILED if exc.status_code >= 500 else GRADIUM_CLOSE_REFUSED,
                     str(exc.detail))
        return
    try:
        api_key, setup = await asyncio.wait_for(
            core._run_scoped(profile, lambda: _gradium_s2s_socket_setup(profile),
                             _gradium_s2s_executor),
            timeout=GRADIUM_S2S_SETUP_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("Gradium S2S socket setup for Conduit timed out")
        await refuse(GRADIUM_CLOSE_UNREACHABLE, "The Hermes host timed out reading its Gradium key")
        return
    except core.TokenError as exc:
        code = GRADIUM_CLOSE_NO_CREDENTIAL if str(exc) == GRADIUM_S2S_NO_CREDENTIAL \
            else GRADIUM_CLOSE_FAILED
        logger.warning("Gradium S2S socket for Conduit refused: %s", exc)
        await refuse(code, str(exc))
        return
    except HTTPException as exc:
        await refuse(GRADIUM_CLOSE_REFUSED, str(exc.detail))
        return
    except Exception as exc:
        logger.warning("Gradium S2S socket setup failed: %s", type(exc).__name__)
        await refuse(GRADIUM_CLOSE_FAILED, f"Gradium S2S failed on the host ({type(exc).__name__})")
        return

    key = core._limiter_key(profile)
    if _gradium_s2s_open.get(key, 0) >= GRADIUM_S2S_MAX_OPEN_PER_PROFILE or \
            sum(_gradium_s2s_open.values()) >= GRADIUM_S2S_MAX_OPEN:
        await refuse(grok_live.GROK_CLOSE_RATE_LIMITED,
                     "Too many Interpreter sessions are open on this host")
        return
    _gradium_s2s_open[key] = _gradium_s2s_open.get(key, 0) + 1
    try:
        await _gradium_s2s_relay(ws, refuse, api_key, setup)
    finally:
        remaining = _gradium_s2s_open.get(key, 1) - 1
        if remaining > 0:
            _gradium_s2s_open[key] = remaining
        else:
            _gradium_s2s_open.pop(key, None)


async def _gradium_s2s_relay(ws: WebSocket, refuse: Callable[[int, str], Any],
                             api_key: str, setup: Dict[str, Any]) -> None:
    """One session's relay: setup frame first, then frames both ways.

    The key lives only in this call's upgrade headers; it is never
    stored or logged.
    """
    try:
        upstream = await _connect_gradium({"x-api-key": api_key})
    except grok_live.RealtimeUpstreamRefused as exc:
        logger.warning("Gradium refused the S2S socket: HTTP %s", exc.status)
        await refuse(*_gradium_refusal(exc.status))
        return
    except core.ProxyUnavailableError as exc:
        logger.warning("Gradium S2S refused: %s", exc)
        await refuse(GRADIUM_CLOSE_REFUSED,
                     "CONDUIT_PUSH_PROXY could not be applied on this Hermes host")
        return
    except Exception as exc:
        logger.warning("Gradium S2S could not reach Gradium: %s", type(exc).__name__)
        await refuse(GRADIUM_CLOSE_UNREACHABLE, "Could not reach Gradium")
        return

    idle = grok_live.RealtimeIdleWatch(GRADIUM_S2S_IDLE_S)

    async def client_to_gradium() -> None:
        await upstream.send(json.dumps(setup))
        while True:
            message = await ws.receive()
            if message.get("type") == "websocket.disconnect":
                return
            text, data = message.get("text"), message.get("bytes")
            size = len(text.encode("utf-8")) if text is not None else len(data or b"")
            if size > GRADIUM_S2S_MAX_CLIENT_FRAME_BYTES:
                raise ValueError("frame too large")
            idle.from_client(text)
            if text is not None:
                await upstream.send(text)
            elif data is not None:
                await upstream.send(data)

    async def gradium_to_client() -> None:
        async for frame in upstream:
            idle.from_server(frame if isinstance(frame, str) else None)
            if isinstance(frame, str):
                await ws.send_text(frame)
            else:
                await ws.send_bytes(bytes(frame))

    try:
        from websockets.exceptions import ConnectionClosed
    except ImportError:
        ConnectionClosed = ()  # type: ignore[assignment,misc]

    outbound = asyncio.create_task(client_to_gradium())
    inbound = asyncio.create_task(gradium_to_client())
    watchdog = asyncio.create_task(idle.wait_idle())
    try:
        done, _ = await asyncio.wait({outbound, inbound, watchdog},
                                     return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (outbound, inbound, watchdog):
            task.cancel()
        with contextlib.suppress(Exception):
            await upstream.close()
        await asyncio.gather(outbound, inbound, watchdog, return_exceptions=True)
    if watchdog in done and outbound not in done and inbound not in done:
        await refuse(1000, "Idle for too long")
        return
    outbound_failure = None if outbound.cancelled() else outbound.exception()
    inbound_failure = None if inbound.cancelled() else inbound.exception()
    upstream_gone = isinstance(outbound_failure, ConnectionClosed)
    if outbound in done and not upstream_gone:
        if isinstance(outbound_failure, ValueError):
            await refuse(1009, "Frame too large")
        # Otherwise Conduit hung up (or its socket broke): nothing to tell it.
        return
    failure = inbound_failure
    if failure is not None and not isinstance(failure, ConnectionClosed):
        logger.warning("Gradium S2S relay from Gradium failed: %s", type(failure).__name__)
    close_code = getattr(upstream, "close_code", None)
    close_reason = str(getattr(upstream, "close_reason", "") or "")
    logger.info("Gradium closed the S2S socket: code=%s", close_code)
    await refuse(*_forwardable_close(close_code, close_reason))
