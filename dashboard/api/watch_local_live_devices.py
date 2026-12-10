"""Devices: Watch-started Local Live calls, without the iPhone.

A registered device is one Watch whose Local Live calls this profile answers
on its own. The iPhone registers it once and refreshes it while the app runs:
it hands this profile a device key (32 random bytes), and the profile gives
the Watch the key and takes its SHA-256 to the relay. From then on the Watch
can dial its host directly:

    Watch --sealed call-->  relay  --poll-->  this plugin  --grant-->  relay
    Watch <--sealed answer------------------  (same rid)

The sealed call answers on the relay's held Watch request, so the Watch waits
on one HTTPS round trip instead of waking the iPhone: the answer carries the
call's whole grant (its audio bridge and jobs), exactly as the iPhone's
`localLiveStart` answer would, and the call runs from there as any Watch
Local Live call does.

The device key is long-lived (a day, refreshed) because the Watch must be
able to ask with no iPhone present. The sealing is watch_tools' scheme on its
own labels: HKDF-SHA256 from the device root, ChaCha20-Poly1305 per
direction, every envelope bound to the device id and call rid — so the relay
can neither read a call nor move one to another device.

Devices live in memory: a Hermes restart drops them, the relay keeps each
one until it expires, and a Watch calling into a dropped device meets
`host_offline` and goes on through the iPhone. The iPhone re-registers on
every launch, so the gap ends with the app.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple

from . import core, gemini_qwen_live, local_live, pairing, watch_tools, watch_jobs, watch_local_live

logger = core.logger

DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{22}\Z")
DEVICE_KEY_BYTES = 32
# How long a device lives: long enough to outlast a day away from the app,
# short enough that a lost Watch stops working on its own. The iPhone
# refreshes it on every launch.
DEVICE_TTL_S = 24 * 3600
DEVICE_MAX_CALLS = 200
# A register body carries the whole agent, and instructions alone can run to
# 64,000 chars. Truncated rather than rejected: a 413 would cost the Watch
# its registration every time the persona grows.
DEVICE_AGENT_MAX_INSTRUCTIONS_CHARS = 18_000
DEVICE_AGENT_MAX_TOOLS = 64
# One pending call per device: the relay enforces it (a second tap gets 429
# and routes through the iPhone), so no Python counter duplicates it here.
# The plugin's own wait for one call's answer, kept under the relay's 15 s.
DEVICE_CALL_ANSWER_TIMEOUT_S = 12.0
DEVICE_POLL_WAIT_MS = 25_000
DEVICE_POLL_TIMEOUT_S = DEVICE_POLL_WAIT_MS / 1000 + 10
DEVICE_POLL_BACKOFF_MAX_S = 10.0
# The relay timeout for a register or deliver request, as the grant's.
# Stated outright rather than read off watch_tools: that module imports this
# one, and the constant wouldn't exist yet at import time.
DEVICE_RELAY_TIMEOUT_S = 10.0

_WATCH_SALT = b"conduit-watch-local-live-v1"
_WATCH_INFO = {
    "call": b"conduit-watch-local-live-v1 call watch-to-host",
    "result": b"conduit-watch-local-live-v1 result host-to-watch",
}
_WATCH_AAD_TAG = "conduit-watch-local-live/1"

# The tools one device's calls may carry, and what the phone must send:
# the Local Live grant's shape, minus answer_sessions (a device call answers
# no call from Hermes — the ring path still goes through the iPhone).
DEVICE_GRANT_BODY_KEYS = ("tools", "max_jobs", "job_options", "job_profiles")


class WatchDeviceError(Exception):
    """A device call or registration that can't be opened or built."""


def _b64u(value: bytes) -> str:
    return watch_tools._b64u(value)


def device_keys(secret: bytes) -> Dict[str, bytes]:
    """The device's two directional keys, from its 32-byte root."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return {
        direction: HKDF(algorithm=hashes.SHA256(), length=32, salt=_WATCH_SALT, info=info).derive(secret)
        for direction, info in _WATCH_INFO.items()
    }


def device_aad(direction: str, device_id: str, rid: str) -> bytes:
    return "\n".join([_WATCH_AAD_TAG, direction, f"device={device_id}", f"rid={rid}"]).encode("utf-8")


def seal_device_call(key: bytes, device_id: str, rid: str, payload: Dict[str, Any]) -> Dict[str, str]:
    """The Watch's sealed call — mirrored in Swift for the Watch app."""
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    nonce = os.urandom(12)
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {"n": _b64u(nonce), "ct": _b64u(ChaCha20Poly1305(key).encrypt(nonce, data, device_aad("call", device_id, rid)))}


def open_device_result(key: bytes, device_id: str, rid: str, sealed: Any) -> Dict[str, Any]:
    """The Watch reading the host's answer (mirrored in Swift)."""
    return _open(key, "result", device_id, rid, sealed)


def _open(key: bytes, direction: str, device_id: str, rid: str, sealed: Any) -> Dict[str, Any]:
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    if not isinstance(sealed, dict):
        raise WatchDeviceError("the envelope is malformed")
    nonce_text, ct_text = sealed.get("n"), sealed.get("ct")
    if not isinstance(nonce_text, str) or not watch_tools._WATCH_NONCE.match(nonce_text):
        raise WatchDeviceError("the envelope is malformed")
    if not isinstance(ct_text, str) or not watch_tools._WATCH_CT.match(ct_text):
        raise WatchDeviceError("the envelope is malformed")
    try:
        plain = ChaCha20Poly1305(key).decrypt(watch_tools._unb64u(nonce_text), watch_tools._unb64u(ct_text),
                                             device_aad(direction, device_id, rid))
    except WatchDeviceError:
        raise
    except Exception as error:
        raise WatchDeviceError("the envelope did not verify") from error
    try:
        value = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise WatchDeviceError("the payload is not JSON") from error
    if not isinstance(value, dict):
        raise WatchDeviceError("the payload is not an object")
    return value


def seal_device_result(key: bytes, device_id: str, rid: str, payload: Dict[str, Any]) -> Dict[str, str]:
    """The host's sealed answer to one device call."""
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    nonce = os.urandom(12)
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {"n": _b64u(nonce), "ct": _b64u(ChaCha20Poly1305(key).encrypt(nonce, data, device_aad("result", device_id, rid)))}


def open_device_call(key: bytes, device_id: str, rid: str, sealed: Any) -> Dict[str, Any]:
    """This profile opening the Watch's call."""
    return _open(key, "call", device_id, rid, sealed)


@dataclass
class _WatchDevice:
    """One registered Watch: its key, its profile, and what its calls carry."""

    device_id: str
    profile: Optional[str]
    secret: bytes
    grant_body: Dict[str, Any]
    greeting: Optional[str]
    end_phrases: Tuple[str, ...]
    relay_url: str
    credential: str
    expires_at: float
    closed: threading.Event = field(default_factory=threading.Event)
    # True when a refresh installed a new device under this same id: the
    # id belongs to the newcomer, so this one must not delete it.
    replaced: bool = False

    @property
    def keys(self) -> Dict[str, bytes]:
        return device_keys(self.secret)

    def url(self, suffix: str = "") -> str:
        return f"{self.relay_url}/v1/watch-local-live/devices/{self.device_id}{suffix}"


_DEVICES: Dict[str, _WatchDevice] = {}
_DEVICES_LOCK = threading.Lock()


def _clean_device_body(body: Any) -> Dict[str, Any]:
    """The grant body a device's calls carry: the phone's Local Live set,
    cleaned as open_watch_grant would clean it."""
    if not isinstance(body, dict):
        raise WatchDeviceError("grant_body must be an object")
    tools = body.get("tools")
    if not isinstance(tools, list) or not tools or not all(isinstance(t, str) for t in tools):
        raise WatchDeviceError("tools must be a non-empty list")
    cleaned: Dict[str, Any] = {"tools": list(tools), "audio": True}
    max_jobs = body.get("max_jobs")
    if isinstance(max_jobs, int) and max_jobs > 0:
        cleaned["max_jobs"] = max_jobs
    for key in ("job_options", "job_profiles"):
        value = body.get(key)
        if isinstance(value, (dict, list)) and value:
            cleaned[key] = value
    # The agent is not opaque like the others: its instructions run to
    # 64,000 chars and up to 64 tool schemas travel beside them, so the body
    # is truncated rather than rejected — a persona edit must not cost the
    # Watch its registration.
    agent = body.get("agent")
    if isinstance(agent, dict) and agent:
        cleaned_agent: Dict[str, Any] = {}
        instructions = agent.get("instructions")
        if isinstance(instructions, str) and instructions.strip():
            cleaned_agent["instructions"] = instructions[:DEVICE_AGENT_MAX_INSTRUCTIONS_CHARS]
        tools_setup = agent.get("tools")
        if isinstance(tools_setup, list):
            schemas = [t for t in tools_setup if isinstance(t, dict) and t]
            if schemas:
                cleaned_agent["tools"] = schemas[:DEVICE_AGENT_MAX_TOOLS]
        # A type is kept, not dropped, so a later reader sees the agent was
        # offered rather than never sent.
        if agent.get("type"):
            cleaned_agent["type"] = str(agent["type"])
        if cleaned_agent:
            cleaned["agent"] = cleaned_agent
    # The phone's own voice-approval setting, carried so a device call answers
    # approvals the way an iPhone-started call would (there is no iPhone).
    if isinstance(body.get("voice_approvals"), bool):
        cleaned["voice_approvals"] = body["voice_approvals"]
    return cleaned


def _read_device_state(profile: Optional[str], relay_override: str = "") -> Tuple[str, str]:
    """The device's relay URL and gateway credential, as a grant reads them.
    ``relay_override`` (from the register body) outranks pairing state and env."""
    state = core._load_pairing_state(core._pairing_state_path())
    relay_url = str((state or {}).get("relay_url") or "").rstrip("/")
    credential = str((state or {}).get("credential") or "")
    # TEST OVERRIDE: lets a local relay stand in for the paired one.
    if os.environ.get("CONDUIT_WATCH_DEVICE_RELAY_URL"):
        relay_url = os.environ["CONDUIT_WATCH_DEVICE_RELAY_URL"].rstrip("/")
    if os.environ.get("CONDUIT_WATCH_DEVICE_CREDENTIAL"):
        credential = os.environ["CONDUIT_WATCH_DEVICE_CREDENTIAL"]
    if relay_override:
        relay_url = relay_override.rstrip("/")
    if not state or not state.get("gateway_id") or not credential:
        raise WatchDeviceError("This Hermes profile isn't paired with Conduit notifications")
    relay_urls = pairing._relay_urls()
    try:
        relay_urls.check_request_url(relay_url)
    except relay_urls.RelayURLError as exc:
        raise WatchDeviceError(str(exc))
    return relay_url, credential


def register_device(body: Any, *, profile: Optional[str],
                    relay: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None,
                    start: Optional[Callable[[_WatchDevice], None]] = None,
                    ttl_s: int = DEVICE_TTL_S) -> Dict[str, Any]:
    """Registers (or refreshes) one Watch as a device: its key here, its
    hash on the relay, and a poller that answers its calls."""
    relay = relay or watch_tools._relay_request
    start = start or _start_device_poller
    if not isinstance(body, dict):
        raise WatchDeviceError("Expected a JSON object")
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or not DEVICE_ID_PATTERN.match(device_id):
        raise WatchDeviceError("device_id must be a 22-character base64url id")
    key_text = body.get("device_key")
    try:
        secret = watch_tools._unb64u(key_text) if isinstance(key_text, str) else b""
    except WatchDeviceError:
        secret = b""
    if len(secret) != DEVICE_KEY_BYTES:
        raise WatchDeviceError("device_key must be 32 bytes of base64url")
    grant_body = _clean_device_body(body.get("grant_body"))
    greeting = body.get("greeting")
    end_phrases = body.get("end_phrases")
    if end_phrases is not None and (not isinstance(end_phrases, list)
                                    or not all(isinstance(p, str) for p in end_phrases)):
        raise WatchDeviceError("end_phrases must be a list of strings")
    relay_url, credential = _read_device_state(profile, str(body.get("relay_url") or ""))
    with _DEVICES_LOCK:
        old = _DEVICES.get(device_id)
    # Deliberately not popped or closed yet: a failed POST would otherwise
    # destroy a device that was working fine and leave the Watch calling a
    # record the relay no longer has.
    ttl = int(body.get("ttl_s") or ttl_s)
    try:
        status, response = relay(f"{relay_url}/v1/watch-local-live/devices", "POST", credential, {
            "device_id": device_id,
            "device_key_sha256": hashlib.sha256(secret).hexdigest(),
            "ttl_s": ttl,
            "max_calls": DEVICE_MAX_CALLS,
        }, DEVICE_RELAY_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Registering a Watch device on the relay failed: %s", type(exc).__name__)
        raise WatchDeviceError("Couldn't reach the push relay")
    if status == 404:
        raise WatchDeviceError("The push relay doesn't support Watch devices yet")
    if status == 503 and response.get("error") == "watch_device_capacity":
        raise WatchDeviceError("The push relay is at capacity for Watch devices")
    if status != 201 or response.get("device_id") != device_id:
        raise WatchDeviceError(f"The push relay refused the device ({response.get('error') or status})")
    expires_at = _device_expires_at(response.get("expires_at"), ttl)
    device = _WatchDevice(
        device_id=device_id, profile=profile, secret=secret, grant_body=grant_body,
        greeting=greeting if isinstance(greeting, str) and greeting else None,
        end_phrases=tuple(end_phrases) if isinstance(end_phrases, list) else (),
        relay_url=relay_url, credential=credential, expires_at=expires_at,
    )
    with _DEVICES_LOCK:
        replaced = _DEVICES.pop(device_id, None)
        _DEVICES[device_id] = device
    if replaced is not None:
        # The relay's own create() already closed the old record, so the old
        # poller must not DELETE it on exit: that id belongs to this device
        # now, and a late delete would close the fresh one.
        replaced.replaced = True
        replaced.closed.set()
    try:
        start(device)
    except Exception as exc:  # noqa: BLE001 — no thread to spare
        logger.warning("Starting the Watch device poller failed: %s", type(exc).__name__)
        with _DEVICES_LOCK:
            if _DEVICES.get(device_id) is device:
                del _DEVICES[device_id]
        device.closed.set()
        _close_device_on_relay(device, relay)
        raise WatchDeviceError("This host couldn't start answering device calls")
    return {
        "device_id": device_id,
        "device_key": _b64u(secret),
        "relay_url": relay_url,
        "expires_at": gemini_timestamp(expires_at),
    }


def gemini_timestamp(monotonic_expires_at: float) -> str:
    """A monotonic deadline as an ISO timestamp, as the grants answer theirs."""
    remaining = max(0.0, monotonic_expires_at - time.monotonic())
    return gemini_qwen_live._timestamp(datetime.now(timezone.utc) + timedelta(seconds=remaining))


def _device_expires_at(relay_expires_at: Any, ttl_s: int) -> float:
    ttl = float(ttl_s)
    if not isinstance(relay_expires_at, str):
        return time.monotonic() + ttl
    try:
        expires = datetime.fromisoformat(relay_expires_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return time.monotonic() + ttl
    if expires.tzinfo is None:
        return time.monotonic() + ttl
    remaining = (expires - datetime.now(timezone.utc)).total_seconds()
    return time.monotonic() + (min(ttl, remaining) if remaining > 0 else ttl)


def revoke_device(device_id: Any, *, relay: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None) -> Dict[str, Any]:
    relay = relay or watch_tools._relay_request
    if not isinstance(device_id, str) or not DEVICE_ID_PATTERN.match(device_id):
        raise WatchDeviceError("device_id must be a 22-character base64url id")
    with _DEVICES_LOCK:
        device = _DEVICES.pop(device_id, None)
    if device is None:
        return {"revoked": False}
    device.closed.set()
    _close_device_on_relay(device, relay)
    return {"revoked": True}


def _close_device_on_relay(device: _WatchDevice,
                          relay: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None) -> None:
    relay = relay or watch_tools._relay_request
    try:
        relay(device.url(), "DELETE", device.credential, None, DEVICE_RELAY_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 — it expires there anyway
        logger.info("Closing a Watch device on the relay failed: %s", type(exc).__name__)


# --- Answering device calls -----------------------------------------------------


def answer_device_call(device: _WatchDevice, call: Dict[str, Any],
                       relay: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None,
                       open_grant: Optional[Callable[..., Dict[str, Any]]] = None) -> bool:
    """One device call: open its grant and post the sealed answer. True when
    the answer reached the relay (the Watch may still have timed out)."""
    relay = relay or watch_tools._relay_request
    open_grant = open_grant or watch_tools.open_watch_grant
    rid = call.get("rid")
    if not isinstance(rid, str) or not DEVICE_ID_PATTERN.match(rid):
        return False
    keys = device.keys
    try:
        payload = open_device_call(keys["call"], device.device_id, rid, {"n": call.get("n"), "ct": call.get("ct")})
    except WatchDeviceError as exc:
        logger.info("A Watch device call didn't open: %s", exc)
        return False
    session = _device_session(device, payload, open_grant)
    sealed = seal_device_result(keys["result"], device.device_id, rid, session)
    try:
        status, _ = relay(device.url(f"/results/{rid}"), "POST", device.credential,
                         {"n": sealed["n"], "ct": sealed["ct"]}, DEVICE_RELAY_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 — the Watch meets host_timeout and falls back
        logger.info("A Watch device answer didn't reach the relay: %s", type(exc).__name__)
        return False
    return status == 200


def _device_session(device: _WatchDevice, payload: Dict[str, Any],
                    open_grant: Callable[..., Dict[str, Any]]) -> Dict[str, Any]:
    """The answer to one call: the session the iPhone would have sent, built
    here. A grant the host can't open still answers, with the refusal inside,
    so the Watch learns why instead of timing out."""
    body = dict(device.grant_body)
    profile = device.profile
    # A call may name another of the user's profiles (Home's other bots).
    # Only a well-formed name counts: a leaked device key then reaches the
    # profiles on this home, never a path or a name Hermes can't resolve.
    named = payload.get("profile")
    if isinstance(named, str) and watch_jobs._WATCH_PROFILE_NAME.fullmatch(named.strip()):
        profile = named.strip()
    try:
        # The iPhone refuses a second call the same way; with no iPhone in
        # the loop the host must notice it, or two sessions open at once.
        # A reservation counts too: this Watch's call hasn't registered yet,
        # and a second one would meet "busy" rather than a clean 409.
        if (local_live._local_live_active_call(profile or "") is not None
                or local_live._local_live_reserved(profile or "")):
            return {"ok": False, "status": 409, "error": "A Local Live call is already running"}
        local_live._local_live_reserve(profile or "")
        try:
            grant = open_grant(body, profile=profile)
        except Exception:
            # No call is coming to claim it.
            local_live._local_live_release(profile or "")
            raise
        return {"ok": True, "grant": grant, "greeting": device.greeting, "end_phrases": list(device.end_phrases)}
    except core.TokenError as exc:
        return {"ok": False, "status": exc.status, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — the Watch falls back to the iPhone
        logger.warning("A Watch device call couldn't open its grant: %s", type(exc).__name__)
        return {"ok": False, "status": 503, "error": "The host couldn't open the call's grant"}


def poll_watch_device(device: _WatchDevice,
                      relay: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None,
                      submit: Optional[Callable[[Callable[[], Any]], Any]] = None,
                      open_grant: Optional[Callable[..., Dict[str, Any]]] = None,
                      clock: Callable[[], float] = time.monotonic) -> None:
    """Answers the device's calls until it closes, expires or the relay drops it."""
    relay = relay or watch_tools._relay_request
    submit = submit or (lambda fn: watch_tools._watch_executor.submit(fn))
    backoff = 1.0
    tell_relay = True
    try:
        while not device.closed.is_set() and clock() < device.expires_at:
            try:
                status, body = relay(device.url("/calls?wait_ms=25000"), "GET", device.credential,
                                     None, DEVICE_POLL_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 — retried; the device expires anyway
                logger.info("Watch device poll failed (%s); retrying in %ss", type(exc).__name__, backoff)
                device.closed.wait(backoff)
                backoff = min(backoff * 2, DEVICE_POLL_BACKOFF_MAX_S)
                continue
            if status in (401, 404, 410):
                tell_relay = False
                return
            if status != 200:
                device.closed.wait(backoff)
                backoff = min(backoff * 2, DEVICE_POLL_BACKOFF_MAX_S)
                continue
            backoff = 1.0
            calls = body.get("calls")
            for call in calls if isinstance(calls, list) else []:
                submit(lambda call=call: answer_device_call(device, call, relay, open_grant))
    finally:
        # A replaced device's id now belongs to its successor on the relay,
        # so this poller leaving must not delete it.
        if tell_relay and not device.replaced:
            _close_device_on_relay(device, relay)


def _start_device_poller(device: _WatchDevice) -> None:
    threading.Thread(target=poll_watch_device, args=(device,), name="conduit-watch-device-poll", daemon=True).start()


def device_count() -> int:
    with _DEVICES_LOCK:
        return len(_DEVICES)
