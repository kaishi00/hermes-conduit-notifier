"""A guest's notifications (guest access, stage 3).

A guest's device pairs with the owner's push relay as any phone does, but
the pairing is the guest's: ``guest.push`` hands the owner a pairing code, the
relay it was made at and the device's end-to-end key. The owner claims the
code (``claim``) and keeps the pairing on that device's record
(``guest_records.Device.push``), never in the profile's pairing files, so an
owner's notification never reaches a guest and a guest's never reaches
another guest. A guest push is an ordinary event (``events.push_event``)
naming the chat, the bot and ``guest``, the owner's guest inbox, so the
guest's app opens the guest chat it's for; it always goes sealed, and a
device without a key gets none.

Pushes go from a worker thread after the close (or the prompt) went over
the lane, and never delay or fail it. A pairing the relay refuses (401, 403,
404) is dropped from the device only when that device still holds the
refused credential (a late refusal of an old pairing never clears a newer
one). Revoke, Leave and Remove device delete each pairing at the relay
(``forget``) and drop it whatever the relay said.
Stage 3 rotates no key: a device sends ``guest.push`` again for a new one.
"""

from __future__ import annotations

import hashlib
import http.client
import logging
import socket
import ssl
import threading
import urllib.error
from typing import Any, Optional

from . import client, e2e, events, guest_records, relay_urls

logger = logging.getLogger(__name__)

TIMEOUT_S = 15.0
FORGET_TIMEOUT_S = 5.0
# The relay answers a pairing it no longer has with one of these.
_GONE = frozenset({401, 403, 404})


class GuestPushError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _allowed_bases() -> set[str]:
    """The relays a guest's device may pair through: Conduit's own, and the one the owner pairs with."""
    bases = {relay_urls.check_claim_base(client.DEFAULT_RELAY_URL)}
    try:
        state = client.load_state() or {}
        if state.get("relay_url"):
            bases.add(relay_urls.check_claim_base(state["relay_url"]))
    except Exception:  # noqa: BLE001 — no pairing of the owner's here: Conduit's relay only
        pass
    return bases


def claim(request: dict, *, owner: str) -> dict:
    """Claims the device's pairing code at its relay and returns the device's
    ``push`` (``{installation_id, gateway_id, credential, relay_url, e2e}``),
    writing no pairing file. Raises GuestPushError ``relay_refused`` (a relay
    off the list, or one that refused the code) or ``unavailable``."""
    try:
        base = relay_urls.check_claim_base(request["relay_url"])
    except ValueError:
        raise GuestPushError("relay_refused") from None
    if base not in _allowed_bases():
        raise GuestPushError("relay_refused")
    name = (f"{owner}'s guest access" if owner else "Guest access")[:80]
    try:
        body = client._request(f"{base}/v1/pairings/claim", method="POST",
                               payload={"pairing_code": request["code"], "gateway_name": name}, timeout=TIMEOUT_S)
    except client.RelayRejected as exc:
        logger.info("A guest's push pairing was refused by the relay (%s)", exc.status)
        raise GuestPushError("relay_refused") from None
    except Exception as exc:  # noqa: BLE001 — the relay didn't answer: the device asks again
        logger.info("A guest's push pairing didn't reach the relay (%s)", type(exc).__name__)
        raise GuestPushError("unavailable") from None
    if not isinstance(body, dict) or not all(isinstance(body.get(key), str) and body[key]
                                             for key in ("credential", "installation_id")):
        raise GuestPushError("unavailable")
    if body["installation_id"] != request["installation_id"]:
        raise GuestPushError("relay_refused")  # a code that isn't this device's
    return {"installation_id": body["installation_id"], "gateway_id": str(body.get("gateway_id") or ""),
            "credential": body["credential"], "relay_url": relay_urls.paired_relay_url(body.get("relay_url"), base),
            "e2e": {"kid": request["e2e"]["kid"], "secret": request["e2e"]["secret"]}}


def event_for(kind: str, *, turn_id: str, chat_id: str, bot: str, bot_name: str, title: str, body: str,
              inbox: str, level: Optional[str] = None, slot: str = "") -> dict:
    """The event one guest push sends: the chat, the bot and the owner's guest inbox, never a host path."""
    identifier = hashlib.sha256(f"guest:{inbox}:{turn_id}:{kind}".encode("utf-8")).hexdigest()[:32]
    event = events.push_event(kind, identifier=identifier, session_id=chat_id, profile=bot, profile_name=bot_name,
                              title=title, body=body, level=level, slot=slot)
    event["guest"] = inbox
    return event


def send(loop: Any, guest: guest_records.Guest, event: dict) -> Optional[threading.Thread]:
    """Sends ``event`` to each of ``guest``'s devices with a pairing and a key, from a worker thread.
    None when no device has one."""
    targets = [device for device in guest.devices if isinstance(device.push, dict) and device.push.get("e2e")]
    if not targets:
        return None

    def run() -> None:
        for device in targets:
            send_one(loop, guest.id, device, event)

    worker = threading.Thread(target=run, name="conduit-guest-push", daemon=True)
    worker.start()
    return worker


def _state(push: dict) -> dict:
    return {"credential": push["credential"], "relay_url": push["relay_url"],
            "installation_id": push["installation_id"], "gateway_id": push.get("gateway_id") or "",
            "e2e": push["e2e"]}


def send_one(loop: Any, guest_id: str, device: guest_records.Device, event: dict) -> Optional[bool]:
    """Sends ``event`` to one device. Worth sending again when it's False, it
    didn't go, or None: nobody knows, for no answer came and it may show yet.
    The relay sends one that went already only once."""
    state = _state(device.push)
    try:
        relay_urls.check_request_url(f"{state['relay_url'].rstrip('/')}/v1/events")
        client._post_outgoing(state, lambda: client.build_outgoing(event, state), TIMEOUT_S)
    except client.RelayRejected as exc:
        logger.info("A guest's push was refused (%s)", exc.status)
        if exc.status in _GONE:
            try:
                loop.records.drop_push(guest_id, device.id, state["credential"])
            except Exception as error:  # noqa: BLE001 — the next refusal drops it then
                logger.info("A refused guest pairing not dropped (%s)", type(error).__name__)
            return True
        # Something in front of the relay gave up on it, or the relay on Apple.
        unknown = exc.status >= 500 and (not exc.from_relay or exc.detail == "apns_unreachable")
        return None if unknown else False
    except Exception as exc:  # noqa: BLE001 — a push never fails the turn
        logger.info("A guest's push didn't go (%s)", type(exc).__name__)
        return None if _may_have_gone(exc) else False
    return True


def _may_have_gone(exc: Exception) -> bool:
    """Whether the relay may have it: the connection broke or ran out of time, but was never refused."""
    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(cause, (e2e.E2EError, relay_urls.RelayURLError, ConnectionRefusedError, socket.gaierror,
                          ssl.SSLCertVerificationError)):
        return False  # each ends it before anything is sent
    return isinstance(cause, (OSError, http.client.HTTPException, ValueError)) or cause is not exc


def forget(device: guest_records.Device) -> None:
    """Deletes the device's pairing at its relay, best effort."""
    push = device.push if isinstance(device.push, dict) else None
    if not push or not push.get("credential"):
        return
    try:
        url = relay_urls.check_request_url(f"{str(push.get('relay_url') or '').rstrip('/')}/v1/gateways/current")
        client._request(url, method="DELETE", credential=push["credential"], timeout=FORGET_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 — the pairing goes from the record either way
        logger.info("A guest's push pairing not deleted at the relay (%s)", type(exc).__name__)
