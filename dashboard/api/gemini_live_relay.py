"""Gemini Live, relayed: Conduit's socket to Google through this host.

Upstream's token route hands Conduit Google's single-use ephemeral token and
the address of Google's socket, and the phone connects to Google itself. With
CONDUIT_GEMINI_LIVE_RELAY on, the token route keeps minting Google's token with
the host key and answers instead with a single-use relay ticket and the address
of this host's own socket. The socket below opens Google with the token it
minted — the same URL and ``access_token`` the phone would use — and forwards
frames both ways without reading or changing them. Google's token, like the API
key, never reaches Conduit. The shape is the Grok Live relay (grok_live.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
import urllib.parse
from typing import Any, Dict, Optional

from fastapi import Request, WebSocket

from . import core, gemini_qwen_live

logger = core.logger
router = core.router

RELAY_PATH = "/api/plugins/conduit_push/gemini-live/relay"
RELAY_ENV_VAR = "CONDUIT_GEMINI_LIVE_RELAY"
# On a gated gateway the relay socket is a plugin WebSocket: Hermes' PluginApiWebSocketGate
# admits it only with a one-use dashboard ticket. Set to 1 and this host mints one for the
# identity that asked, scoped to this plugin, and appends ?ticket=<it> to websocket_url.
DASHBOARD_TICKET_ENV_VAR = "CONDUIT_GEMINI_LIVE_RELAY_DASHBOARD_TICKET"
PLUGIN_NAME = "conduit_push"
# wss://<host> as the phone addresses this dashboard, when the request's own
# scheme and Host header are not enough (a proxy that rewrites Host).
PUBLIC_ORIGIN_ENV_VAR = "CONDUIT_GEMINI_LIVE_PUBLIC_ORIGIN"
# A ticket must open its socket inside Google's new-session window; a little
# slack for the phone's retry, then it is gone.
RELAY_TICKET_TTL_S = gemini_qwen_live.NEW_SESSION_WINDOW.total_seconds() + 15.0
RELAY_TICKET_STORE_MAX = 1000
RELAY_CONNECT_TIMEOUT_S = 15.0
# Conduit sends 16 kHz PCM16 chunks and a setup frame with base64 images;
# Google sends model audio inline, past URLSession's 1 MB default.
RELAY_MAX_CLIENT_FRAME_BYTES = 1024 * 1024
RELAY_MAX_SERVER_FRAME_BYTES = 16 * 1024 * 1024
RELAY_IDLE_S = 60.0
RELAY_MAX_OPEN_PER_PROFILE = 3
RELAY_MAX_OPEN = 8
RELAY_AUTH_FAILURE_LIMIT = 30
RELAY_WINDOW_S = 60.0
_CLOSE_REASON_MAX_BYTES = 120

# Close codes follow the plugin's Grok Live table. 4xxx means "won't change on
# retry" except 4502 (Google unreachable, or the connection to it was lost).
RELAY_CLOSE_UNAUTHORIZED = 4401
RELAY_CLOSE_NO_CREDENTIAL = 4503
RELAY_CLOSE_RATE_LIMITED = 4429
RELAY_CLOSE_REFUSED = 4400
RELAY_CLOSE_UNREACHABLE = 4502
RELAY_CLOSE_FAILED = 4500

_relay_auth_failure_limiter = core._MintLimiter(RELAY_AUTH_FAILURE_LIMIT, RELAY_WINDOW_S,
                                                message="Too many refused Gemini Live relay connections")
# Open relays by limiter key, and the tickets waiting to be used. Both are
# touched only on the event loop, so no lock.
_relay_open: Dict[str, int] = {}
_tickets: Dict[str, Dict[str, Any]] = {}


def relay_enabled() -> bool:
    value = str(gemini_qwen_live._env_value(RELAY_ENV_VAR) or "").strip().lower()
    return value in ("1", "true", "on", "yes")


def dashboard_ticket_enabled() -> bool:
    value = str(gemini_qwen_live._env_value(DASHBOARD_TICKET_ENV_VAR) or "").strip().lower()
    return value in ("1", "true", "on", "yes")


def dashboard_ticket(request: Any, profile: Optional[str]) -> Optional[str]:
    """A one-use Hermes dashboard ticket for the caller that asked for the token: the
    identity the dashboard auth middleware stamped on the request, scoped to this plugin
    (and the profile the request names). ``None`` when the identity or the Hermes API is
    not there — the socket then meets the gate as it would without this switch."""
    state = getattr(request, "state", None)
    session = getattr(state, "session", None)
    issuer = ""
    if session is not None:
        user_id = getattr(session, "user_id", None)
        provider = getattr(session, "provider", None)
        issuer = getattr(session, "issuer", "") or ""
    else:
        principal = getattr(state, "native_http_principal", None)
        if not isinstance(principal, dict):
            return None
        user_id = principal.get("user_id") or principal.get("subject")
        provider = principal.get("provider") or "native"
        issuer = principal.get("issuer") or ""
    if not user_id or not provider:
        return None
    extra: Dict[str, Any] = {"plugin": PLUGIN_NAME}
    try:
        # The profile the plugin would answer for, as Hermes' own ws-ticket route resolves it.
        from hermes_cli.config import get_process_hermes_home
        from hermes_cli.web_server_profiles import _is_current_profile
        if profile is not None and not _is_current_profile(profile):
            from hermes_cli.web_server_cron import _cron_profile_home
            _name, home = _cron_profile_home(profile)
            extra["profile_home"] = str(home.resolve())
        else:
            extra["profile_home"] = str(get_process_hermes_home().resolve())
    except Exception:
        pass  # the extras are advisory; the relay socket carries no ?profile= selector
    try:
        from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
        return mint_ticket(user_id=str(user_id), provider=str(provider), issuer=str(issuer), extra=extra)
    except Exception:
        return None


def public_origin(request: Request) -> str:
    """wss://<host> as Conduit addressed this dashboard: the configured origin
    when one is set, else the request's scheme and Host — behind a proxy, the
    scheme it forwarded."""
    override = str(gemini_qwen_live._env_value(PUBLIC_ORIGIN_ENV_VAR) or "").strip()
    if override:
        parts = urllib.parse.urlsplit(override if "://" in override else "https://" + override)
        return ("wss" if parts.scheme == "https" else "ws") + "://" + parts.netloc
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    scheme = forwarded or request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return ("wss" if scheme == "https" else "ws") + "://" + host


def ticket_response(minted: Dict[str, Any], profile: Optional[str], origin: str,
                    now: Optional[float] = None, request: Any = None) -> Dict[str, Any]:
    """The token route's answer with the relay on: a relay ticket in place of
    Google's token, this host's socket in place of Google's. ``minted`` is
    upstream's mint result; Google's token stays here, behind the ticket.
    With CONDUIT_GEMINI_LIVE_RELAY_DASHBOARD_TICKET on and ``request`` given,
    the socket URL also carries a one-use dashboard ticket for the caller's
    identity (PluginApiWebSocketGate on a gated gateway asks for one)."""
    now = time.monotonic() if now is None else now
    for key in [k for k, v in _tickets.items() if v["expires"] <= now]:
        _tickets.pop(key, None)
    if len(_tickets) >= RELAY_TICKET_STORE_MAX:
        raise core.TokenError(503, "Too many Gemini Live calls are starting on this host")
    ticket = secrets.token_urlsafe(32)
    _tickets[ticket] = {
        "token": minted["token"],
        "model": minted["model"],
        "websocket_url": minted["websocket_url"],
        "profile": profile,
        "expires": now + RELAY_TICKET_TTL_S,
    }
    websocket_url = origin + RELAY_PATH
    if request is not None and dashboard_ticket_enabled():
        gate_ticket = dashboard_ticket(request, profile)
        if gate_ticket:
            websocket_url += "?ticket=" + urllib.parse.quote(gate_ticket, safe="")
    return {
        "token": ticket,
        "expires_at": minted["expires_at"],
        "new_session_expires_at": minted["new_session_expires_at"],
        "model": minted["model"],
        "websocket_url": websocket_url,
    }


def take_ticket(ws: WebSocket) -> Optional[Dict[str, Any]]:
    """Consume the relay ticket the socket presents as ``access_token`` — the one
    query item Conduit adds to whatever ``websocket_url`` the token route
    returned. Single use: looked up once, gone whatever follows."""
    values = [v for v in ws.query_params.getlist("access_token") if v]
    if len(values) != 1:
        return None
    entry = _tickets.pop(values[0], None)
    if entry is None or entry["expires"] <= time.monotonic():
        return None
    return entry


def _close_reason(text: str) -> str:
    data = text.encode("utf-8", "replace")[:_CLOSE_REASON_MAX_BYTES]
    return data.decode("utf-8", "ignore")


class GoogleRefused(Exception):
    """Google refused the WebSocket upgrade; ``status`` is its HTTP status."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


def _google_refusal(status: int) -> Any:
    if status in (400, 401, 403, 404):
        return RELAY_CLOSE_REFUSED, f"Google refused the call (HTTP {status})"
    if status == 429:
        return RELAY_CLOSE_RATE_LIMITED, "Google is rate limiting Live (HTTP 429)"
    return RELAY_CLOSE_UNREACHABLE, f"Google Live is unavailable (HTTP {status or 'error'})"


def _forwardable_close(code: Optional[int], reason: str) -> Any:
    """Google's close as one Conduit can be sent: standard codes pass (bar the
    three that cannot go on the wire); Google's own 3000-4999 become the
    plugin's refusal, so the plugin's codes always mean what the plugin says."""
    if code is not None and 3000 <= code <= 4999:
        return RELAY_CLOSE_REFUSED, f"Google closed the call ({code})" + (f": {reason}" if reason else "")
    if code is None or code in (1005, 1006, 1015) or not 1000 <= code <= 1014:
        return RELAY_CLOSE_UNREACHABLE, "The connection to Google was lost"
    return code, reason


async def _connect_google(url: str, token: str):
    """Google's socket, opened the way Conduit opens it from a phone: the same
    URL with the single-use token as ``access_token``. The token lives only in
    this call's target and is never logged. Through CONDUIT_PUSH_PROXY when it
    is set, as the plugin's other sockets."""
    import websockets

    target = f"{url}{'&' if '?' in url else '?'}access_token={urllib.parse.quote(token, safe='')}"
    try:
        proxy = core._proxy_websocket_kwargs(target, websockets.connect)
    except core.ProxyUnavailableError as exc:
        logger.warning("Gemini Live relay refused: %s", exc)
        raise GoogleRefused(0) from exc
    try:
        return await websockets.connect(
            target, open_timeout=RELAY_CONNECT_TIMEOUT_S, close_timeout=5.0,
            max_size=RELAY_MAX_SERVER_FRAME_BYTES, compression=None, **proxy)
    except websockets.exceptions.InvalidStatus as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "status_code", 0)
        raise GoogleRefused(int(status or 0)) from exc
    except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException) as exc:
        # The type only: the text could quote the target URL, which carries the token.
        logger.warning("Gemini Live relay could not reach Google: %s", type(exc).__name__)
        raise ConnectionError(type(exc).__name__) from exc


@router.websocket("/gemini-live/relay")
async def gemini_live_relay_socket(ws: WebSocket) -> None:
    """One call's relay. Conduit opens this socket with the relay ticket alone —
    its Gemini Live dial carries no dashboard credential — so the ticket, minted
    inside the authenticated token route, is the socket's credential."""
    ticket = take_ticket(ws)
    if ticket is None:
        try:
            _relay_auth_failure_limiter.acquire("")
        except core.TokenError:
            # Past the limit: refused before the accept, as a bare HTTP 403.
            await ws.close(code=RELAY_CLOSE_UNAUTHORIZED)
            return
    # Accepted before refusing: a close before the accept reaches Conduit as a
    # bare HTTP 403, and every refusal below should say why.
    await ws.accept()

    async def refuse(code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await ws.close(code=code, reason=_close_reason(reason))

    if ticket is None:
        await refuse(RELAY_CLOSE_UNAUTHORIZED, "Unknown, expired or used relay ticket")
        return
    key = core._limiter_key(ticket.get("profile"))
    if _relay_open.get(key, 0) >= RELAY_MAX_OPEN_PER_PROFILE or sum(_relay_open.values()) >= RELAY_MAX_OPEN:
        await refuse(RELAY_CLOSE_RATE_LIMITED, "Too many Gemini Live calls are open on this host")
        return
    try:
        upstream = await _connect_google(ticket["websocket_url"], ticket["token"])
    except GoogleRefused as exc:
        logger.warning("Google refused the Gemini Live relay socket: HTTP %s", exc.status)
        code, reason = _google_refusal(exc.status) if exc.status != 0 else (RELAY_CLOSE_REFUSED, "CONDUIT_PUSH_PROXY could not be applied on this Hermes host")
        await refuse(code, reason)
        return
    except Exception as exc:
        await refuse(RELAY_CLOSE_UNREACHABLE, "Could not reach Google")
        return
    _relay_open[key] = _relay_open.get(key, 0) + 1
    logger.info("Gemini Live relay opened: profile=%s model=%s", ticket.get("profile") or "default", ticket["model"])
    try:
        await _relay(ws, refuse, upstream)
    finally:
        remaining = _relay_open.get(key, 1) - 1
        if remaining > 0:
            _relay_open[key] = remaining
        else:
            _relay_open.pop(key, None)


async def _relay(ws: WebSocket, refuse: Any, upstream: Any) -> None:
    """Forward frames both ways until a side closes; close both sockets on every exit."""
    stats = {"client_bytes": 0, "server_bytes": 0, "client_frames": 0, "server_frames": 0}
    opened = time.monotonic()
    last_activity = opened

    def note() -> str:
        return "seconds=%.1f client_frames=%d client_bytes=%d server_frames=%d server_bytes=%d" % (
            time.monotonic() - opened, stats["client_frames"], stats["client_bytes"],
            stats["server_frames"], stats["server_bytes"])

    async def client_to_google() -> None:
        nonlocal last_activity
        while True:
            message = await ws.receive()
            if message.get("type") == "websocket.disconnect":
                return
            text, data = message.get("text"), message.get("bytes")
            size = len(text.encode("utf-8")) if text is not None else len(data or b"")
            if size > RELAY_MAX_CLIENT_FRAME_BYTES:
                raise ValueError("frame too large")
            last_activity = time.monotonic()
            stats["client_bytes"] += size
            stats["client_frames"] += 1
            if text is not None:
                await upstream.send(text)
            elif data is not None:
                await upstream.send(data)

    async def google_to_client() -> None:
        nonlocal last_activity
        async for frame in upstream:
            last_activity = time.monotonic()
            stats["server_frames"] += 1
            if isinstance(frame, str):
                stats["server_bytes"] += len(frame.encode("utf-8"))
                await ws.send_text(frame)
            else:
                stats["server_bytes"] += len(frame)
                await ws.send_bytes(bytes(frame))

    async def idle_watch() -> None:
        while time.monotonic() - last_activity < RELAY_IDLE_S:
            await asyncio.sleep(1.0)

    try:
        from websockets.exceptions import ConnectionClosed
    except ImportError:
        ConnectionClosed = ()  # type: ignore[assignment,misc]

    outbound = asyncio.create_task(client_to_google())
    inbound = asyncio.create_task(google_to_client())
    watchdog = asyncio.create_task(idle_watch())
    try:
        done, _ = await asyncio.wait({outbound, inbound, watchdog}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # Also on cancellation (shutdown): the tasks and the credentialed upstream
        # socket never outlive the handler.
        for task in (outbound, inbound, watchdog):
            task.cancel()
        with contextlib.suppress(Exception):
            await upstream.close()
        await asyncio.gather(outbound, inbound, watchdog, return_exceptions=True)
    outbound_failure = None if outbound.cancelled() else outbound.exception()
    inbound_failure = None if inbound.cancelled() else inbound.exception()
    upstream_gone = isinstance(outbound_failure, ConnectionClosed)
    if watchdog in done and outbound not in done and inbound not in done:
        logger.info("Gemini Live relay idle: %s", note())
        await refuse(1000, "Idle for too long")
        return
    if outbound in done and not upstream_gone:
        if isinstance(outbound_failure, ValueError):
            logger.warning("Gemini Live relay closed, client frame too large: %s", note())
            await refuse(1009, "Frame too large")
        # Otherwise Conduit hung up, or its socket broke: nothing to tell it.
        logger.info("Gemini Live relay closed by Conduit: %s", note())
        return
    if inbound_failure is not None and not isinstance(inbound_failure, ConnectionClosed):
        logger.warning("Gemini Live relay from Google failed: %s %s", type(inbound_failure).__name__, note())
    close_code = getattr(upstream, "close_code", None)
    close_reason = str(getattr(upstream, "close_reason", "") or "")
    code, reason = _forwardable_close(close_code, close_reason)
    logger.info("Gemini Live relay closed by Google: code=%s %s", close_code, note())
    await refuse(code, reason)
