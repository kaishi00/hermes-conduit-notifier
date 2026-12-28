"""Guests join with a one-time invite; Leave, Revoke and removing one device (guest access, stage 2)."""
import json
import secrets
import sys
import time

import pytest

from test_guest_loop import (KEY, WAIT, FakeApi, FakeLane, Waits, _frame, add_guest, api,  # noqa: F401
                             peer, records, replies, reply_frames, root, send, settle)
from test_room_mailbox import needs_node  # noqa: F401

sealing = sys.modules["conduit_push.sealing"]
identity_module = sys.modules["conduit_push.room_identity"]
envelope = sys.modules["conduit_push.room_envelope"]
mailbox_module = sys.modules["conduit_push.room_mailbox"]
links_module = sys.modules["conduit_push.room_links"]
protocol = sys.modules["conduit_push.guest_protocol"]
lane_module = sys.modules["conduit_push.guest_lane"]
ledger_module = sys.modules["conduit_push.guest_ledger"]
records_module = sys.modules["conduit_push.guest_records"]
turns = sys.modules["conduit_push.guest_turns"]
handlers = sys.modules["conduit_push.guest_handlers"]
loop_module = sys.modules["conduit_push.guest_loop"]

PROFILES = {"laifu", "kumo"}
URL_PREFIX = "conduit://guest#"


def _until(check, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = check()
        if found:
            return found
        time.sleep(0.02)
    return check()


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(loop_module, "BATCH_INTERVAL_S", 0.01)


@pytest.fixture
def host(root, mailbox_url, monkeypatch):
    """The owner's Hermes: two bots with names, and a guest loop on the real mailbox."""
    monkeypatch.setenv(links_module.ENV_URL, mailbox_url)
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: True)  # each bot has its API server key
    for profile, name in (("laifu", "Laifu"), ("kumo", "Kumo the Cloud")):
        (root / "profiles" / profile).mkdir(parents=True)
        (root / "profiles" / profile / "profile.yaml").write_text(f"display_name: {name}\n")
    made = loop_module.GuestLoop(root, home=root, profile_names=lambda: set(PROFILES))
    yield made
    made.stop()
    assert made.wait_idle(10)


def _payload(url):
    assert url.startswith(URL_PREFIX)
    return json.loads(sealing.unb64u(url[len(URL_PREFIX):], ValueError))


class GuestApp:
    """A guest's device: its own identity and inbox, the lane let in as sender "lane"."""

    def __init__(self, tmp_path, name, mailbox_url):
        self.identity = identity_module.load_or_create(tmp_path / f"guest-{name}")
        self.box = mailbox_module.Mailbox(mailbox_url, self.identity)
        self.box.register()
        self.lane_token = mailbox_module.new_token()
        self.box.put_sender("lane", self.lane_token)
        self.device = f"dev-{name}"
        self.mailbox_url = mailbox_url
        self.invite = None
        self.send_token = None

    def join_body(self, invite, req="join-0001"):
        return {"req": req, "invite": invite["invite"], "secret": invite["secret"], "device": {"name": "Pixel"},
                "inbox": self.identity.inbox, "sign": sealing.b64u(self.identity.signing_public),
                "seal": sealing.b64u(self.identity.sealing_public), "mailbox": self.mailbox_url,
                "token": self.lane_token}

    def leave(self, kind, body, token, *, message_id=None, link=None):
        """Seals an envelope to the lane and leaves it in the lane's inbox with ``token``."""
        invite = self.invite
        data = envelope.seal(self.identity, link=link or self.device,
                             recipient_sign=sealing.unb64u(invite["sign"], ValueError),
                             recipient_seal=sealing.unb64u(invite["seal"], ValueError),
                             message_id=message_id or secrets.token_hex(8), kind=kind, body=body)
        mailbox_module.send(invite["mailbox"], invite["inbox"], token, data, idempotency_key=message_id)

    def join(self, invite, req="join-0001", **kwargs):
        self.invite = invite
        self.leave(protocol.JOIN, kwargs.pop("body", None) or self.join_body(invite, req), invite["token"], **kwargs)

    def ask(self, kind, body):
        self.leave(kind, body, self.send_token)

    def read(self):
        """What the lane left here, opened: ``[(kind, id, body)]``."""
        delivered, _ = self.box.fetch(after=0, wait=0)
        lane_sign = sealing.unb64u(self.invite["sign"], ValueError)
        opened = [envelope.open_envelope(self.identity, item.body, lane_sign) for item in delivered]
        if delivered:
            self.box.ack(through=delivered[-1].seq)
        return [(o.header.kind, o.header.id, o.body) for o in opened]


def _joined(host, tmp_path, mailbox_url, name="mei", bots=("laifu", "kumo"), mode="shared", guest_id=None):
    made = handlers.invite_link(host.root, "Mei", mode, bots, guest_id=guest_id, owner="Eric", loop=host)
    app = GuestApp(tmp_path, name, mailbox_url)
    app.join(_payload(made["url"]))
    assert host.poll_once(wait=0) == 1
    [(kind, _, welcome)] = app.read()
    assert kind == protocol.WELCOME, welcome
    app.send_token = welcome["token"]
    return app, welcome, made


# --- Invites ---------------------------------------------------------------------


@needs_node
def test_an_invite_link_carries_what_a_join_needs(host):
    made = handlers.invite_link(host.root, "Mei", "private", ("laifu",), owner="Eric", loop=host)

    invite = _payload(made["url"])
    assert set(invite) == {"v", "owner", "mailbox", "inbox", "sign", "seal", "invite", "token", "secret", "exp",
                           "bots"}
    assert invite["v"] == 1 and invite["owner"] == "Eric"
    assert invite["inbox"] == host.lane.identity().inbox and invite["mailbox"] == host.lane.mailbox().url
    assert invite["bots"] == [{"id": "laifu", "name": "Laifu"}]
    assert made["invite"] == {"id": invite["invite"], "name": "Mei", "bots": ["laifu"], "mode": "private",
                              "expires_at": invite["exp"]}
    senders = {row["sender"] for row in host.lane.mailbox().senders()}
    assert f"gi-{invite['invite']}" in senders
    assert len(f"gi-{invite['invite']}") <= 48
    # Only the secret's hash is kept on the host.
    assert invite["secret"] not in (host.root / "conduit-guests" / "guests.json").read_text()


def test_real_join_values_fit_the_join_limits(tmp_path):
    """Ruling 2: the ids, token, secret and keys a real invite and device make parse as a join."""
    records = records_module.GuestRecords(tmp_path, profile_names=lambda: {"laifu"})
    invite, secret = records.invite("Mei", "shared", ("laifu",))
    guest = identity_module.load_or_create(tmp_path / "guest")
    body = {"req": "join-" + sealing.b64u(secrets.token_bytes(12)), "invite": invite.id, "secret": secret,
            "device": {"name": "A" * 80}, "inbox": guest.inbox, "sign": sealing.b64u(guest.signing_public),
            "seal": sealing.b64u(guest.sealing_public), "mailbox": "https://rooms.milim.dev",
            "token": mailbox_module.new_token()}

    assert protocol.parse_request(protocol.JOIN, body)["secret"] == secret
    for key, bad in (("sign", "short"), ("seal", "x" * 44), ("inbox", "a b"), ("invite", "i" * 46),
                     ("invite", "a.b"), ("secret", "s" * 129), ("token", "t" * 513), ("token", "has space")):
        with pytest.raises(envelope.EnvelopeError):
            protocol.parse_request(protocol.JOIN, {**body, key: bad})


# --- Join --------------------------------------------------------------------------


@needs_node
def test_a_guest_joins_and_lists_their_bots(host, tmp_path, mailbox_url):
    app, welcome, made = _joined(host, tmp_path, mailbox_url)

    guest = host.records.get(welcome["guest"])
    assert guest.name == "Mei" and guest.mode == "shared" and guest.bots == ("laifu", "kumo")
    assert [d.id for d in guest.devices] == [app.device]
    assert [d.name for d in guest.devices] == ["Pixel"]
    assert welcome["owner"] == "Eric"
    assert welcome["bots"] == [{"id": "laifu", "name": "Laifu"}, {"id": "kumo", "name": "Kumo the Cloud"}]
    # The invite's one-time sender is gone: it can't be used again.
    senders = {row["sender"] for row in host.lane.mailbox().senders()}
    assert f"gi-{made['invite']['id']}" not in senders and app.device in senders

    app.ask(protocol.BOTS, {"req": "bots-0001"})
    assert host.poll_once(wait=0) == 1
    [(kind, message_id, reply)] = app.read()
    assert kind == protocol.REPLY and message_id == protocol.reply_id("bots-0001")
    assert reply == protocol.reply_body("bots-0001", {"bots": welcome["bots"], "features": ["files", "push", "reminders", "watch", "phone"]})
    assert protocol.encoded_len(reply) <= protocol.DONE_PART_BYTES


@needs_node
def test_an_invite_cannot_join_twice(host, tmp_path, mailbox_url):
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)
    invite = _payload(made["url"])
    first, second = GuestApp(tmp_path, "a", mailbox_url), GuestApp(tmp_path, "b", mailbox_url)
    first.join(invite, req="join-000a")
    second.join(invite, req="join-000b")  # both before the lane reads: the sender is still there

    assert host.poll_once(wait=0) == 2

    assert [k for k, _, _ in first.read()] == [protocol.WELCOME]
    assert second.read() == [(protocol.REPLY, protocol.reply_id("join-000b"),
                              protocol.reply_body("join-000b", code="invite_used"))]
    assert host.records.by_device(second.device) is None
    assert set(host.lane._store.read()) == {first.device}
    # And a third try, after the sender went, never reaches the lane.
    with pytest.raises(mailbox_module.MailboxError):
        GuestApp(tmp_path, "c", mailbox_url).join(invite, req="join-000c")


@needs_node
def test_a_repeated_join_answers_the_same_welcome(host, tmp_path, mailbox_url, monkeypatch):
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)
    app = GuestApp(tmp_path, "a", mailbox_url)
    sent = []
    real = host.lane.send
    monkeypatch.setattr(host.lane, "send", lambda p, kind, message_id, body: (
        sent.append((p.id, kind, message_id, body)), real(p, kind, message_id, body)))
    app.join(_payload(made["url"]), message_id="join-m1")
    app.join(_payload(made["url"]), message_id="join-m2")  # a double tap: same req, same device

    assert host.poll_once(wait=0) == 2

    assert [s[1] for s in sent] == [protocol.WELCOME, protocol.WELCOME]
    assert sent[0] == sent[1]  # the same welcome, with the same id: the mailbox keeps one
    assert [k for k, _, _ in app.read()] == [protocol.WELCOME]
    assert len(host.records.all()) == 1 and list(host.lane._store.read()) == [app.device]


@needs_node
def test_a_join_from_another_sender_is_dropped(host, tmp_path, mailbox_url):
    app, welcome, _ = _joined(host, tmp_path, mailbox_url)
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)
    other = _payload(made["url"])

    # A join sent as an admitted device, not as the invite's sender.
    app.ask(protocol.JOIN, {**app.join_body(other, "join-0002")})
    # And another kind sent as the invite's sender (ruling 5: only a join comes from there).
    app.leave(protocol.BOTS, {"req": "bots-0002"}, other["token"])

    assert host.poll_once(wait=0) == 0
    assert app.read() == []
    assert host.records.take_invite(other["invite"], other["secret"]).id == other["invite"]  # still unused


@needs_node
def test_a_join_whose_mailbox_cant_be_answered_leaves_the_invite(host, tmp_path, mailbox_url):
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)
    invite = _payload(made["url"])
    app = GuestApp(tmp_path, "a", mailbox_url)
    app.join(invite, body={**app.join_body(invite), "mailbox": "https://10.0.0.5"})

    assert host.poll_once(wait=0) == 0

    assert host.records.all() == [] and host.lane._store.read() == {}
    assert host.records.take_invite(invite["invite"], invite["secret"]).id == invite["invite"]


@needs_node
def test_a_join_whose_admit_fails_answers_unavailable_and_keeps_the_invite(host, tmp_path, mailbox_url,
                                                                           monkeypatch):
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)
    invite = _payload(made["url"])
    app = GuestApp(tmp_path, "a", mailbox_url)
    real = host.lane.mailbox().put_sender

    def refuse(sender, token):
        raise mailbox_module.MailboxError("unreachable", "the mailbox didn't answer")

    monkeypatch.setattr(host.lane.mailbox(), "put_sender", refuse)
    app.join(invite, message_id="join-try1")
    assert host.poll_once(wait=0) == 1
    assert app.read() == [(protocol.REPLY, protocol.reply_id("join-0001"),
                           protocol.reply_body("join-0001", code="unavailable"))]
    assert host.records.all() == []

    monkeypatch.setattr(host.lane.mailbox(), "put_sender", real)
    app.join(invite, message_id="join-try2")  # the app asks again: the invite still works
    assert host.poll_once(wait=0) == 1
    assert [k for k, _, _ in app.read()] == [protocol.WELCOME]


@needs_node
def test_a_join_whose_record_fails_undoes_the_admit_and_keeps_the_invite(host, tmp_path, mailbox_url,
                                                                         monkeypatch):
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)
    invite = _payload(made["url"])
    app = GuestApp(tmp_path, "a", mailbox_url)
    monkeypatch.setattr(records_module, "MAX_GUESTS", 0)

    app.join(invite)
    assert host.poll_once(wait=0) == 1

    assert app.read() == [(protocol.REPLY, protocol.reply_id("join-0001"),
                           protocol.reply_body("join-0001", code="too_many_guests"))]
    assert host.lane._store.read() == {}
    assert app.device not in {row["sender"] for row in host.lane.mailbox().senders()}
    monkeypatch.setattr(records_module, "MAX_GUESTS", 50)
    assert host.records.take_invite(invite["invite"], invite["secret"]).id == invite["invite"]


@needs_node
def test_a_welcome_that_didnt_go_is_sent_again_on_the_next_try(host, tmp_path, mailbox_url, monkeypatch):
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)
    invite = _payload(made["url"])
    app = GuestApp(tmp_path, "a", mailbox_url)
    real = host.lane.send

    def fail_welcome(p, kind, message_id, body):
        if kind == protocol.WELCOME:
            raise mailbox_module.MailboxError("unreachable", "the guest's mailbox didn't answer")
        return real(p, kind, message_id, body)

    monkeypatch.setattr(host.lane, "send", fail_welcome)
    app.join(invite, message_id="join-try1")
    host.poll_once(wait=0)
    assert app.read() == []
    monkeypatch.setattr(host.lane, "send", real)

    app.join(invite, message_id="join-try2")  # the invite's sender is still there for the retry
    assert host.poll_once(wait=0) == 1

    [(kind, _, welcome)] = app.read()
    assert kind == protocol.WELCOME and welcome["guest"] == host.records.all()[0].id
    app.send_token = welcome["token"]
    app.ask(protocol.BOTS, {"req": "bots-0005"})
    assert host.poll_once(wait=0) == 1
    assert app.read()[0][2]["ok"] is True


@needs_node
def test_a_join_claiming_a_taken_device_id_is_dropped(host, tmp_path, mailbox_url):
    app, welcome, _ = _joined(host, tmp_path, mailbox_url)
    made = handlers.invite_link(host.root, "Mo", "shared", ("laifu",), owner="Eric", loop=host)
    other = _payload(made["url"])
    thief = GuestApp(tmp_path, "thief", mailbox_url)
    thief.device = app.device  # someone else's device id, with their own keys

    thief.join(other, req="join-0001")  # the victim's req too: its welcome must never go to them
    assert host.poll_once(wait=0) == 0

    assert thief.read() == []
    assert host.lane._store.read()[app.device].inbox == app.identity.inbox
    assert host.records.take_invite(other["invite"], other["secret"]).id == other["invite"]


# --- Revoke, Leave, remove one device ------------------------------------------


class _Lane(FakeLane):
    """FakeLane with the lane's peers, for revoke's sends and forgets."""

    def __init__(self):
        super().__init__()
        self.peers = {}
        self.forgotten = []

    def peer(self, peer_id):
        return self.peers.get(peer_id)

    def forget(self, peer_id):
        self.forgotten.append(peer_id)
        self.peers.pop(peer_id, None)


def _fake_loop(root):
    return loop_module.GuestLoop(root, home=root, lane=_Lane(), profile_names=lambda: set(PROFILES))


@pytest.mark.usefixtures("api")
def test_revoke_keeps_private_chats_unless_asked(root, monkeypatch):
    loop = _fake_loop(root)
    deleted = []
    monkeypatch.setattr(turns, "delete_chat", lambda url, key, chat_id: deleted.append(chat_id) or True)
    try:
        kept = add_guest(loop.records, "dev-a", name="Ann", mode="private")
        gone = add_guest(loop.records, "dev-b", name="Ben", mode="private")
        for guest, chat_id in ((kept, "chat_ann"), (gone, "chat_ben")):
            loop.lane.peers[guest.devices[0].id] = peer(guest.devices[0].id)
            loop.ledger.add_chat(ledger_module.Chat(chat_id, "laifu", guest.id, "private", 1))

        handlers.revoke(root, kept.id, loop=loop)
        handlers.revoke(root, gone.id, delete_chats=True, loop=loop)

        assert deleted == ["chat_ben"]
        assert loop.ledger.chat("chat_ann") is not None and loop.ledger.chat("chat_ann").mode == "private"
        assert loop.ledger.chat("chat_ben") is None
        assert loop.records.all() == []
        assert loop.lane.forgotten == ["dev-a", "dev-b"]
        assert [s[1] for s in loop.lane.sent] == [protocol.REVOKED, protocol.REVOKED]
    finally:
        loop.stop()


@pytest.mark.usefixtures("api")
def test_a_private_chat_that_wasnt_deleted_stays_private(root, monkeypatch):
    loop = _fake_loop(root)
    monkeypatch.setattr(turns, "delete_chat", lambda url, key, chat_id: False)
    try:
        guest = add_guest(loop.records, "dev-a", mode="private")
        loop.ledger.add_chat(ledger_module.Chat("chat_ann", "laifu", guest.id, "private", 1))
        shared = ledger_module.Chat("chat_all", "laifu", guest.id, "shared", 1)
        loop.ledger.add_chat(shared)

        handlers.revoke(root, guest.id, delete_chats=True, loop=loop)

        assert loop.ledger.chat("chat_all") == shared  # who started it stays known, one failed deletion or not
        assert loop.ledger.chat("chat_ann").mode == "private"
        assert "chat_ann" in loop.ledger.private_chat_ids()
    finally:
        loop.stop()


@pytest.mark.usefixtures("api")
def test_revoke_drops_the_guests_always_allows(root):
    """Ruling 3: a revoked guest's Always allows are gone with them."""
    loop = _fake_loop(root)
    try:
        guest = add_guest(loop.records, "dev-a")
        loop.ledger.allow(guest.id, "laifu", "recursive delete")
        assert loop.ledger.is_allowed(guest.id, "laifu", ["recursive delete"])

        handlers.revoke(root, guest.id, loop=loop)

        assert loop.ledger.allowed(guest.id, "laifu") == []
    finally:
        loop.stop()


def _running(api, host, app, turn="turn-1001"):
    api.stream = lambda session_id, body: Waits(api, [
        _frame("run.started", {"run_id": "run_1"}) + _frame("assistant.delta", {"delta": "Working"}), WAIT,
        _frame("run.cancelled", {}), _frame("done", {})])
    app.ask(protocol.SEND, send(turn, bot="laifu"))
    assert host.poll_once(wait=0) == 1
    assert _until(lambda: [k for k, _, _ in app.read()] == [protocol.STREAM])


@needs_node
def test_revoke_stops_a_running_turn_and_refuses_after(host, api, tmp_path, mailbox_url, fast, monkeypatch):
    app, welcome, _ = _joined(host, tmp_path, mailbox_url)
    _running(api, host, app)

    handlers.revoke(host.root, welcome["guest"], loop=host)

    assert [r["path"] for r in api.requests if r["path"].endswith("/stop")] == ["/v1/runs/run_1/stop"]
    kinds = [(k, b.get("code")) for k, _, b in app.read()]
    assert kinds == [(protocol.FAILED, "stopped"), (protocol.REVOKED, None)]
    assert host.ledger.get("turn-1001") is None and host.records.get(welcome["guest"]) is None
    assert host.ledger.orphaned(alive=set()) == []
    # The device's sender is gone: a later send is refused at the mailbox.
    with pytest.raises(mailbox_module.MailboxError):
        app.ask(protocol.SEND, send("turn-1002"))


@needs_node
def test_an_envelope_read_before_the_revoke_gets_revoked(host, api, tmp_path, mailbox_url, monkeypatch):
    app, welcome, _ = _joined(host, tmp_path, mailbox_url)
    app.ask(protocol.SEND, send("turn-1003"))
    real = host.lane.read_once

    def read_then_revoke(wait):
        read = real(wait)
        handlers.revoke(host.root, welcome["guest"], loop=host)  # the owner revokes while it's in hand
        return read

    monkeypatch.setattr(host.lane, "read_once", read_then_revoke)
    assert host.poll_once(wait=0) == 1

    assert api.streams() == []
    assert [k for k, _, _ in app.read()] == [protocol.REVOKED, protocol.REVOKED]
    assert host.ledger.get("turn-1003") is None


@needs_node
def test_leave_is_revoke_from_the_guest(host, api, tmp_path, mailbox_url):
    app, welcome, _ = _joined(host, tmp_path, mailbox_url, mode="private")
    host.ledger.add_chat(ledger_module.Chat("chat_mei", "laifu", welcome["guest"], "private", 1))
    host.ledger.allow(welcome["guest"], "laifu", "recursive delete")

    app.ask(protocol.LEAVE, {"req": "leave-0001"})
    assert host.poll_once(wait=0) == 1
    assert host.wait_idle(10)  # the Leave finishes off the reading thread

    assert [k for k, _, _ in app.read()] == [protocol.REVOKED]
    assert host.records.get(welcome["guest"]) is None
    assert host.lane._store.read() == {}
    assert app.device not in {row["sender"] for row in host.lane.mailbox().senders()}
    assert host.ledger.allowed(welcome["guest"], "laifu") == []
    assert host.ledger.chat("chat_mei") is not None  # Leave, like Revoke, keeps Private chats
    with pytest.raises(mailbox_module.MailboxError):
        app.ask(protocol.BOTS, {"req": "bots-0009"})


@needs_node
def test_removing_one_device_keeps_the_other(host, api, tmp_path, mailbox_url, fast):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url, name="phone")
    laptop, again, _ = _joined(host, tmp_path, mailbox_url, name="laptop", guest_id=welcome["guest"])
    assert again["guest"] == welcome["guest"]
    _running(api, host, phone)

    handlers.remove_device(host.root, welcome["guest"], phone.device, loop=host)

    assert [r["path"] for r in api.requests if r["path"].endswith("/stop")] == ["/v1/runs/run_1/stop"]
    assert [k for k, _, _ in phone.read()] == [protocol.FAILED, protocol.REVOKED]
    assert host.ledger.get("turn-1001").state == "failed"
    guest = host.records.get(welcome["guest"])
    assert guest.active and [d.id for d in guest.devices] == [laptop.device]
    with pytest.raises(mailbox_module.MailboxError):
        phone.ask(protocol.BOTS, {"req": "bots-0003"})

    laptop.ask(protocol.BOTS, {"req": "bots-0004"})
    assert host.poll_once(wait=0) == 1
    [(kind, _, reply)] = laptop.read()
    assert kind == protocol.REPLY and reply["ok"] is True


# --- Fix round 1: races and minors -----------------------------------------------


def _revocable(root, device_id="dev-a", **kwargs):
    loop = _fake_loop(root)
    guest = add_guest(loop.records, device_id, **kwargs)
    loop.lane.peers[device_id] = peer(device_id)
    return loop, guest


def _no_live_turns(loop):
    return loop.ledger.orphaned(alive=set()) == []


@pytest.mark.usefixtures("fast")
def test_a_revoke_between_a_sends_check_and_its_start_makes_no_run(root, api, monkeypatch):
    """Finding 1: the send's row is begun and checked, then a revoke runs whole before the
    worker is queued. The revoke couldn't stop a turn not yet queued, so the worker must not run it."""
    loop, guest = _revocable(root)
    real = loop.start_turn

    def revoke_first(*args, **kwargs):
        handlers.revoke(root, guest.id, loop=loop)
        return real(*args, **kwargs)

    monkeypatch.setattr(loop, "start_turn", revoke_first)
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2001"))
        assert loop.poll_once(wait=0) == 1
        settle(loop)

        assert api.streams() == []
        assert loop.ledger.get("turn-2001") is None
        assert _no_live_turns(loop)
    finally:
        loop.stop()


@pytest.mark.usefixtures("fast")
def test_a_turn_whose_guest_is_revoked_before_its_worker_starts_makes_no_run(root, api, monkeypatch):
    """Finding 1: the record goes revoked after the send's check, before the worker runs: no run."""
    loop, guest = _revocable(root)
    real = loop.start_turn

    def mark_first(*args, **kwargs):
        loop.records.revoke(guest.id)
        return real(*args, **kwargs)

    monkeypatch.setattr(loop, "start_turn", mark_first)
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2002"))
        assert loop.poll_once(wait=0) == 1
        settle(loop)

        assert api.streams() == []
        assert loop.ledger.get("turn-2002").state == "lost"
        assert _no_live_turns(loop)
    finally:
        loop.stop()


@pytest.mark.usefixtures("fast")
def test_a_send_begun_after_a_whole_revoke_starts_nothing_and_leaves_no_row(root, api, monkeypatch):
    """Finding 1: the send passed its checks, then a revoke ran whole before the ledger's begin."""
    loop, guest = _revocable(root)
    real = loop.ledger.begin
    calls = []

    def revoke_then_begin(*args, **kwargs):
        if not calls:
            calls.append(1)
            handlers.revoke(root, guest.id, loop=loop)
        return real(*args, **kwargs)

    monkeypatch.setattr(loop.ledger, "begin", revoke_then_begin)
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2003"))
        assert loop.poll_once(wait=0) == 1
        settle(loop)

        assert api.streams() == []
        assert loop.ledger.get("turn-2003") is None
        assert _no_live_turns(loop)
        assert [s[1] for s in loop.lane.sent] == [protocol.REVOKED, protocol.REVOKED]
    finally:
        loop.stop()


@pytest.mark.usefixtures("fast")
def test_a_send_begun_while_a_revoke_is_forgetting_the_guest_leaves_no_row(root, api, monkeypatch):
    """Finding 1: the begin lands after the revoke's ledger forget, while the record is still
    there (revoked). The send starts nothing, and the revoke leaves no row of the guest's behind."""
    import threading

    loop, guest = _revocable(root)
    at_forget, go = threading.Event(), threading.Event()
    real_forget, real_begin = loop.records.forget, loop.ledger.begin

    def paused_forget(guest_id):
        at_forget.set()
        assert go.wait(10)
        return real_forget(guest_id)

    def begin_during_revoke(*args, **kwargs):
        revoking.start()
        assert at_forget.wait(10)
        return real_begin(*args, **kwargs)

    revoking = threading.Thread(target=handlers.revoke, args=(root, guest.id), kwargs={"loop": loop})
    monkeypatch.setattr(loop.records, "forget", paused_forget)
    monkeypatch.setattr(loop.ledger, "begin", begin_during_revoke)
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2004"))
        assert loop.poll_once(wait=0) == 1
        go.set()
        revoking.join(10)
        assert not revoking.is_alive()
        settle(loop)

        assert api.streams() == []
        assert loop.ledger.get("turn-2004") is None
        assert _no_live_turns(loop)
    finally:
        go.set()
        loop.stop()


@pytest.mark.usefixtures("fast")
def test_a_run_whose_turn_was_ended_elsewhere_is_stopped_when_it_starts(root, api):
    """Finding 1: a revoke in another process (the CLI) ends the row lost while the run is being
    made. The worker stops the run as soon as it starts, without waiting for a batch."""
    loop, guest = _revocable(root)

    def ended_elsewhere(session_id, body):
        assert loop.ledger.end_lost("turn-2005")
        return Waits(api, [_frame("run.started", {"run_id": "run_1"}), WAIT, _frame("run.cancelled", {}),
                           _frame("done", {})])

    api.stream = ended_elsewhere
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2005"))
        assert loop.poll_once(wait=0) == 1
        settle(loop)

        assert [r["path"] for r in api.requests if r["path"].endswith("/stop")] == ["/v1/runs/run_1/stop"]
        assert loop.ledger.get("turn-2005").state == "lost"
        assert loop.lane.to("dev-a") == []
    finally:
        loop.stop()


@pytest.mark.usefixtures("fast")
def test_a_revoke_while_the_run_is_being_made_stops_it_before_revoke_returns(root, api, monkeypatch):
    """Finding 1: the revoke's Stop lands after the worker's last check, before Hermes made the
    run. The run is stopped at run.started, and revoke waits for the turn to close."""
    import threading

    loop, guest = _revocable(root)
    asked, started = threading.Event(), threading.Event()
    real_stop_turn, real_run_turn = loop.stop_turn, turns.run_turn

    def noting_stop(turn_id):
        found = real_stop_turn(turn_id)
        asked.set()
        return found

    def revoke_mid_start(*args, **kwargs):
        revoking.start()
        started.set()
        assert asked.wait(10)
        return real_run_turn(*args, **kwargs)

    revoking = threading.Thread(target=handlers.revoke, args=(root, guest.id), kwargs={"loop": loop})
    monkeypatch.setattr(loop, "stop_turn", noting_stop)
    monkeypatch.setattr(turns, "run_turn", revoke_mid_start)
    api.stream = lambda session_id, body: Waits(api, [_frame("run.started", {"run_id": "run_1"}), WAIT,
                                                      _frame("run.cancelled", {}), _frame("done", {})])
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2006"))
        assert loop.poll_once(wait=0) == 1
        assert started.wait(10)
        revoking.join(15)
        assert not revoking.is_alive()

        assert [r["path"] for r in api.requests if r["path"].endswith("/stop")] == ["/v1/runs/run_1/stop"]
        assert loop.ledger.get("turn-2006") is None
        assert _no_live_turns(loop)
        settle(loop)
    finally:
        loop.stop()


@needs_node
def test_two_joins_in_one_batch_claiming_one_device_id_give_the_second_no_welcome(host, tmp_path, mailbox_url):
    """Finding 2: the lane's peers are read once per batch, so the second join of a device id the
    first just took still reaches the loop. It is dropped: its key isn't the stored peer's."""
    first = _payload(handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)["url"])
    second = _payload(handlers.invite_link(host.root, "Mo", "shared", ("laifu",), owner="Eric", loop=host)["url"])
    app, thief = GuestApp(tmp_path, "a", mailbox_url), GuestApp(tmp_path, "thief", mailbox_url)
    thief.device = app.device
    app.join(first, req="join-0001")
    thief.join(second, req="join-0001")  # the same req too: the cached welcome must not go to them

    assert host.poll_once(wait=0) == 1

    assert [k for k, _, _ in app.read()] == [protocol.WELCOME]
    assert thief.read() == []
    assert host.lane._store.read()[app.device].inbox == app.identity.inbox
    assert host.records.take_invite(second["invite"], second["secret"]).id == second["invite"]


@pytest.mark.usefixtures("fast")
def test_leave_runs_off_the_loop_thread(root, api, monkeypatch):
    """Finding 3: one guest's Leave, waiting for their turn to close, doesn't hold up another
    guest's request in the same read. The turn closes stopped, then the guest is told revoked."""
    import threading

    loop, leaving = _revocable(root, "dev-a", name="Ann")
    other = add_guest(loop.records, "dev-b", name="Ben")
    loop.lane.peers["dev-b"] = peer("dev-b")
    go = threading.Event()
    waited = {}
    real_revoke = handlers.revoke

    def held_revoke(*args, **kwargs):
        waited["timed_out"] = not go.wait(5)
        return real_revoke(*args, **kwargs)

    monkeypatch.setattr(handlers, "revoke", held_revoke)
    api.stream = lambda session_id, body: Waits(api, [
        _frame("run.started", {"run_id": "run_1"}) + _frame("assistant.delta", {"delta": "Working"}), WAIT,
        _frame("run.cancelled", {}), _frame("done", {})])
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2007"))
        assert loop.poll_once(wait=0) == 1
        assert _until(lambda: loop.lane.to("dev-a", protocol.STREAM))

        loop.lane.deliver(peer("dev-a"), protocol.LEAVE, {"req": "leave-0001"})
        loop.lane.deliver(peer("dev-b"), protocol.BOTS, {"req": "bots-0001"})
        assert loop.poll_once(wait=0) == 2
        assert [r["ok"] for r in replies(loop.lane, "dev-b")] == [True]  # answered while the Leave waits
        go.set()
        settle(loop)

        assert waited == {"timed_out": False}
        after = [(s[1], s[3].get("code")) for s in loop.lane.to("dev-a") if s[1] != protocol.STREAM]
        assert after == [(protocol.FAILED, "stopped"), (protocol.REVOKED, None)]
        assert loop.records.get(leaving.id) is None and loop.records.get(other.id).active
        assert _no_live_turns(loop)
    finally:
        go.set()
        loop.stop()


@pytest.mark.usefixtures("api")
@pytest.mark.parametrize("where, error", [("endpoint", OSError("no .env")), ("endpoint", ValueError("bad")),
                                          ("delete", ValueError("api_url is an http(s) address"))])
def test_a_private_chat_whose_delete_raises_is_kept_and_the_revoke_finishes(root, monkeypatch, where, error):
    """Finding 4: what the endpoint or the delete raises (the errors end_guest_turns catches) keeps
    that chat Private, and the revoke goes on to forget the guest."""
    loop, guest = _revocable(root, mode="private")

    def raises(*args, **kwargs):
        raise error

    monkeypatch.setattr(turns, "api_endpoint" if where == "endpoint" else "delete_chat", raises)
    try:
        loop.ledger.add_chat(ledger_module.Chat("chat_ann", "laifu", guest.id, "private", 1))

        handlers.revoke(root, guest.id, delete_chats=True, loop=loop)

        assert "chat_ann" in loop.ledger.private_chat_ids()
        assert loop.records.get(guest.id) is None
    finally:
        loop.stop()


# --- PR review: interrupted joins, removals racing a send, runs that won't stop ------


@needs_node
def test_a_join_whose_welcome_was_neither_kept_nor_sent_finishes_on_the_next_try(host, tmp_path, mailbox_url,
                                                                               monkeypatch):
    """A crash between the join's record and its welcome (here: the welcome's keep and send both
    fail): the same device asking again is welcomed, with a token that works, not already_joined."""
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), owner="Eric", loop=host)
    invite = _payload(made["url"])
    app = GuestApp(tmp_path, "a", mailbox_url)
    real_send, real_keep = host.lane.send, host.ledger.remember_reply

    def fail_welcome(p, kind, message_id, body):
        if kind == protocol.WELCOME:
            raise mailbox_module.MailboxError("unreachable", "the guest's mailbox didn't answer")
        return real_send(p, kind, message_id, body)

    def fail_keep(*args, **kwargs):
        raise ledger_module.sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(host.lane, "send", fail_welcome)
    monkeypatch.setattr(host.ledger, "remember_reply", fail_keep)
    app.join(invite, message_id="join-try1")
    host.poll_once(wait=0)
    assert app.read() == [] and len(host.records.all()[0].devices) == 1
    monkeypatch.setattr(host.lane, "send", real_send)
    monkeypatch.setattr(host.ledger, "remember_reply", real_keep)

    app.join(invite, message_id="join-try2")
    assert host.poll_once(wait=0) == 1

    [(kind, _, welcome)] = app.read()
    assert kind == protocol.WELCOME and welcome["guest"] == host.records.all()[0].id
    app.send_token = welcome["token"]
    app.ask(protocol.BOTS, {"req": "bots-0006"})
    assert host.poll_once(wait=0) == 1
    assert app.read()[0][2]["ok"] is True


@pytest.mark.usefixtures("api")
def test_a_rejoin_with_a_wrong_secret_is_still_already_joined(root):
    loop = _fake_loop(root)
    try:
        invite, secret = loop.records.invite("Ann", "shared", ("laifu",))
        assert loop.records.used_invite(invite.id, secret) is None  # unused
        loop.records.join(invite.id, secret, records_module.Device(id="dev-a", name="phone", joined_at=0,
                                                                   last_seen=0))
        assert loop.records.used_invite(invite.id, secret).id == invite.id
        assert loop.records.used_invite(invite.id, "wrong") is None
        assert loop.records.used_invite("nope", secret) is None
    finally:
        loop.stop()


@pytest.mark.usefixtures("fast")
def test_a_send_racing_its_devices_removal_starts_no_run(root, api, monkeypatch):
    """The send's device check passes, then the device is removed whole before the turn's begin:
    the read after the begin sees the device gone, so nothing runs and the device is told."""
    loop, guest = _revocable(root)
    real_begin = loop.ledger.begin

    def remove_first(*args, **kwargs):
        loop.records.remove_device(guest.id, "dev-a")
        loop.end_guest_turns(guest.id)
        return real_begin(*args, **kwargs)

    monkeypatch.setattr(loop.ledger, "begin", remove_first)
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2101"))
        assert loop.poll_once(wait=0) == 1
        settle(loop)

        assert api.streams() == []
        assert loop.ledger.get("turn-2101").state == "failed"
        assert _no_live_turns(loop)
        assert [s[1] for s in loop.lane.sent] == [protocol.REVOKED]
    finally:
        loop.stop()


@pytest.mark.usefixtures("api")
def test_a_revoke_whose_run_wont_stop_keeps_the_turn_live_and_finishes_when_it_does(root, monkeypatch):
    """A turn no worker here runs, whose run Hermes didn't say stopped: the row stays live (the
    hooks keep the guest's rules on it), the revoke raises run_still_going with the guest kept
    revoked, and revoking again once the stop goes through finishes it."""
    loop, guest = _revocable(root)
    stops = []
    monkeypatch.setattr(turns, "stop_run", lambda url, key, run_id: stops.append(run_id) or False)
    try:
        loop.ledger.begin("turn-2102", guest.id, "chat_1", "laifu")
        loop.ledger.set_run("turn-2102", "run_7")

        with pytest.raises(records_module.GuestRecordError) as refused:
            handlers.revoke(root, guest.id, loop=loop)
        assert refused.value.code == "run_still_going"
        assert stops == ["run_7"]
        assert loop.ledger.get("turn-2102").state == "running"
        assert not loop.records.get(guest.id).active

        monkeypatch.setattr(turns, "stop_run", lambda url, key, run_id: True)
        handlers.revoke(root, guest.id, loop=loop)
        assert loop.ledger.get("turn-2102") is None and loop.records.get(guest.id) is None
    finally:
        loop.stop()


@pytest.mark.usefixtures("api")
def test_a_removal_whose_sender_delete_failed_finishes_when_asked_again(root, monkeypatch):
    loop, guest = _revocable(root)
    real_forget = loop.lane.forget

    def fail_forget(peer_id):
        raise mailbox_module.MailboxError("unreachable", "the mailbox didn't answer")

    monkeypatch.setattr(loop.lane, "forget", fail_forget)
    try:
        with pytest.raises(mailbox_module.MailboxError):
            handlers.remove_device(root, guest.id, "dev-a", loop=loop)
        assert loop.lane.peer("dev-a") is not None
        monkeypatch.setattr(loop.lane, "forget", real_forget)

        handlers.remove_device(root, guest.id, "dev-a", loop=loop)
        assert loop.lane.peer("dev-a") is None and loop.lane.forgotten == ["dev-a"]
        with pytest.raises(records_module.GuestRecordError):
            handlers.remove_device(root, guest.id, "dev-a", loop=loop)  # nothing left to finish
    finally:
        loop.stop()


@pytest.mark.usefixtures("api")
def test_a_removal_whose_run_wouldnt_stop_stops_it_when_asked_again(root, monkeypatch):
    loop, guest = _revocable(root)
    monkeypatch.setattr(turns, "stop_run", lambda url, key, run_id: False)
    try:
        loop.ledger.begin("turn-2103", guest.id, "chat_1", "laifu")
        loop.ledger.set_run("turn-2103", "run_8")
        with pytest.raises(records_module.GuestRecordError) as refused:
            handlers.remove_device(root, guest.id, "dev-a", loop=loop)
        assert refused.value.code == "run_still_going"
        assert loop.ledger.get("turn-2103").state == "running"

        monkeypatch.setattr(turns, "stop_run", lambda url, key, run_id: True)
        handlers.remove_device(root, guest.id, "dev-a", loop=loop)
        assert loop.ledger.get("turn-2103").state == "lost"
        assert loop.lane.peer("dev-a") is None
        assert [s[1] for s in loop.lane.to(peer("dev-a"))] == [protocol.REVOKED]  # told on the retry
    finally:
        loop.stop()


@pytest.mark.usefixtures("fast")
def test_a_revoke_whose_running_turns_stop_wasnt_confirmed_silences_its_worker(root, api, monkeypatch):
    """A turn this loop runs, whose run Hermes didn't confirm stopped: the revoke raises
    run_still_going and the row stays live for the hooks, but the worker sends nothing more of
    it; once a stop goes through, the next pass ends it lost and finishes the revoke."""
    loop, guest = _revocable(root)
    api.stream = lambda session_id, body: Waits(api, [
        _frame("run.started", {"run_id": "run_1"}) + _frame("assistant.delta", {"delta": "Working"}), WAIT,
        _frame("assistant.delta", {"delta": " on the secret"}), WAIT, _frame("done", {})])
    real_end = loop.end_guest_turns
    monkeypatch.setattr(loop, "end_guest_turns", lambda guest_id: real_end(guest_id, timeout=0.3))
    monkeypatch.setattr(turns, "stop_run", lambda url, key, run_id: False)
    try:
        loop.lane.deliver(peer("dev-a"), protocol.SEND, send("turn-2104"))
        assert loop.poll_once(wait=0) == 1
        assert _until(lambda: loop.lane.to(peer("dev-a"), protocol.STREAM))

        real_wait = loop._pool.wait_for

        def output_while_waiting(ids, timeout):
            api.posted.release()  # Hermes goes on with the run while the revoke waits
            time.sleep(0.2)
            return real_wait(ids, timeout)

        monkeypatch.setattr(loop._pool, "wait_for", output_while_waiting)
        with pytest.raises(records_module.GuestRecordError) as refused:
            handlers.revoke(root, guest.id, loop=loop)
        assert refused.value.code == "run_still_going"
        api.posted.release()
        assert _until(lambda: "turn-2104" not in loop._pool.alive())

        streamed = json.dumps([s[3] for s in loop.lane.to(peer("dev-a"))])
        assert "secret" not in streamed  # nothing Hermes said after the revoke went
        assert loop.lane.to(peer("dev-a"), protocol.FAILED) == [] and loop.lane.to(peer("dev-a"), protocol.DONE) == []
        assert loop.ledger.get("turn-2104").state == "running"  # the hooks still hold it to the guest's rules

        monkeypatch.setattr(turns, "stop_run", lambda url, key, run_id: True)
        # The next pass ends it lost, and finishes the revoke left half-done (the row goes with the guest).
        assert _until(lambda: loop.poll_once(wait=0) is not None and loop.wait_idle(5)
                      and loop.records.get(guest.id) is None)
        assert loop.ledger.get("turn-2104") is None
    finally:
        loop.stop()


def test_an_invite_for_a_bot_with_no_api_server_is_refused_before_anything_is_made(host, monkeypatch):
    # The join would work and every chat after it fail: the owner hears it when sharing instead.
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: profile != "kumo")
    with pytest.raises(records_module.GuestRecordError) as refused:
        handlers.invite_link(host.root, "Mei", "shared", ("laifu", "kumo"), owner="Eric", loop=host)
    assert refused.value.code == "bot_not_ready"
    assert "kumo" in refused.value.message and "laifu" not in refused.value.message
    assert host.records.invite_ids() == set()


@pytest.mark.parametrize("profile", ["default", "laifu"])
def test_serves_guests_requires_live_scoped_room_setup(tmp_path, monkeypatch, profile):
    from contextlib import nullcontext
    from test_room_setup import FakeHermes

    setup = handlers.room_setup
    fake = FakeHermes(tmp_path)
    home = fake.home(profile)
    home.mkdir(parents=True, exist_ok=True)
    fake.serve()
    hermes = fake.adapter()
    scopes = []
    monkeypatch.delenv("HERMES_YOLO_MODE", raising=False)
    monkeypatch.setattr(setup.Hermes, "load", lambda: hermes)
    monkeypatch.setattr(setup, "profile_scope", lambda name: nullcontext(scopes.append(name)))
    monkeypatch.setattr(setup, "_answers", lambda *_: pytest.fail("no port probes under the guest lock"))
    fake.save_env(tmp_path, setup.KEY_ENV, "a" * 64)
    if profile != "default":
        fake.save_env(home, setup.KEY_ENV, "b" * 64)
    # A usable key and a live listener aren't enough without the room ceiling.
    assert not handlers.serves_guests(tmp_path, profile)
    setup.apply(hermes, home, profile)
    fake.config_writes.clear()
    fake.env_writes.clear()
    assert handlers.serves_guests(tmp_path, profile)
    assert scopes == [profile, profile]
    monkeypatch.setenv("HERMES_YOLO_MODE", "1")
    assert not handlers.serves_guests(tmp_path, profile)
    monkeypatch.delenv("HERMES_YOLO_MODE")
    fake.serve(live=False)
    assert not handlers.serves_guests(tmp_path, profile)
    fake.serve()
    fake.status["platforms"]["api_server"]["writer_pid"] += 1
    assert not handlers.serves_guests(tmp_path, profile)
    fake.status = None
    assert not handlers.serves_guests(tmp_path, profile)
    fake.serve()
    (home / ".env").unlink()
    assert not handlers.serves_guests(tmp_path, profile)
    assert not fake.config_writes and not fake.env_writes


def test_a_multi_bot_readiness_check_reuses_hermes_and_toolset_choices(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from test_room_setup import FakeHermes

    setup = handlers.room_setup
    fake = FakeHermes(tmp_path)
    for profile in ("laifu", "kumo"):
        fake.home(profile).mkdir(parents=True, exist_ok=True)
    fake.serve()
    hermes = fake.adapter()
    scopes = []
    monkeypatch.delenv("HERMES_YOLO_MODE", raising=False)
    monkeypatch.setattr(setup, "profile_scope", lambda name: nullcontext(scopes.append(name)))
    monkeypatch.setattr(setup, "_answers", lambda *_: pytest.fail("no port probes under the guest lock"))
    fake.save_env(tmp_path, setup.KEY_ENV, "a" * 64)
    for profile in ("laifu", "kumo"):
        setup.apply(hermes, fake.home(profile), profile)
    fake.config_writes.clear()
    fake.env_writes.clear()
    loads, choices = [], []
    real_choices = setup.guest_toolset_choices
    monkeypatch.setattr(setup.Hermes, "load", lambda: loads.append(1) or hermes)
    monkeypatch.setattr(setup, "guest_toolset_choices", lambda h: choices.append(1) or real_choices(h))
    handlers.refuse_unready(tmp_path, ("laifu", "kumo"))
    assert loads == [1] and choices == [1]
    assert scopes == ["laifu", "kumo"]
    assert not fake.config_writes and not fake.env_writes


def test_a_blocker_that_setup_cannot_clear_is_named_in_the_owner_refusal(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from test_room_setup import FakeHermes

    setup = handlers.room_setup
    fake = FakeHermes(tmp_path)
    fake.home("laifu").mkdir(parents=True, exist_ok=True)
    fake.serve()
    hermes = fake.adapter()
    monkeypatch.delenv("HERMES_YOLO_MODE", raising=False)
    monkeypatch.setattr(setup.Hermes, "load", lambda: hermes)
    monkeypatch.setattr(setup, "profile_scope", lambda name: nullcontext())
    monkeypatch.setattr(setup, "_answers", lambda *_: pytest.fail("no port probes under the guest lock"))
    fake.save_env(tmp_path, setup.KEY_ENV, "a" * 64)
    setup.apply(hermes, fake.home("laifu"), "laifu")
    fake.config_writes.clear()
    fake.env_writes.clear()
    monkeypatch.setenv("HERMES_YOLO_MODE", "1")
    with pytest.raises(records_module.GuestRecordError) as refused:
        handlers.refuse_unready(tmp_path, ("laifu",))
    assert refused.value.code == "bot_not_ready"
    assert "laifu" in refused.value.message and "HERMES_YOLO_MODE" in refused.value.message
    assert "Settings > Multiplayer > Set up" in refused.value.message
    assert not fake.config_writes and not fake.env_writes
    # The blocker still reaches the owner when the bot has no usable API server key yet.
    monkeypatch.setattr(handlers.guest_turns, "api_endpoint",
                        lambda *_, **__: (_ for _ in ()).throw(RuntimeError("no API server key")))
    with pytest.raises(records_module.GuestRecordError) as refused:
        handlers.refuse_unready(tmp_path, ("laifu",))
    assert "laifu" in refused.value.message and "HERMES_YOLO_MODE" in refused.value.message
    assert not fake.config_writes and not fake.env_writes


def test_a_refused_guest_request_logs_its_code_only(caplog):
    with caplog.at_level("INFO", logger=handlers.logger.name):
        reply = handlers.refused({"req": "req-0001", "text": "secret words"}, "api_server_off")
    assert reply["code"] == "api_server_off"
    assert "Guest request refused: api_server_off" in caplog.text
    assert "secret words" not in caplog.text


def test_another_devices_invite_checks_the_guests_own_bots(host, monkeypatch):
    # The new device gets the guest's bots as they are, whatever the request names.
    guest_id = add_guest(host.records, "dev-a", bots=("kumo",)).id
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: profile != "kumo")
    with pytest.raises(records_module.GuestRecordError) as refused:
        handlers.invite_link(host.root, "Mei", "shared", ("laifu",), guest_id=guest_id, owner="Eric", loop=host)
    assert refused.value.code == "bot_not_ready" and "kumo" in refused.value.message
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: profile != "laifu")
    handlers.invite_link(host.root, "Mei", "shared", ("laifu",), guest_id=guest_id, owner="Eric", loop=host)


def test_an_invite_for_a_revoked_or_unknown_guest_answers_unknown_guest_not_bot_not_ready(host, monkeypatch):
    # No Set up would help: the guest is gone, so that's what the owner hears.
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: False)
    revoked = add_guest(host.records, "dev-a", bots=("kumo",)).id
    host.records.revoke(revoked)
    for guest_id in (revoked, "g_" + "0" * 16):
        with pytest.raises(records_module.GuestRecordError) as refused:
            handlers.invite_link(host.root, "Mei", "shared", ("kumo",), guest_id=guest_id, owner="Eric", loop=host)
        assert refused.value.code == "unknown_guest"


def test_records_update_vets_bots_against_the_ones_it_replaces(host):
    guest_id = add_guest(host.records, "dev-a", bots=("kumo",)).id
    seen = []
    host.records.update(guest_id, bots=("kumo", "laifu"), vet_bots=lambda had, given: seen.append((had, given)))
    assert seen == [(("kumo",), ("kumo", "laifu"))]
    with pytest.raises(records_module.GuestRecordError):
        host.records.update(guest_id, bots=("laifu",), vet_bots=lambda had, given: (_ for _ in ()).throw(
            records_module.GuestRecordError("bot_not_ready", "no")))
    assert host.records.get(guest_id).bots == ("kumo", "laifu")
    host.records.update(guest_id, name="Mei", vet_bots=lambda had, given: seen.append("called"))
    assert "called" not in seen


def test_serves_guests_is_false_when_hermes_or_the_home_cant_be_read(tmp_path, monkeypatch):
    monkeypatch.setattr(handlers.room_setup.Hermes, "load", lambda: object())
    for error in (OSError("unreadable"), ValueError("bad config")):
        def endpoint(home, profile, *, hermes, error=error):
            raise error
        monkeypatch.setattr(turns, "api_endpoint", endpoint)
        assert handlers.serves_guests(tmp_path, "laifu") is False


@needs_node
@pytest.mark.parametrize("device", [False, True])
def test_profile_rename_during_join_rolls_back_until_owner_repairs(root, tmp_path, mailbox_url, monkeypatch, device):
    monkeypatch.setenv(links_module.ENV_URL, mailbox_url)
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: (home / "profiles" / profile).is_dir())
    for bot in ("laifu", "kumo"):
        (root / "profiles" / bot).mkdir(parents=True)
    host = loop_module.GuestLoop(root, home=root)
    try:
        existing = add_guest(host.records, "dev-first", bots=("laifu", "kumo")) if device else None
        made = handlers.invite_link(root, "Mei", "shared", ("laifu", "kumo"), loop=host,
                                    guest_id=existing.id if existing else None)
        invite = _payload(made["url"])
        app = GuestApp(tmp_path, "second", mailbox_url)
        admit = host.lane.admit

        def race(peer):
            token = admit(peer)
            (root / "profiles" / "kumo").rename(root / "profiles" / "renamed")
            return token

        monkeypatch.setattr(host.lane, "admit", race)
        app.join(invite)
        assert host.poll_once(wait=0) == 1
        assert app.read() == [(protocol.REPLY, protocol.reply_id("join-0001"),
                               protocol.reply_body("join-0001", code="stale_bot"))]
        assert host.records.by_device(app.device) is None and host.lane._store.read() == {}
        assert app.device not in {row["sender"] for row in host.lane.mailbox().senders()}
        host.records.check_invite(invite["invite"], invite["secret"])
        monkeypatch.setattr(host.lane, "admit", admit)
        if existing:
            host.records.update(existing.id, bots=("laifu",))
        else:
            # A new guest has no row the owner can repair. A fresh invite is needed.
            assert not host.records.all()
            invite = _payload(handlers.invite_link(root, "Mei", "shared", ("laifu",), loop=host)["url"])
        app.join(invite, req="join-0002")
        assert host.poll_once(wait=0) == 1
        assert app.read()[0][0] == protocol.WELCOME
        joined = host.records.by_device(app.device)
        assert joined.bots == ("laifu",)
        if existing:
            assert joined.id == existing.id and host.records.by_device("dev-first").id == joined.id
    finally:
        host.stop()
        assert host.wait_idle(10)


@needs_node
@pytest.mark.parametrize("device", [False, True])
def test_join_rechecks_grant_after_admit_and_can_retry(host, tmp_path, mailbox_url, monkeypatch, device):
    existing = add_guest(host.records, "dev-first", bots=("laifu",)) if device else None
    made = handlers.invite_link(host.root, "Mei", "shared", ("laifu",), loop=host,
                                guest_id=existing.id if existing else None)
    invite = _payload(made["url"])
    app = GuestApp(tmp_path, "second", mailbox_url)
    admit = host.lane.admit
    seen = []

    def deny(home, profile, **_):
        seen.append((profile, records_module._thread_lock.locked()))
        return False

    def race(peer):
        token = admit(peer)
        if existing:
            host.records.update(existing.id, bots=("kumo",))
        monkeypatch.setattr(handlers, "serves_guests", deny)
        return token

    monkeypatch.setattr(host.lane, "admit", race)
    app.join(invite)
    assert host.poll_once(wait=0) == 1
    assert app.read() == [(protocol.REPLY, protocol.reply_id("join-0001"),
                           protocol.reply_body("join-0001", code="bot_not_ready"))]
    assert seen == [("kumo" if device else "laifu", True)]
    assert host.records.by_device(app.device) is None and host.lane._store.read() == {}
    assert app.device not in {row["sender"] for row in host.lane.mailbox().senders()}
    host.records.check_invite(invite["invite"], invite["secret"])
    monkeypatch.setattr(host.lane, "admit", admit)
    monkeypatch.setattr(handlers, "serves_guests", lambda *_, **__: True)
    app.join(invite, req="join-0002")
    assert host.poll_once(wait=0) == 1
    assert app.read()[0][0] == protocol.WELCOME
