"""The rooms mailbox's client, for Linked Rooms (designs/cross-owner-agents; protocol v1 in mailbox/README.md).

An installation reads its own inbox with requests signed by its identity's
key (``Mailbox``), and leaves envelopes in a linked installation's inbox with
the send token that installation gave it (``send``). The mailbox holds only
sealed envelopes (room_envelope.py). Requests go out with urllib through the
host's proxy settings, as the push relay's do, and never follow a redirect:
a signature is for one host and path, and a send token is for one mailbox.
A send to a mailbox someone else named looks its host name up first, and
one that points at this computer or a private network is refused.

A refused owner request whose answer is dated far from this host's clock is
reported as the clock (``clock_off``), not as a dead link (review focus 3).
Nothing here imports the rest of the plugin but room_identity.py and
sealing.py.
"""

from __future__ import annotations

import base64
import binascii
import email.utils
import hashlib
import http.client
import io
import ipaddress
import json
import logging
import math
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from . import push_proxy, room_identity, sealing

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://rooms.milim.dev"
# How far an owner request's time may be from the mailbox's (mailbox/src/auth.mjs).
SIGNATURE_WINDOW_S = 300
# A refusal from a mailbox whose clock is this far from this host's is the
# clock's: past the window, less what a slow request might take.
CLOCK_SLACK_S = SIGNATURE_WINDOW_S - 30
MAX_WAIT_S = 25
TIMEOUT_S = 15.0
# The mailbox stops a page at 1 MB of envelopes, and protocol v1's are at most
# 256 KB, so a read's answer is at most about 1.4 MB in base64 however many
# large envelopes are waiting.
MAX_ANSWER_BYTES = 4 * 1024 * 1024
MAX_REFUSAL_BYTES = 4096
ACK_MAX_SEQS = 100
# How long a host name's addresses are kept: the mailbox costs about one lookup a host in this time, however
# many guests stream through it (a lookup for each call once made a host's DNS server refuse everything).
DNS_TTL_S = 300
# A kept connection idle this long is closed rather than tried: the mailbox's Node server closes an idle one
# after 5 s, and trying it only to find it closed would cost a call and a retry.
KEPT_IDLE_S = 4.0
# Connections a thread keeps at once (a link's mailbox is someone else's choice of host).
MAX_KEPT = 8

SENDER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
INBOX_ID = re.compile(r"^[A-Za-z0-9_-]{43}\Z")
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
SEND_TOKEN = re.compile(r"^[\x21-\x7e]{1,512}\Z")
# The mailbox's own MAILBOX_REGISTRATION_TOKEN rule.
REGISTRATION_TOKEN = re.compile(r"^[\x21-\x7e]{16,256}\Z")
_CODE = re.compile(r"^[a-z_]{1,64}\Z")
_NUMERIC_LABEL = re.compile(r"^(?:\d+|0[xX][0-9A-Fa-f]*)\Z")

_MESSAGES = {
    "unauthorized": "The mailbox didn't accept this request's signature or send token",
    "rate_limited": "The mailbox is busy; it takes requests again in a minute",
    "inbox_full": "The other installation's inbox is full until its Hermes reads it",
    "sender_backlog": "The other installation hasn't read what this one already sent; it can take more once it does",
    "too_many_waiters": "Too many reads are waiting at the mailbox; try again soon",
    "envelope_too_large": "That's more than the mailbox takes in one envelope (256 KB)",
    "payload_too_large": "That request is more than the mailbox takes",
    "registration_closed": "This mailbox makes inboxes only for installations that have its registration token",
    "mailbox_full": "The mailbox is out of space for now",
    "not_found": "The mailbox doesn't have that",
    "token_in_use": "Another link of this inbox has that send token",
    "too_many_senders": "This inbox has as many links as the mailbox allows",
}
RETRYABLE_STATUSES = frozenset({429, 502, 503, 504, 507})
_RETRYABLE_STATUSES = RETRYABLE_STATUSES


class MailboxError(Exception):
    def __init__(self, code: str, message: str, status: int = 0, server_time: Optional[float] = None,
                 retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        # The answer's Date, for telling a skewed clock from a refusal.
        self.server_time = server_time
        # Seconds the answer asked to wait before trying again (Retry-After), capped; None without one.
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        """Whether the same request may work later without anything changed."""
        return self.code in ("unreachable", "bad_answer", "clock_off") or self.status in _RETRYABLE_STATUSES


@dataclass(frozen=True)
class Delivered:
    seq: int
    sender: str
    received_at: int
    body: bytes
    # How long it waited at the mailbox by the mailbox's clock: the read's
    # Date less ``received_at``, or None when the read had no Date.
    age: Optional[int] = None


def base_url(value: Any) -> str:
    """``value`` as a mailbox URL: https at the root of an ASCII host name,
    or http only on this host (tests, a mailbox run beside Hermes). Raises
    MailboxError("bad_url") for anything else."""
    refused = MailboxError("bad_url", "A mailbox's URL is https://, with nothing after its host name (like "
                                      f"{DEFAULT_URL}), or http:// only on this host")
    if not isinstance(value, str) or len(value) > 2048 or "?" in value or "#" in value or not value.isascii():
        raise refused
    try:
        parts = urllib.parse.urlsplit(value.strip())
        port = parts.port
    except ValueError:
        raise refused from None
    host = parts.hostname
    if parts.scheme not in ("https", "http") or not host or parts.username is not None \
            or parts.password is not None or parts.path not in ("", "/") or port == 0:
        raise refused
    canonical = _canonical_host(host)
    if canonical is None or (parts.scheme == "http" and not _on_this_host(canonical)):
        raise refused
    return f"{parts.scheme}://{_host_and_port(parts.scheme, canonical, port)}"


def url_host(url: str) -> str:
    """The host an owner signs: as a URL parser gives it, lowercase, with
    the port only when it isn't the scheme's."""
    parts = urllib.parse.urlsplit(url)
    canonical = _canonical_host(parts.hostname or "")
    if canonical is None:
        raise MailboxError("bad_url", f"{url} has no host this plugin can sign")
    return _host_and_port(parts.scheme, canonical, parts.port)


def signed_string(method: str, host: str, target: str, ts: int, nonce: str, body: bytes) -> bytes:
    digest = sealing.b64u(hashlib.sha256(bytes(body)).digest())
    return f"mailbox-v1\n{method}\n{host}\n{target}\n{ts}\n{nonce}\n{digest}".encode("utf-8")


def owner_authorization(identity: room_identity.Identity, method: str, host: str, target: str, body: bytes, *,
                        ts: int, nonce: Optional[str] = None) -> str:
    # Ed25519 signs the same bytes the same way, so a fresh nonce is what
    # keeps a retry, or a second poll in one second, from reading as a replay.
    nonce = nonce if nonce is not None else sealing.b64u(secrets.token_bytes(18))
    signature = sealing.b64u(identity.sign(signed_string(method, host, target, ts, nonce, body)))
    return f"Mailbox-Ed25519 ts={ts},nonce={nonce},sig={signature}"


def token_sha256(token: str) -> str:
    return sealing.b64u(hashlib.sha256(token.encode("utf-8")).digest())


def new_token() -> str:
    return sealing.b64u(secrets.token_bytes(32))


class Mailbox:
    """This installation's own inbox at the mailbox at ``url``."""

    def __init__(self, url: str, identity: room_identity.Identity, *, registration_token: Optional[str] = None,
                 clock: Callable[[], float] = time.time, timeout: float = TIMEOUT_S) -> None:
        self.url = base_url(url)
        self.host = url_host(self.url)
        self.identity = identity
        self.registration_token = registration_token
        self.clock = clock
        self.timeout = timeout

    @property
    def _inbox_path(self) -> str:
        return f"/v1/inboxes/{self.identity.inbox}"

    def register(self) -> dict[str, Any]:
        """Makes the inbox, or confirms it: ``{inbox, limits, created}``."""
        if self.registration_token and not REGISTRATION_TOKEN.match(self.registration_token):
            raise MailboxError("bad_request", "a registration token is 16 to 256 printable ASCII characters, "
                                              "with no spaces")
        headers = {"Mailbox-Registration": self.registration_token} if self.registration_token else None
        status, answer, _ = self._owner("POST", "/v1/inboxes", {"key": sealing.b64u(self.identity.signing_public)},
                                        headers=headers)
        limits = answer.get("limits")
        if answer.get("inbox") != self.identity.inbox or not isinstance(limits, dict):
            raise MailboxError("bad_answer", f"The mailbox at {self.host} answered a registration oddly")
        return {"inbox": self.identity.inbox, "limits": limits, "created": status == 201}

    def info(self) -> dict[str, Any]:
        return self._owner("GET", self._inbox_path)[1]

    def delete(self) -> None:
        self._owner("DELETE", self._inbox_path)

    def put_sender(self, sender: str, token: str) -> None:
        """Lets whoever holds ``token`` leave envelopes here as ``sender``."""
        _check_sender(sender)
        if not isinstance(token, str) or not SEND_TOKEN.match(token):
            raise MailboxError("bad_request", "a send token is 1 to 512 printable ASCII characters")
        self._owner("PUT", f"{self._inbox_path}/senders/{sender}", {"token_sha256": token_sha256(token)})

    def delete_sender(self, sender: str) -> bool:
        """Removes the sender with what it left; False when there was none."""
        _check_sender(sender)
        try:
            self._owner("DELETE", f"{self._inbox_path}/senders/{sender}")
        except MailboxError as exc:
            if exc.code == "not_found":
                return False
            raise
        return True

    def senders(self) -> list[dict[str, Any]]:
        senders = self._owner("GET", f"{self._inbox_path}/senders")[1].get("senders")
        if not isinstance(senders, list) or not all(isinstance(row, dict) for row in senders):
            raise MailboxError("bad_answer", f"The mailbox at {self.host} answered a list of senders oddly")
        return senders

    def fetch(self, after: int = 0, limit: int = 50, wait: int = 0) -> tuple[list[Delivered], int]:
        """Envelopes after seq ``after``, oldest first, and the seq to read
        after next. With ``wait`` (seconds, at most 25), an empty inbox
        holds the request until an envelope arrives or the wait ends. Each
        says how long it waited there by the mailbox's clock (``age``)."""
        if not _whole(after) or not _whole(limit) or limit < 1 or not _whole(wait):
            raise MailboxError("bad_request", "a read takes whole numbers: the seq to read after, a limit of 1 "
                                              "or more and the seconds to wait")
        wait = min(wait, MAX_WAIT_S)
        target = f"{self._inbox_path}/envelopes?after={after}&limit={limit}"
        if wait:
            target += f"&wait={wait}"
        # A wait holds its connection for the whole wait, so it keeps one apart from the calls that follow it.
        _, answer, read_at = self._owner("GET", target, timeout=self.timeout + wait, slot="poll" if wait else "")
        rows, following = answer.get("envelopes"), answer.get("next")
        if not isinstance(rows, list) or not _whole(following):
            raise MailboxError("bad_answer", f"The mailbox at {self.host} answered a read oddly")
        return [_delivered(row, self.host, read_at) for row in rows], following

    def ack(self, through: Optional[int] = None, seqs: Optional[Iterable[int]] = None) -> int:
        """Deletes the envelopes up to and including ``through``, and those
        in ``seqs``: how many it deleted."""
        body: dict[str, Any] = {}
        if through is not None:
            body["through"] = through
        if seqs is not None:
            body["seqs"] = list(seqs)
        valid_through = through is None or _whole(through)
        valid_seqs = seqs is None or (1 <= len(body["seqs"]) <= ACK_MAX_SEQS
                                      and all(_whole(seq) and seq > 0 for seq in body["seqs"]))
        if not body or not valid_through or not valid_seqs:
            raise MailboxError("bad_request", "an ack names a whole number to delete through, or 1 to "
                                              f"{ACK_MAX_SEQS} seqs of 1 or more")
        deleted = self._owner("POST", f"{self._inbox_path}/ack", body)[1].get("deleted")
        if not _whole(deleted):
            raise MailboxError("bad_answer", f"The mailbox at {self.host} answered an ack oddly")
        return deleted

    def _owner(self, method: str, target: str, payload: Optional[dict] = None, *,
               headers: Optional[dict[str, str]] = None, timeout: Optional[float] = None,
               slot: str = "") -> tuple[int, dict, Optional[float]]:
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        for attempt in range(2):
            ts = int(self.clock())
            request_headers = {"Authorization": owner_authorization(self.identity, method, self.host, target, body,
                                                                    ts=ts)}
            if payload is not None:
                request_headers["Content-Type"] = "application/json"
            request_headers.update(headers or {})
            try:
                return _request(self.url + target, method, body if payload is not None else None, request_headers,
                                self.timeout if timeout is None else timeout, self.host, slot, resign=attempt == 0)
            except _StaleConnection:
                continue  # signed again, with a new time and nonce, on a fresh connection
            except MailboxError as exc:
                if exc.status == 401 and exc.server_time is not None and abs(exc.server_time - ts) > CLOCK_SLACK_S:
                    raise MailboxError("clock_off", _clock_off(exc.server_time - ts), 401, exc.server_time) from None
                raise
        raise AssertionError("unreachable")  # the second attempt never raises _StaleConnection


def send(url: str, inbox: str, token: str, body: bytes, idempotency_key: Optional[str] = None, *,
         own: Optional[str] = None, timeout: float = TIMEOUT_S) -> int:
    """Leaves ``body`` in a linked installation's inbox with the send token
    it gave this one: when the mailbox drops it if it isn't read. Sending
    again with the same ``idempotency_key`` while the first is waiting
    stores no copy. A mailbox other than ``own``, this installation's, is
    one someone else named: refused (``bad_url``) when its host name points
    at this computer or a private network."""
    base = base_url(url)
    if not isinstance(inbox, str) or not INBOX_ID.match(inbox):
        raise MailboxError("bad_request", "an inbox id is 43 base64url characters")
    if not isinstance(token, str) or not SEND_TOKEN.match(token):
        raise MailboxError("bad_request", "a send token is 1 to 512 printable ASCII characters")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"}
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_KEY.match(idempotency_key):
            raise MailboxError("bad_request", "an idempotency key is 1 to 128 letters, digits, _ . : or -")
        headers["Idempotency-Key"] = idempotency_key
    host = url_host(base)
    if base != own:
        _check_public(base, host)
    expires_at = _request(f"{base}/v1/inboxes/{inbox}/envelopes", "POST", bytes(body), headers, timeout,
                          host, once=idempotency_key is None)[1].get("expires_at")
    if not _whole(expires_at):
        raise MailboxError("bad_answer", f"The mailbox at {host} answered a send oddly")
    return expires_at


# --- Helpers ---------------------------------------------------------------------


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_lookup = socket.getaddrinfo
_resolved: dict[tuple[str, int], tuple[float, list]] = {}
_resolved_lock = threading.Lock()
_RESOLVED_MAX = 64


class _Flight:
    """One host's lookup in flight: waiters share its addresses or its error."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.found: Optional[list] = None
        self.error: Optional[BaseException] = None


_resolving: dict[tuple[str, int], _Flight] = {}


def _put_resolved(key: tuple[str, int], expires: float, found: list, now: float) -> None:
    """Keeps one host's lookup, evicting expired entries first and then the
    soonest-expiring one while the cache is full (never growing past the cap)."""
    if key not in _resolved and len(_resolved) >= _RESOLVED_MAX:
        for old in [old for old, (exp, _) in _resolved.items() if exp <= now]:
            del _resolved[old]
        while len(_resolved) >= _RESOLVED_MAX:
            oldest = min(_resolved, key=lambda old: _resolved[old][0])
            del _resolved[oldest]
    _resolved[key] = (expires, found)


def _resolve(host: str, port: int) -> list:
    """``host``'s addresses as getaddrinfo gives them, kept ``DNS_TTL_S``. An address given as a number needs no
    lookup. A failed lookup is raised and not kept. One lookup runs at a time per host, so concurrent calls
    wait for it rather than asking DNS again."""
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        ip = None
    if ip is not None:
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (host, port, 0, 0) if ip.version == 6 else (host, port))]
    key = (host, port)
    while True:
        with _resolved_lock:
            now = time.monotonic()
            kept = _resolved.get(key)
            if kept is not None and kept[0] > now:
                return kept[1]
            flight = _resolving.get(key)
            if flight is None:
                flight = _Flight()
                _resolving[key] = flight
                leader = True
            else:
                leader = False
        if not leader:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            if flight.found is not None:
                return flight.found
            continue  # the leader went away without a result: try again
        try:
            found = _lookup(host, port, type=socket.SOCK_STREAM)
        except BaseException as exc:
            flight.error = exc
            with _resolved_lock:
                if _resolving.get(key) is flight:
                    del _resolving[key]
            flight.done.set()
            raise
        with _resolved_lock:
            _put_resolved(key, time.monotonic() + DNS_TTL_S, found, time.monotonic())
            if _resolving.get(key) is flight:
                del _resolving[key]
        flight.found = found
        flight.done.set()
        return found


def _connect(address: tuple[str, int], timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
             source_address: Any = None) -> socket.socket:
    host, port = address
    failure: Optional[OSError] = None
    for family, kind, proto, _, target in _resolve(host, port):
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(target)
            return sock
        except OSError as error:
            failure = error
            if sock is not None:
                sock.close()
    # None of what was kept worked: look the name up afresh next time.
    with _resolved_lock:
        _resolved.pop((host, port), None)
    raise failure or OSError(f"no address for {host}")


class _CachedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _connect


class _CachedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _connect


# What a closed kept connection raises: the call may go again on a new one. A timeout isn't one of these.
_CLOSED = (ConnectionError, http.client.RemoteDisconnected, http.client.CannotSendRequest, ssl.SSLEOFError,
           ssl.SSLZeroReturnError)


class _Kept(threading.local):
    def __init__(self) -> None:
        # (scheme, host, tunnelled host, slot) -> (connection, when it was last used)
        self.connections: dict[tuple, tuple[http.client.HTTPConnection, float]] = {}


_kept = _Kept()


def _forget_connections() -> None:
    """Closes this thread's kept connections and drops the kept addresses."""
    for connection, _ in _kept.connections.values():
        connection.close()
    _kept.connections.clear()
    with _resolved_lock:
        _resolved.clear()
        _resolving.clear()


class _StaleConnection(Exception):
    """A kept connection closed before it answered a request the mailbox won't take twice (an owner-signed one):
    the caller signs it again rather than resending it."""


class _KeptConnections:
    """Opens a request on a connection this thread kept from its last call to the same host (through the same
    proxy), as urllib does not: it makes a connection, with a lookup, for every call. The answer is read whole,
    so the connection is free again at once; a long poll's ``conduit_slot`` keeps it a connection of its own.
    A connection found closed when a kept one is used is replaced, once: the request goes again with its own
    headers, an Idempotency-Key among them."""

    connection_class: type = _CachedHTTPConnection

    def _kept_open(self, req: urllib.request.Request) -> Any:
        host = req.host
        if not host:
            raise urllib.error.URLError("no host given")
        headers = dict(req.unredirected_hdrs)
        headers.update({key: value for key, value in req.headers.items() if key not in headers})
        headers = {name.title(): value for name, value in headers.items()}
        tunnel_headers = {}
        if req._tunnel_host and "Proxy-Authorization" in headers:
            tunnel_headers["Proxy-Authorization"] = headers.pop("Proxy-Authorization")
        key = (req.type, host, req._tunnel_host, getattr(req, "conduit_slot", ""))
        kept = _kept.connections.pop(key, None)
        connection = None
        if kept is not None:
            if time.monotonic() - kept[1] <= KEPT_IDLE_S:
                connection = kept[0]
                connection.timeout = req.timeout
                if connection.sock is not None:
                    connection.sock.settimeout(req.timeout)
            else:
                kept[0].close()
        reused = connection is not None
        broken = False
        while True:
            if connection is None:
                connection = self.connection_class(host, timeout=req.timeout)
                if req._tunnel_host:
                    connection.set_tunnel(req._tunnel_host, headers=tunnel_headers)
            try:
                try:
                    connection.request(req.get_method(), req.selector, req.data, headers,
                                       encode_chunked=req.has_header("Transfer-encoding"))
                except OSError as error:
                    raise urllib.error.URLError(error) from None
                answer = connection.getresponse()
                refused = not 200 <= answer.status < 300
                limit = MAX_REFUSAL_BYTES if refused else MAX_ANSWER_BYTES
                # Only a refusal's first bytes are read, so an error page can't cost a whole answer.
                try:
                    body = answer.read(limit + 1)
                except (OSError, http.client.HTTPException) as error:
                    if not refused:
                        raise
                    # The refusal's status and headers came: a page cut short keeps them, and nothing is resent.
                    body = getattr(error, "partial", b"")
                    broken = True
            except BaseException as error:
                connection.close()
                cause = error.reason if isinstance(error, urllib.error.URLError) else error
                if reused and isinstance(cause, _CLOSED):
                    if getattr(req, "conduit_resign", False):
                        raise _StaleConnection() from None
                    if getattr(req, "conduit_once", False):
                        raise  # a send with no Idempotency-Key may have been stored: the caller decides
                    connection, reused = None, False
                    continue
                raise
            break
        if broken or answer.will_close or len(body) > limit or answer.length:
            connection.close()
        else:
            _kept.connections[key] = (connection, time.monotonic())
            while len(_kept.connections) > MAX_KEPT:
                _kept.connections.pop(next(iter(_kept.connections)))[0].close()
        result = urllib.response.addinfourl(io.BytesIO(body), answer.headers, req.get_full_url(), answer.status)
        result.msg = answer.reason
        return result


class _KeptHTTPHandler(_KeptConnections, urllib.request.HTTPHandler):
    connection_class = _CachedHTTPConnection

    def http_open(self, req: urllib.request.Request) -> Any:
        return self._kept_open(req)


class _KeptHTTPSHandler(_KeptConnections, urllib.request.HTTPSHandler):
    connection_class = _CachedHTTPSConnection

    def https_open(self, req: urllib.request.Request) -> Any:
        return self._kept_open(req)


_opener = urllib.request.build_opener(_NoRedirects, _KeptHTTPHandler(), _KeptHTTPSHandler())


def _proxied_opener(proxy: urllib.request.ProxyHandler) -> Any:
    return urllib.request.build_opener(_NoRedirects, proxy, _KeptHTTPHandler(), _KeptHTTPSHandler())


def _https_opener() -> Any:
    # _opener, or through CONDUIT_PUSH_PROXY when it's set (push_proxy.py).
    return push_proxy.opener(_opener, _proxied_opener)


def _check_public(url: str, host: str) -> None:
    """Refuses a mailbox whose host name points at this computer or a
    private network, as room_links refuses one named by such an address.
    The name is looked up as the send goes, kept ``DNS_TTL_S`` since what it
    points at changes rarely, and the connection is made to the addresses
    checked here. Over http, which base_url allows only on this host, or through a
    proxy from the host's settings, which looks the name up itself, nothing
    is looked up here."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or _proxied(parts.scheme, host):
        return
    try:
        found = _resolve(parts.hostname, parts.port or 443)
    except (OSError, UnicodeError) as error:
        logger.info("Couldn't reach the rooms mailbox at %s (%s)", host, error)
        raise MailboxError("unreachable", f"Couldn't reach the mailbox at {host}") from None
    if not all(_global(info[4][0]) for info in found):
        raise MailboxError("bad_url", f"The mailbox at {host} is on someone's own computer or a private network, "
                                      "which this Hermes calls only when it's its own mailbox")


def _proxied(scheme: str, host: str) -> bool:
    # As urllib decides for each request: CONDUIT_PUSH_PROXY, else the
    # proxies it read when this module loaded, less the hosts no_proxy names.
    if push_proxy.proxies(scheme, host):
        return True
    for handler in _opener.handlers:
        if isinstance(handler, urllib.request.ProxyHandler):
            if scheme not in handler.proxies:
                return False
            try:
                return not urllib.request.proxy_bypass(host)
            except Exception:  # noqa: BLE001 - platform settings it can't read: the name is looked up here
                return False
    return False


def _global(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    # An IPv6 address that only carries an IPv4 one is that address.
    return (getattr(ip, "ipv4_mapped", None) or ip).is_global


def _request(url: str, method: str, data: Optional[bytes], headers: dict[str, str], timeout: float,
             host: str, slot: str = "", resign: bool = False, once: bool = False) -> tuple[int, dict, Optional[float]]:
    """The answer's status and JSON object, and its Date (None without one). Calls on one thread to one
    mailbox share a connection; a ``slot`` names a connection of its own (a long poll's). With ``resign``
    (an owner-signed request, which the mailbox refuses a second time) a kept connection found closed
    raises _StaleConnection instead of resending; with ``once`` (a send without an Idempotency-Key, which the
    mailbox would store twice) it raises the connection's error."""
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    request.conduit_slot = slot
    request.conduit_resign = resign
    request.conduit_once = once
    try:
        opener = _https_opener() if url.startswith("https:") else _opener
        with opener.open(request, timeout=timeout) as answer:
            status = answer.status
            server_time = _date_of(getattr(answer, "headers", None))
            raw = answer.read(MAX_ANSWER_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise _refusal(error, host) from None
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as error:
        # The reason can name proxies or hosts: the log keeps it, not the error.
        logger.info("Couldn't reach the rooms mailbox at %s (%s)", host, getattr(error, "reason", None) or error)
        raise MailboxError("unreachable", f"Couldn't reach the mailbox at {host}") from None
    if len(raw) > MAX_ANSWER_BYTES:
        raise MailboxError("bad_answer", f"The mailbox at {host} answered with more than this plugin reads")
    if not raw:
        return status, {}, server_time
    try:
        answer = json.loads(raw)
    except (ValueError, RecursionError):
        answer = None
    if not isinstance(answer, dict):
        raise MailboxError("bad_answer", f"The mailbox at {host} didn't answer like a rooms mailbox")
    return status, answer, server_time


def _date_of(headers: Any) -> Optional[float]:
    """An answer's Date header as a time, or None."""
    date = headers.get("Date") if headers is not None else None
    if not date:
        return None
    try:
        return email.utils.parsedate_to_datetime(date).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _refusal(error: urllib.error.HTTPError, host: str) -> MailboxError:
    try:
        raw = error.read(MAX_REFUSAL_BYTES)
    except (OSError, http.client.HTTPException):
        raw = b""
    finally:
        error.close()
    try:
        code = json.loads(raw).get("error")
    except (ValueError, RecursionError, AttributeError):
        code = None
    if not isinstance(code, str) or not _CODE.match(code):
        code = {401: "unauthorized", 404: "not_found", 429: "rate_limited"}.get(error.code, "bad_answer")
    message = _MESSAGES.get(code) or f"The mailbox at {host} refused the request ({error.code} {code})"
    return MailboxError(code, message, error.code, _date_of(error.headers), _retry_after_of(error.headers))


# A Retry-After past this is a refusal to plan around, not a wait.
MAX_RETRY_AFTER_S = 30.0


def _retry_after_of(headers: Any) -> Optional[float]:
    """An answer's Retry-After in seconds (a number or an HTTP date), at most
    MAX_RETRY_AFTER_S, or None."""
    value = headers.get("Retry-After") if headers is not None else None
    if not value:
        return None
    value = str(value).strip()
    try:
        if value.isdigit():
            seconds = float(value)
        else:
            # A date is by the answer's clock: measured from its Date where it has one, so a skewed host waits right.
            now = _date_of(headers)
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - (now if now is not None else time.time())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_S)


def _clock_off(skew: float) -> str:
    minutes = max(1, round(abs(skew) / 60))
    where = "behind" if skew > 0 else "ahead of"
    return (f"This host's clock is about {minutes} minutes {where} the mailbox's, so the mailbox refuses its "
            "requests. Set the clock right (turn on network time) and links work again")


def _canonical_host(host: str) -> Optional[str]:
    # A trailing dot spells the same name from the DNS root; the mailbox's
    # own URL leaves it off.
    host = host.lower().removesuffix(".")
    if not host or not host.isascii():
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return f"[{address.compressed}]" if address.version == 6 else address.compressed
    # A URL parser reads a host whose last label is a number as an IPv4
    # address in some short form (127.1, 0x7f.1), and signs its own spelling.
    if ":" in host or _NUMERIC_LABEL.match(host.rsplit(".", 1)[-1]):
        return None
    if not re.match(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\Z", host):
        return None
    return host


def _on_this_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _host_and_port(scheme: str, host: str, port: Optional[int]) -> str:
    default = 443 if scheme == "https" else 80
    return host if port is None or port == default else f"{host}:{port}"


def _check_sender(sender: Any) -> None:
    if not isinstance(sender, str) or not SENDER_ID.match(sender):
        raise MailboxError("bad_request", "a sender id is 1 to 64 letters, digits, _ or -")


def _whole(value: Any) -> bool:
    return type(value) is int and value >= 0


def _delivered(row: Any, host: str, read_at: Optional[float]) -> Delivered:
    if not isinstance(row, dict) or not _whole(row.get("seq")) or not isinstance(row.get("sender"), str) \
            or not _whole(row.get("received_at")) or not isinstance(row.get("body"), str):
        raise MailboxError("bad_answer", f"The mailbox at {host} answered a read oddly")
    try:
        body = base64.b64decode(row["body"], validate=True)
    except (binascii.Error, ValueError):
        raise MailboxError("bad_answer", f"The mailbox at {host} answered a read oddly") from None
    age = None if read_at is None else max(0, int(read_at) - row["received_at"])
    return Delivered(seq=row["seq"], sender=row["sender"], received_at=row["received_at"], body=body, age=age)
