"""The rooms mailbox's client (designs/cross-owner-agents, mailbox protocol v1)."""
import base64
import email.message
import email.utils
import http.client
import http.server
import importlib.util
import io
import json
import logging
import os
import pathlib
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


identity_module = _load("conduit_push.room_identity", ROOT / "room_identity.py")
mailbox_module = _load("conduit_push.room_mailbox", ROOT / "room_mailbox.py")


def _b64u(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _identity_from_seed(root, seed):
    path = root / "conduit-rooms" / "identity.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "sign_key": _b64u(seed), "seal_key": _b64u(bytes(32)),
                                "created_at": 1}))
    return identity_module.load(root)


# Made with the mailbox's own code (mailbox/src/auth.mjs and node:crypto): the
# Ed25519 key whose seed is the bytes 0 to 31 signing one request.
VECTOR_PUBLIC_KEY = "A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg"
VECTOR_INBOX = "Vkdap1RjR0wChd9dvyvKtz2mUTWIOem3dIGy6rEHcIw"
VECTOR_SIGNED = ("mailbox-v1\nPOST\nrooms.milim.dev\n/v1/inboxes/abc/ack?x=1\n1761460000\nAAAAAAAAAAAAAAAAAAAAAA\n"
                 "eXOGWERzFupdZoRCrugUaeTBohWPWwYrruTYrUnDqsE")
VECTOR_SIGNATURE = "CK_3bsQt2R2M-JznI19OA6YLGjkCJoe4cEmY3Mr8XQTUR5SN1GMDoQmpya2Oq1P44Hbg9u6mCA1U7IpHO_NsAw"
VECTOR_TOKEN_HASH = "lIXJHZsgc7y0RzCuAgp34yuIKrJUDm_7FQyaRHaQjPo"


def test_requests_are_signed_as_the_mailbox_checks_them(tmp_path):
    signer = _identity_from_seed(tmp_path, bytes(range(32)))

    assert _b64u(signer.signing_public) == VECTOR_PUBLIC_KEY
    assert signer.inbox == VECTOR_INBOX
    signed = mailbox_module.signed_string("POST", "rooms.milim.dev", "/v1/inboxes/abc/ack?x=1", 1761460000,
                                          "AAAAAAAAAAAAAAAAAAAAAA", b'{"after":0}')
    assert signed == VECTOR_SIGNED.encode()
    authorization = mailbox_module.owner_authorization(signer, "POST", "rooms.milim.dev", "/v1/inboxes/abc/ack?x=1",
                                                       b'{"after":0}', ts=1761460000, nonce="AAAAAAAAAAAAAAAAAAAAAA")
    assert authorization == (f"Mailbox-Ed25519 ts=1761460000,nonce=AAAAAAAAAAAAAAAAAAAAAA,sig={VECTOR_SIGNATURE}")


def test_a_send_tokens_hash_is_the_mailboxs():
    assert mailbox_module.token_sha256("a send token") == VECTOR_TOKEN_HASH


def test_each_request_gets_a_fresh_nonce(tmp_path):
    signer = identity_module.load_or_create(tmp_path)
    pattern = re.compile(r"^Mailbox-Ed25519 ts=(\d+),nonce=([A-Za-z0-9_-]{16,64}),sig=([A-Za-z0-9_-]{86})$")

    first = pattern.match(mailbox_module.owner_authorization(signer, "GET", "h", "/", b"", ts=1))
    second = pattern.match(mailbox_module.owner_authorization(signer, "GET", "h", "/", b"", ts=1))

    assert first and second
    assert first.group(2) != second.group(2) and first.group(3) != second.group(3)


@pytest.mark.parametrize("url, host", [
    ("https://rooms.milim.dev", "rooms.milim.dev"),
    ("https://Rooms.Milim.Dev/", "rooms.milim.dev"),
    ("https://rooms.milim.dev:443", "rooms.milim.dev"),
    ("https://rooms.milim.dev:8443", "rooms.milim.dev:8443"),
    ("http://127.0.0.1:9130", "127.0.0.1:9130"),
    ("http://localhost:80", "localhost"),
    ("http://[::1]:9130", "[::1]:9130"),
    ("http://[0:0:0:0:0:0:0:1]:9130", "[::1]:9130"),
    # The DNS root's spelling of the same name, as the mailbox's own URL has it.
    ("https://rooms.milim.dev./", "rooms.milim.dev"),
    ("http://localhost.:9130", "localhost:9130"),
])
def test_the_host_is_signed_as_a_url_parser_gives_it(url, host):
    assert mailbox_module.url_host(mailbox_module.base_url(url)) == host


@pytest.mark.parametrize("url", [
    "http://rooms.milim.dev",
    "ftp://rooms.milim.dev",
    "https://rooms.milim.dev/v1",
    "https://user:secret@rooms.milim.dev",
    "https://rooms.milim.dev?x=1",
    "https://rooms.milim.dev#top",
    "https://",
    "https://b\N{LATIN SMALL LETTER U WITH DIAERESIS}cher.example",
    "http://127.1:9130",
    "https://rooms..milim.dev",
    "https://rooms.milim.dev..",
    "https://.rooms.milim.dev",
    "https://rooms.milim.dev:0",
    "rooms.milim.dev",
    None,
])
def test_a_mailbox_is_reached_over_https_or_on_this_host(url):
    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.base_url(url)
    assert refused.value.code == "bad_url"


@pytest.mark.parametrize("read", [
    lambda inbox: inbox.fetch(after=True),
    lambda inbox: inbox.fetch(after=1.5),
    lambda inbox: inbox.fetch(after="3"),
    lambda inbox: inbox.fetch(after=-1),
    lambda inbox: inbox.fetch(limit=0),
    lambda inbox: inbox.fetch(limit="abc"),
    lambda inbox: inbox.fetch(wait=2.5),
    lambda inbox: inbox.ack(through=False),
    lambda inbox: inbox.ack(through="7"),
    lambda inbox: inbox.ack(seqs=[1, "2"]),
    lambda inbox: inbox.ack(seqs=[1.0]),
], ids=["after-bool", "after-float", "after-text", "after-negative", "limit-zero", "limit-text", "wait-float",
        "through-bool", "through-text", "seqs-text", "seqs-float"])
def test_reads_and_acks_take_only_whole_numbers(eric, read):
    # Refused before anything goes out: nothing listens at this address, so
    # a request would read as unreachable.
    inbox = mailbox_module.Mailbox(f"http://127.0.0.1:{_free_port()}", eric)

    with pytest.raises(mailbox_module.MailboxError) as refused:
        read(inbox)
    assert refused.value.code == "bad_request"


@pytest.mark.parametrize("ack", [{}, {"seqs": []}, {"seqs": [0]}, {"seqs": [1] * 101}],
                         ids=["nothing", "no-seqs", "seq-zero", "over-100-seqs"])
def test_an_ack_the_mailbox_would_refuse_never_goes_out(eric, ack):
    inbox = mailbox_module.Mailbox(f"http://127.0.0.1:{_free_port()}", eric)

    with pytest.raises(mailbox_module.MailboxError) as refused:
        inbox.ack(**ack)
    assert refused.value.code == "bad_request"


@pytest.mark.parametrize("token", ["short-token", "a registration token", "registration-token\r\n",
                                   "registration-tökén"], ids=["short", "space", "line-end", "not-ascii"])
def test_a_registration_token_the_mailbox_cant_have_is_refused(eric, token):
    # The mailbox's own is 16 to 256 printable ASCII characters. Sent, one
    # with a line end would fail in http.client and read as unreachable.
    inbox = mailbox_module.Mailbox(f"http://127.0.0.1:{_free_port()}", eric, registration_token=token)

    with pytest.raises(mailbox_module.MailboxError) as refused:
        inbox.register()
    assert refused.value.code == "bad_request"


def test_a_refused_answer_is_closed(eric, monkeypatch):
    # Left open, a refusal held by a MailboxError someone keeps would hold its
    # connection with it.
    answer = io.BytesIO(b'{"error": "unauthorized"}')

    class Refusing:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", email.message.Message(), answer)

    monkeypatch.setattr(mailbox_module, "_opener", Refusing())
    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.Mailbox("https://rooms.milim.dev", eric).info()

    assert refused.value.code == "unauthorized"
    assert answer.closed


def test_a_retry_after_date_is_seconds_from_now(eric, monkeypatch):
    headers = email.message.Message()
    headers["Retry-After"] = email.utils.formatdate(time.time() + 5, usegmt=True)

    class Refusing:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", headers, io.BytesIO(b""))

    monkeypatch.setattr(mailbox_module, "_opener", Refusing())
    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.Mailbox("https://rooms.milim.dev", eric).info()

    assert 3 <= refused.value.retry_after <= 5


def test_a_retry_after_date_is_read_by_the_answers_clock(eric, monkeypatch):
    # The host's clock is an hour fast; the answer's Date says what "now" is.
    headers = email.message.Message()
    headers["Date"] = email.utils.formatdate(time.time() - 3600, usegmt=True)
    headers["Retry-After"] = email.utils.formatdate(time.time() - 3600 + 4, usegmt=True)

    class Refusing:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", headers, io.BytesIO(b""))

    monkeypatch.setattr(mailbox_module, "_opener", Refusing())
    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.Mailbox("https://rooms.milim.dev", eric).info()

    assert 3 <= refused.value.retry_after <= 5


@pytest.mark.parametrize("header, wait", [("2", 2.0), ("0", 0.0), ("3600", 30.0), ("soon", None), (None, None)])
def test_a_proxys_plain_429_is_rate_limited_with_its_retry_after(eric, monkeypatch, header, wait):
    # A proxy in front of the mailbox answers in plain text, not the mailbox's JSON.
    headers = email.message.Message()
    if header is not None:
        headers["Retry-After"] = header

    class Refusing:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", headers,
                                         io.BytesIO(b"Too Many Requests"))

    monkeypatch.setattr(mailbox_module, "_opener", Refusing())
    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.Mailbox("https://rooms.milim.dev", eric).info()

    assert refused.value.code == "rate_limited" and refused.value.retryable
    assert refused.value.retry_after == wait


# --- Against the mailbox itself --------------------------------------------------


def _node_can_run_the_mailbox():
    node = shutil.which("node")
    if node is None:
        return False
    try:
        version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    match = re.match(r"^v(\d+)\.(\d+)", version)
    return bool(match) and (int(match.group(1)), int(match.group(2))) >= (22, 13)


needs_node = pytest.mark.skipif(not _node_can_run_the_mailbox(), reason="the mailbox needs Node 22.13 or later")


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def eric(tmp_path):
    return identity_module.load_or_create(tmp_path / "eric")


@needs_node
def test_an_inbox_is_made_once_and_confirmed_after(mailbox_url, eric):
    inbox = mailbox_module.Mailbox(mailbox_url, eric)

    made = inbox.register()
    again = inbox.register()

    assert made["inbox"] == eric.inbox and made["created"] is True
    assert again["inbox"] == eric.inbox and again["created"] is False
    assert made["limits"]["max_envelope_bytes"] == 262144
    assert made["limits"]["max_wait_seconds"] == 25


@needs_node
def test_a_linked_sender_leaves_envelopes_that_the_owner_reads_and_acks(mailbox_url, eric):
    inbox = mailbox_module.Mailbox(mailbox_url, eric)
    inbox.register()
    token = mailbox_module.new_token()
    inbox.put_sender("l-mona", token)

    expires = mailbox_module.send(mailbox_url, eric.inbox, token, b"sealed bytes", idempotency_key="m1")
    again = mailbox_module.send(mailbox_url, eric.inbox, token, b"sealed bytes", idempotency_key="m1")
    envelopes, after = inbox.fetch(after=0)

    assert again == expires and expires > time.time() + 6 * 86400
    assert [(item.sender, item.body) for item in envelopes] == [("l-mona", b"sealed bytes")]
    assert after == envelopes[0].seq
    assert inbox.info()["pending"] == 1
    assert [(row["sender"], row["pending"]) for row in inbox.senders()] == [("l-mona", 1)]
    assert inbox.ack(through=after) == 1
    assert inbox.fetch(after=after) == ([], after)


@needs_node
def test_a_backlog_of_the_largest_envelopes_reads_a_page_at_a_time(mailbox_url, eric):
    # In one answer, this backlog would be more than the client reads, and
    # the inbox could never be read again: the mailbox stops each page at
    # 1 MB of envelopes, whatever the limit.
    inbox = mailbox_module.Mailbox(mailbox_url, eric)
    inbox.register()
    token = mailbox_module.new_token()
    inbox.put_sender("l-mona", token)
    for number in range(13):
        mailbox_module.send(mailbox_url, eric.inbox, token, bytes([number]) * 262144,
                            idempotency_key=f"large{number}")

    pages, after = [], 0
    while True:
        page, after = inbox.fetch(after=after, limit=100)
        if not page:
            break
        pages.append(page)

    assert [len(page) for page in pages] == [4, 4, 4, 1]
    assert [item.body[0] for page in pages for item in page] == list(range(13))


@needs_node
def test_a_waiting_fetch_wakes_when_an_envelope_arrives(mailbox_url, eric):
    inbox = mailbox_module.Mailbox(mailbox_url, eric)
    inbox.register()
    token = mailbox_module.new_token()
    inbox.put_sender("l-mona", token)
    got = []
    reader = threading.Thread(target=lambda: got.append(inbox.fetch(after=0, wait=20)))

    started = time.monotonic()
    reader.start()
    time.sleep(0.5)
    mailbox_module.send(mailbox_url, eric.inbox, token, b"wake up", idempotency_key="m2")
    reader.join(timeout=15)

    assert not reader.is_alive()
    assert time.monotonic() - started < 10
    assert [item.body for item in got[0][0]] == [b"wake up"]


@needs_node
def test_a_read_says_how_long_each_envelope_waited_at_the_mailbox(mailbox_url, eric):
    inbox = mailbox_module.Mailbox(mailbox_url, eric)
    inbox.register()
    token = mailbox_module.new_token()
    inbox.put_sender("l-mona", token)
    mailbox_module.send(mailbox_url, eric.inbox, token, b"just now", idempotency_key="m-age")

    [delivered], _ = inbox.fetch(after=0)

    assert delivered.age is not None and 0 <= delivered.age <= 2


def _answering_a_read(date):
    """A mailbox whose every read answers with one envelope it took at 10:00:00 on 26 October 2026, dated
    ``date`` (None: with no Date)."""
    body = json.dumps({"envelopes": [{"seq": 1, "sender": "l-mona", "received_at": 1793008800, "body": "aGk="}],
                       "next": 1}).encode()

    class Answering(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response_only(200)
            if date is not None:
                self.send_header("Date", date)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return _serve(Answering)


@pytest.mark.parametrize("date, age", [("Mon, 26 Oct 2026 10:00:40 GMT", 40), (None, None)])
def test_how_long_an_envelope_waited_is_the_mailboxs_clock_alone(eric, date, age):
    # The read's Date less when the mailbox took it: both the mailbox's, so
    # this host's clock hours off changes nothing.
    server = _answering_a_read(date)
    try:
        inbox = mailbox_module.Mailbox(f"http://127.0.0.1:{server.server_port}", eric,
                                       clock=lambda: time.time() + 5 * 3600)
        [delivered], _ = inbox.fetch(after=0)
    finally:
        server.shutdown()
        server.server_close()

    assert delivered.body == b"hi" and delivered.age == age


@needs_node
def test_a_removed_sender_can_no_longer_send(mailbox_url, eric):
    inbox = mailbox_module.Mailbox(mailbox_url, eric)
    inbox.register()
    token = mailbox_module.new_token()
    inbox.put_sender("l-mona", token)

    assert inbox.delete_sender("l-mona") is True
    assert inbox.delete_sender("l-mona") is False
    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.send(mailbox_url, eric.inbox, token, b"too late", idempotency_key="m3")
    assert refused.value.code == "unauthorized"
    assert refused.value.status == 401


@needs_node
def test_an_envelope_over_the_limit_keeps_the_mailboxs_code(mailbox_url, eric):
    inbox = mailbox_module.Mailbox(mailbox_url, eric)
    inbox.register()
    token = mailbox_module.new_token()
    inbox.put_sender("l-mona", token)

    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.send(mailbox_url, eric.inbox, token, b"x" * 262145, idempotency_key="m4")
    assert refused.value.code == "envelope_too_large"
    assert refused.value.status == 413
    assert not refused.value.retryable


@needs_node
def test_a_skewed_clock_reads_as_the_clock_not_a_dead_link(mailbox_url, eric):
    mailbox_module.Mailbox(mailbox_url, eric).register()
    skewed = mailbox_module.Mailbox(mailbox_url, eric, clock=lambda: time.time() - 600)

    with pytest.raises(mailbox_module.MailboxError) as refused:
        skewed.info()

    assert refused.value.code == "clock_off"
    assert "clock" in str(refused.value) and "10 minutes" in str(refused.value)


@needs_node
def test_an_inbox_it_never_made_is_refused_as_unauthorized(mailbox_url, tmp_path):
    stranger = identity_module.load_or_create(tmp_path / "stranger")

    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.Mailbox(mailbox_url, stranger).info()
    assert refused.value.code == "unauthorized"


@needs_node
def test_a_deleted_inbox_is_gone(mailbox_url, eric):
    inbox = mailbox_module.Mailbox(mailbox_url, eric)
    inbox.register()

    inbox.delete()

    with pytest.raises(mailbox_module.MailboxError) as refused:
        inbox.info()
    assert refused.value.code == "unauthorized"


def _serve(handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_redirect_is_refused_not_followed(eric):
    # Followed, a 302 would take a signed read, or a send and its token, to
    # whatever host the answer names.
    reached = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            reached.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    elsewhere = _serve(Elsewhere)

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{elsewhere.server_port}{self.path}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *args):
            pass

    redirecting = _serve(Redirecting)
    url = f"http://127.0.0.1:{redirecting.server_port}"
    try:
        with pytest.raises(mailbox_module.MailboxError) as refused:
            mailbox_module.Mailbox(url, eric).info()
        assert refused.value.status == 302
        with pytest.raises(mailbox_module.MailboxError) as refused:
            mailbox_module.send(url, eric.inbox, "a-send-token", b"{}")
        assert refused.value.status == 302
        assert reached == []
    finally:
        for server in (redirecting, elsewhere):
            server.shutdown()
            server.server_close()


def test_a_mailbox_that_isnt_there_is_unreachable(eric):
    inbox = mailbox_module.Mailbox(f"http://127.0.0.1:{_free_port()}", eric)

    with pytest.raises(mailbox_module.MailboxError) as refused:
        inbox.info()
    assert refused.value.code == "unreachable"
    assert refused.value.retryable


def test_why_a_mailbox_couldnt_be_reached_goes_to_the_log_not_the_error(eric, caplog):
    # The reason can name proxies or hosts: the log keeps it, and an answer
    # made from the error doesn't carry it.
    inbox = mailbox_module.Mailbox(f"http://127.0.0.1:{_free_port()}", eric)

    with caplog.at_level(logging.INFO), pytest.raises(mailbox_module.MailboxError) as refused:
        inbox.info()
    assert str(refused.value).startswith("Couldn't reach the mailbox at 127.0.0.1")
    assert "(" not in str(refused.value)
    assert "Connection refused" in caplog.text


# --- A mailbox someone else named ---------------------------------------------------


class _Taken(io.BytesIO):
    status = 201


class _Opener:
    """Takes every send as a mailbox would, keeping the URLs it was asked to
    reach, with the proxies given, as the host's settings would give them."""

    def __init__(self, proxies=None):
        self.handlers = [urllib.request.ProxyHandler(proxies or {})]
        self.reached = []

    def open(self, request, timeout):
        self.reached.append(request.full_url)
        return _Taken(b'{"expires_at": 1}')


def _resolving(monkeypatch, *addresses):
    """Every host name resolves to ``addresses``: the names asked for."""
    asked = []
    mailbox_module._forget_connections()  # an address kept by an earlier test isn't asked for again

    def lookup(name, port, *args, **kwargs):
        asked.append((name, port))
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0)) if ":" in address
                else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    monkeypatch.setattr(mailbox_module, "_lookup", lookup)
    return asked


def _send(url, own=None):
    return mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", own=own)


@pytest.mark.parametrize("addresses", [
    ["127.0.0.1"], ["10.1.2.3"], ["192.168.1.20"], ["169.254.169.254"], ["100.64.0.1"], ["0.0.0.0"], ["::1"],
    ["fd00::5"], ["fe80::1%eth0"], ["::ffff:10.0.0.1"], ["93.184.216.34", "10.1.2.3"],
], ids=["loopback", "private-10", "private-192", "link-local", "shared", "unspecified", "loopback-v6", "unique-local",
        "link-local-v6", "mapped-private", "one-of-two"])
def test_a_mailbox_someone_else_named_whose_name_points_inside_this_network_is_refused(monkeypatch, addresses):
    # A name, unlike an address, isn't known to point there until it's looked up.
    opener = _Opener()
    monkeypatch.setattr(mailbox_module, "_opener", opener)
    asked = _resolving(monkeypatch, *addresses)

    with pytest.raises(mailbox_module.MailboxError) as refused:
        _send("https://rooms.example.net:8443", own="https://rooms.milim.dev")
    assert (refused.value.code, refused.value.retryable) == ("bad_url", False)
    assert asked == [("rooms.example.net", 8443)]
    assert opener.reached == []


def test_a_mailbox_someone_else_named_on_public_addresses_is_sent_to(monkeypatch):
    opener = _Opener()
    monkeypatch.setattr(mailbox_module, "_opener", opener)
    asked = _resolving(monkeypatch, "93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")

    assert _send("https://rooms.example.net", own="https://rooms.milim.dev") == 1
    assert asked == [("rooms.example.net", 443)]
    assert opener.reached == [f"https://rooms.example.net/v1/inboxes/{'A' * 43}/envelopes"]


def test_a_mailbox_whose_name_doesnt_resolve_is_unreachable(monkeypatch, caplog):
    opener = _Opener()
    monkeypatch.setattr(mailbox_module, "_opener", opener)

    def lookup(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(mailbox_module, "_lookup", lookup)
    with caplog.at_level(logging.INFO), pytest.raises(mailbox_module.MailboxError) as refused:
        _send("https://rooms.example.net")
    assert (refused.value.code, refused.value.retryable) == ("unreachable", True)
    assert str(refused.value) == "Couldn't reach the mailbox at rooms.example.net"
    assert "Name or service not known" in caplog.text
    assert opener.reached == []


def test_this_hermes_own_mailbox_is_never_looked_up(monkeypatch):
    # So a mailbox on a home network that both Hermes use links them.
    opener = _Opener()
    monkeypatch.setattr(mailbox_module, "_opener", opener)
    asked = _resolving(monkeypatch, "192.168.1.20")

    _send("https://mailbox.home.arpa", own="https://mailbox.home.arpa")
    assert asked == [] and len(opener.reached) == 1


def test_proxy_settings_it_cant_read_leave_the_lookup_here(monkeypatch):
    # proxy_bypass reads the platform's own settings (macOS, the Windows
    # registry), which can fail: the name is then looked up as without a proxy.
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    opener = _Opener({"https": "http://proxy.example:3128"})
    monkeypatch.setattr(mailbox_module, "_opener", opener)
    asked = _resolving(monkeypatch, "10.1.2.3")

    def unreadable(host):
        raise OSError("System Configuration didn't answer")

    monkeypatch.setattr(mailbox_module.urllib.request, "proxy_bypass", unreadable)
    with pytest.raises(mailbox_module.MailboxError) as refused:
        _send("https://rooms.example.net")
    assert refused.value.code == "bad_url"
    assert asked == [("rooms.example.net", 443)] and opener.reached == []


def test_a_send_through_a_proxy_leaves_the_lookup_to_the_proxy(monkeypatch):
    # The proxy looks the name up and connects; this host may not even resolve it.
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    opener = _Opener({"https": "http://proxy.example:3128"})
    monkeypatch.setattr(mailbox_module, "_opener", opener)
    asked = _resolving(monkeypatch, "10.1.2.3")

    _send("https://rooms.example.net")
    assert asked == [] and len(opener.reached) == 1

    monkeypatch.setenv("no_proxy", "rooms.example.net")  # this one goes straight there
    with pytest.raises(mailbox_module.MailboxError) as refused:
        _send("https://rooms.example.net")
    assert refused.value.code == "bad_url"
    assert asked == [("rooms.example.net", 443)] and len(opener.reached) == 1


# --- Connections and lookups kept ----------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_connections():
    # Connections and looked-up addresses are kept per thread and process: one test's mustn't reach another's.
    mailbox_module._forget_connections()
    yield
    mailbox_module._forget_connections()


class _Counting:
    """Counts the TCP connections made to ``port`` and the name lookups made."""

    def __init__(self, monkeypatch, port):
        self.connects = 0
        self.lookups = []
        real_connect = socket.socket.connect
        real_lookup = socket.getaddrinfo
        outer = self

        def connect(sock, address):
            if isinstance(address, tuple) and address[1] == port:
                outer.connects += 1
            return real_connect(sock, address)

        def lookup(name, *args, **kwargs):
            outer.lookups.append(name)
            return real_lookup(name, *args, **kwargs)

        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket, "getaddrinfo", lookup)
        monkeypatch.setattr(mailbox_module, "_lookup", lookup)


def _inbox_with_sender(mailbox_url, eric, sender="friend"):
    inbox = mailbox_module.Mailbox(mailbox_url, eric)
    inbox.register()
    token = mailbox_module.new_token()
    inbox.put_sender(sender, token)
    return inbox, token


@needs_node
def test_mailbox_calls_reuse_one_connection(mailbox_url, eric, monkeypatch):
    inbox, token = _inbox_with_sender(mailbox_url, eric)
    port = int(mailbox_url.rsplit(":", 1)[1])
    counted = _Counting(monkeypatch, port)
    mailbox_module._forget_connections()

    for number in range(50):
        mailbox_module.send(mailbox_url, eric.inbox, token, b"{}", idempotency_key=f"reuse-{number}")
    delivered, _ = inbox.fetch(after=0, limit=50)

    assert len(delivered) == 50
    assert counted.connects == 1


@needs_node
def test_a_long_poll_keeps_its_own_connection(mailbox_url, eric, monkeypatch):
    inbox, token = _inbox_with_sender(mailbox_url, eric)
    port = int(mailbox_url.rsplit(":", 1)[1])
    counted = _Counting(monkeypatch, port)
    mailbox_module._forget_connections()

    mailbox_module.send(mailbox_url, eric.inbox, token, b"{}", idempotency_key="poll-1")
    inbox.fetch(after=10_000, limit=1, wait=1)  # nothing after that seq: holds for the wait
    mailbox_module.send(mailbox_url, eric.inbox, token, b"{}", idempotency_key="poll-2")
    inbox.fetch(after=10_000, limit=1, wait=1)

    assert counted.connects == 2  # the sends' one, and the polls' one


def test_an_address_is_looked_up_once_a_while(monkeypatch):
    clock = [1000.0]
    asked = _resolving(monkeypatch, "93.184.216.34")
    monkeypatch.setattr(mailbox_module.time, "monotonic", lambda: clock[0])

    for _ in range(5):
        mailbox_module._resolve("rooms.example.net", 443)
    assert asked == [("rooms.example.net", 443)]

    clock[0] += mailbox_module.DNS_TTL_S + 1
    mailbox_module._resolve("rooms.example.net", 443)
    assert len(asked) == 2

    mailbox_module._resolve("rooms.example.net", 8443)  # another port is another lookup
    assert len(asked) == 3


def test_a_failed_lookup_is_not_kept(monkeypatch):
    calls = []

    def lookup(name, port, *args, **kwargs):
        calls.append(name)
        if len(calls) == 1:
            raise socket.gaierror(socket.EAI_AGAIN, "try again")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(mailbox_module, "_lookup", lookup)
    with pytest.raises(socket.gaierror):
        mailbox_module._resolve("rooms.example.net", 443)
    assert mailbox_module._resolve("rooms.example.net", 443)[0][4][0] == "93.184.216.34"
    assert len(calls) == 2


class _Keepalive:
    """An HTTP/1.1 server that answers each request {"expires_at": 1} and keeps what it was asked.
    ``close_after`` closes the connection after that many requests on it, without saying so."""

    def __init__(self, close_after=None, delay=0.0, tls=None, drop_requests=(), refuse_with=None,
                 refuse_status=500, refuse_headers=None, truncate=False):
        self.requests = []  # (connection number, method, Idempotency-Key)
        self.authorizations = []  # the Authorization header of each request
        self.connections = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                outer.connections += 1
                self.number = outer.connections
                self.served = 0

            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                outer.requests.append((self.number, self.command, self.headers.get("Idempotency-Key")))
                outer.authorizations.append(self.headers.get("Authorization"))
                if len(outer.requests) in drop_requests:  # processed, but the answer never leaves
                    self.close_connection = True
                    return
                time.sleep(delay)
                body = b'{"expires_at": 1}'
                if refuse_with is not None:
                    body = refuse_with
                self.send_response(refuse_status if refuse_with is not None else 201)
                self.send_header("Content-Type", "application/json")
                for name, value in (refuse_headers or {}).items():
                    self.send_header(name, value)
                # A truncated page promises more than it sends, then the connection drops.
                self.send_header("Content-Length", str(len(body) + (1000 if truncate else 0)))
                self.end_headers()
                self.wfile.write(body)
                if truncate:
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.served += 1
                if close_after is not None and self.served >= close_after:
                    self.close_connection = True

            do_POST = do_GET = _answer

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            self.httpd.socket = tls.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_a_dropped_kept_connection_is_retried_once(monkeypatch):
    server = _Keepalive(close_after=1)
    url = f"http://127.0.0.1:{server.port}"
    try:
        for key in ("drop-1", "drop-2", "drop-3"):
            assert mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key=key) == 1
    finally:
        server.close()

    # Each call after the first found its kept connection closed and went again, on a new one, with its own key.
    assert [(number, key) for number, _, key in server.requests] == [(1, "drop-1"), (2, "drop-2"), (3, "drop-3")]


def test_a_stale_owner_request_is_signed_again_not_resent(eric):
    # The server takes the second request, then the connection drops before its answer: a mailbox refuses a
    # signature it has seen, so the retry must carry a new nonce.
    server = _Keepalive(drop_requests={2})
    url = f"http://127.0.0.1:{server.port}"
    inbox = mailbox_module.Mailbox(url, eric)
    try:
        inbox.info()
        inbox.info()
    finally:
        server.close()

    assert len(server.requests) == 3
    assert [number for number, _, _ in server.requests] == [1, 1, 2]  # the retry is on a new connection
    nonces = [auth.split("nonce=")[1].split(",")[0] for auth in server.authorizations]
    assert len(set(nonces)) == 3


def test_a_refusals_page_is_read_only_to_its_cap():
    server = _Keepalive(refuse_with=b"x" * 1_000_000)
    url = f"http://127.0.0.1:{server.port}"
    try:
        with pytest.raises(mailbox_module.MailboxError) as refused:
            mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="big-1")
        assert refused.value.status == 500
        with pytest.raises(mailbox_module.MailboxError):
            mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="big-2")
    finally:
        server.close()
    assert server.connections == 2  # the unread rest of a big page closes the connection


def test_a_connection_that_fails_on_a_fresh_try_is_not_retried_again(monkeypatch):
    server = _Keepalive(close_after=1)
    url = f"http://127.0.0.1:{server.port}"
    mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="ok-1")
    server.close()  # the kept connection is closed, and nothing answers on a new one

    with pytest.raises(mailbox_module.MailboxError) as refused:
        mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="ok-2")
    assert refused.value.code == "unreachable" and refused.value.retryable


def test_a_calls_own_timeout_is_kept_on_a_kept_connection():
    server = _Keepalive(delay=1.0)
    url = f"http://127.0.0.1:{server.port}"
    try:
        mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="slow-1", timeout=5)
        started = time.monotonic()
        with pytest.raises(mailbox_module.MailboxError) as refused:
            mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="slow-2", timeout=0.2)
        assert refused.value.code == "unreachable"
        assert time.monotonic() - started < 0.9  # not retried past its timeout
    finally:
        server.close()


def _certificate(tmp_path, name):
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
                   .not_valid_after(now + timedelta(days=1))
                   .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
                   .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                   .sign(key, hashes.SHA256()))
    path = tmp_path / "cert.pem"
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path = tmp_path / "key.pem"
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return path, key_path


class _ConnectProxy:
    """A loopback CONNECT proxy that tunnels every host to ``target``, counting tunnels."""

    def __init__(self, target):
        self.tunnels = []
        self.lines = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_CONNECT(self):
                outer.lines.append(self.path)
                upstream = socket.create_connection(target)
                outer.tunnels.append(upstream)
                self.send_response(200, "Connection established")
                self.end_headers()
                self.wfile.flush()
                client = self.connection

                def pipe(source, sink):
                    try:
                        while chunk := source.recv(65536):
                            sink.sendall(chunk)
                    except OSError:
                        pass
                    finally:
                        for end in (source, sink):
                            try:
                                end.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass

                threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
                pipe(client, upstream)
                self.close_connection = True

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_a_proxied_call_still_goes_through_the_proxy(tmp_path, monkeypatch):
    for name in ("CONDUIT_PUSH_PROXY", "https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "no_proxy",
                 "NO_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    cert, key = _certificate(tmp_path, "rooms.example.net")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    mailbox = _Keepalive(tls=context)
    proxy = _ConnectProxy(("127.0.0.1", mailbox.port))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setenv("CONDUIT_PUSH_PROXY", proxy.url)
    looked_up = []

    def lookup(name, *args, **kwargs):
        looked_up.append(name)
        raise socket.gaierror(socket.EAI_NONAME, "no direct lookups here")

    monkeypatch.setattr(mailbox_module, "_lookup", lookup)
    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda name, *args, **kwargs: looked_up.append(name) or real_getaddrinfo(name, *args, **kwargs))
    try:
        for number in range(5):
            # Someone else's mailbox (own is None): the lookup is the proxy's to make.
            mailbox_module.send("https://rooms.example.net", "A" * 43, "a-send-token", b"{}",
                                idempotency_key=f"proxied-{number}")
    finally:
        proxy.close()
        mailbox.close()

    assert proxy.lines == ["rooms.example.net:443"]  # one tunnel, reused by all five
    assert mailbox.connections == 1 and len(mailbox.requests) == 5
    assert "rooms.example.net" not in looked_up


def test_a_keyless_send_on_a_stale_connection_is_not_resent():
    # The mailbox took the second send, then the connection dropped before its answer. With no Idempotency-Key a
    # resend would store the envelope twice, so the failure goes to the caller.
    server = _Keepalive(drop_requests={2})
    url = f"http://127.0.0.1:{server.port}"
    try:
        assert mailbox_module.send(url, "A" * 43, "a-send-token", b"{}") == 1
        with pytest.raises(mailbox_module.MailboxError) as failed:
            mailbox_module.send(url, "A" * 43, "a-send-token", b"{}")
    finally:
        server.close()

    assert failed.value.code == "unreachable" and failed.value.retryable
    assert len(server.requests) == 2


def test_a_keyed_send_on_a_stale_connection_is_resent_with_its_key():
    server = _Keepalive(drop_requests={2})
    url = f"http://127.0.0.1:{server.port}"
    try:
        for _ in range(2):
            assert mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="same-key") == 1
    finally:
        server.close()

    assert [(number, key) for number, _, key in server.requests] == [(1, "same-key"), (1, "same-key"),
                                                                     (2, "same-key")]


def test_a_truncated_refusal_keeps_its_status_and_headers():
    date = email.utils.formatdate(time.time() + 3600, usegmt=True)  # an hour ahead: a clock the mailbox disagrees with
    server = _Keepalive(refuse_with=b'{"error": "rate_limited"', refuse_status=429, truncate=True,
                        refuse_headers={"Retry-After": "7", "Date": date})
    url = f"http://127.0.0.1:{server.port}"
    try:
        with pytest.raises(mailbox_module.MailboxError) as refused:
            mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="cut-1")
    finally:
        server.close()

    assert refused.value.status == 429
    assert refused.value.retry_after == 7.0
    assert refused.value.server_time is not None
    assert len(server.requests) == 1


def test_a_truncated_refusal_on_a_kept_connection_is_not_resent():
    server = _Keepalive(refuse_with=b"{", refuse_status=503, truncate=True)
    url = f"http://127.0.0.1:{server.port}"
    try:
        with pytest.raises(mailbox_module.MailboxError) as refused:
            mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="cut-2")
        assert refused.value.status == 503
    finally:
        server.close()


def test_a_redirects_page_is_read_only_to_the_refusal_cap():
    server = _Keepalive(refuse_with=b"x" * 1_000_000, refuse_status=302, refuse_headers={"Location": "/elsewhere"})
    url = f"http://127.0.0.1:{server.port}"
    try:
        for key in ("move-1", "move-2"):
            with pytest.raises(mailbox_module.MailboxError):
                mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key=key)
    finally:
        server.close()
    assert server.connections == 2  # the unread rest of a big page closes the connection


def test_a_refusal_whose_page_fails_to_read_keeps_its_status_and_is_not_resent(monkeypatch):
    server = _Keepalive(refuse_with=b"{}", refuse_status=401, refuse_headers={"Retry-After": "3"})
    url = f"http://127.0.0.1:{server.port}"
    real = http.client.HTTPResponse.read

    def failing(self, amt=None):
        if amt is not None and self.status >= 400:
            raise ConnectionResetError("reset")
        return real(self, amt)

    monkeypatch.setattr(http.client.HTTPResponse, "read", failing)
    try:
        with pytest.raises(mailbox_module.MailboxError) as refused:
            mailbox_module.send(url, "A" * 43, "a-send-token", b"{}", idempotency_key="reset-1")
    finally:
        server.close()

    assert refused.value.status == 401 and refused.value.retry_after == 3.0
    assert len(server.requests) == 1


def test_concurrent_lookups_for_one_host_share_a_single_lookup(monkeypatch):
    mailbox_module._forget_connections()
    entered, release = threading.Event(), threading.Event()
    asked = []

    def lookup(name, port, *args, **kwargs):
        asked.append((name, port))
        entered.set()
        assert release.wait(5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(mailbox_module, "_lookup", lookup)
    results, errors = [], []

    def worker():
        try:
            results.append(mailbox_module._resolve("rooms.example.net", 443))
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    first = threading.Thread(target=worker)
    first.start()
    assert entered.wait(5)
    others = [threading.Thread(target=worker) for _ in range(4)]
    for thread in others:
        thread.start()
    time.sleep(0.1)
    assert len(asked) == 1
    release.set()
    for thread in [first, *others]:
        thread.join(5)
    assert not errors and len(asked) == 1 and len(results) == 5
    mailbox_module._forget_connections()


def test_the_address_cache_never_grows_past_its_cap(monkeypatch):
    mailbox_module._forget_connections()
    monkeypatch.setattr(mailbox_module.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(mailbox_module, "_lookup", lambda name, port, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
    try:
        for i in range(mailbox_module._RESOLVED_MAX):
            mailbox_module._resolve(f"h{i}.example.net", 443)
        assert len(mailbox_module._resolved) == mailbox_module._RESOLVED_MAX
        mailbox_module._resolve("one-more.example.net", 443)
        assert len(mailbox_module._resolved) == mailbox_module._RESOLVED_MAX
        assert ("h0.example.net", 443) not in mailbox_module._resolved
        assert ("one-more.example.net", 443) in mailbox_module._resolved
    finally:
        mailbox_module._forget_connections()


def test_concurrent_failed_lookups_share_the_one_failure(monkeypatch):
    mailbox_module._forget_connections()
    entered, release = threading.Event(), threading.Event()
    asked = []

    def lookup(name, port, *args, **kwargs):
        asked.append((name, port))
        entered.set()
        assert release.wait(5)
        raise socket.gaierror(socket.EAI_AGAIN, "try again")

    monkeypatch.setattr(mailbox_module, "_lookup", lookup)
    errors = []

    def worker():
        try:
            mailbox_module._resolve("rooms.example.net", 443)
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    first = threading.Thread(target=worker)
    first.start()
    assert entered.wait(5)
    others = [threading.Thread(target=worker) for _ in range(4)]
    for thread in others:
        thread.start()
    time.sleep(0.1)
    release.set()
    for thread in [first, *others]:
        thread.join(5)
    assert len(asked) == 1 and len(errors) == 5 and all(isinstance(e, socket.gaierror) for e in errors)
    mailbox_module._forget_connections()
