"""The owner's guest lane: its own identity and inbox, admitting guests, reading what they send."""
import importlib.util
import json
import os
import pathlib
import stat
import sys
import types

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


sealing = _load("conduit_push.sealing", ROOT / "sealing.py")
identity_module = _load("conduit_push.room_identity", ROOT / "room_identity.py")
envelope = _load("conduit_push.room_envelope", ROOT / "room_envelope.py")
mailbox_module = _load("conduit_push.room_mailbox", ROOT / "room_mailbox.py")
protocol = _load("conduit_push.guest_protocol", ROOT / "guest_protocol.py")
links_module = _load("conduit_push.room_links", ROOT / "room_links.py")
lane_module = _load("conduit_push.guest_lane", ROOT / "guest_lane.py")

TURN = "turn-0001"


def _peer_for(guest, url, lane):
    return lane_module.GuestPeer(id="guest-1", inbox=guest.inbox, sign_public=guest.signing_public,
                                 seal_public=guest.sealing_public, mailbox_url=url, send_token="unused-token-1234")


@pytest.fixture
def lane(tmp_path, mailbox_url, monkeypatch):
    monkeypatch.setenv(links_module.ENV_URL, mailbox_url)
    return lane_module.GuestLane(tmp_path / "owner")


@pytest.fixture
def guest(tmp_path):
    return identity_module.load_or_create(tmp_path / "guest")


def _sealed(guest, lane, *, link="guest-1", kind=protocol.SEND, message_id="m-1", body=None, at=None):
    owner = lane.identity()
    return envelope.seal(guest, link=link, recipient_sign=owner.signing_public, recipient_seal=owner.sealing_public,
                         message_id=message_id, kind=kind, body=body or protocol.send_body(TURN, "chat-1", "hi"),
                         at=at)


def _leave(url, lane, token, data, key):
    mailbox_module.send(url, lane.identity().inbox, token, data, idempotency_key=key)


def test_the_guest_lane_has_its_own_identity(tmp_path):
    root = tmp_path / "owner"
    lane = lane_module.GuestLane(root)

    assert lane.identity().inbox != identity_module.load_or_create(root).inbox
    assert lane.identity().inbox == lane_module.GuestLane(root).identity().inbox
    assert (root / "conduit-guests" / "identity.json").is_file()
    assert (root / "conduit-rooms" / "identity.json").is_file()


def test_the_lane_reads_its_identity_once(tmp_path, monkeypatch):
    lane = lane_module.GuestLane(tmp_path / "owner")
    first = lane.identity()
    loads = []
    monkeypatch.setattr(identity_module, "load_or_create", lambda *args, **kwargs: loads.append(args))

    assert lane.identity() is first
    assert loads == []


def test_an_admitted_guest_sends_and_the_lane_opens_it(lane, guest, mailbox_url):
    token = lane.admit(_peer_for(guest, mailbox_url, lane))
    _leave(mailbox_url, lane, token, _sealed(guest, lane), "m-1")

    [(peer, opened)] = lane.read_once(wait=1)

    assert peer.id == "guest-1"
    assert opened.header.kind == protocol.SEND
    assert protocol.parse_send(opened.body) == protocol.GuestSend(TURN, "chat-1", "hi")
    assert lane.read_once(wait=0) == []


def test_peers_are_kept_owner_only_and_survive_a_new_lane(lane, guest, mailbox_url, tmp_path):
    peer = _peer_for(guest, mailbox_url, lane)
    lane.admit(peer)

    path = tmp_path / "owner" / "conduit-guests" / "peers.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert lane_module._PeerStore(tmp_path / "owner").read() == {"guest-1": peer}


def test_an_envelope_from_an_unknown_link_is_dropped_and_acked(lane, guest, mailbox_url):
    lane.admit(_peer_for(guest, mailbox_url, lane))
    # A sender the mailbox accepts, but whose link the lane never admitted.
    stranger = lane.mailbox()
    stranger.put_sender("stranger", "stranger-token-12345")
    _leave(mailbox_url, lane, "stranger-token-12345", _sealed(guest, lane, link="stranger"), "m-2")

    assert lane.read_once(wait=1) == []
    assert lane.read_once(wait=0) == []
    assert lane.mailbox().fetch(after=0, wait=0)[0] == []


def test_an_envelope_signed_by_another_key_is_dropped(lane, guest, mailbox_url, tmp_path):
    token = lane.admit(_peer_for(guest, mailbox_url, lane))
    forger = identity_module.load_or_create(tmp_path / "forger")
    # Sent with the guest's own token, under the guest's link, but signed by someone else.
    _leave(mailbox_url, lane, token, _sealed(forger, lane), "m-3")
    # And one from the guest's inbox whose signed header was changed after signing.
    changed = json.loads(_sealed(guest, lane, message_id="m-4"))
    changed["at"] += 1
    _leave(mailbox_url, lane, token, json.dumps(changed).encode("ascii"), "m-4")

    assert lane.read_once(wait=1) == []
    assert lane.mailbox().fetch(after=0, wait=0)[0] == []


def test_an_envelope_of_another_kind_is_dropped_and_acked(lane, guest, mailbox_url):
    token = lane.admit(_peer_for(guest, mailbox_url, lane))
    _leave(mailbox_url, lane, token, _sealed(guest, lane, kind="link.accept", body={"x": 1}), "m-5")

    assert lane.read_once(wait=1) == []
    assert lane.mailbox().fetch(after=0, wait=0)[0] == []


def test_a_guest_sent_owner_kind_is_dropped_and_acked(lane, guest, mailbox_url):
    # guest.stream, guest.done and guest.failed go from the lane to a guest, never the other way.
    token = lane.admit(_peer_for(guest, mailbox_url, lane))
    for number, (kind, body) in enumerate([(protocol.DONE, protocol.done_body(TURN, 0, "hi", {})),
                                           (protocol.STREAM, protocol.stream_body(TURN, 0, [{"t": "delta",
                                                                                             "text": "x"}])),
                                           (protocol.FAILED, protocol.failed_body(TURN, 0, "turn_failed"))]):
        _leave(mailbox_url, lane, token, _sealed(guest, lane, kind=kind, body=body, message_id=f"o-{number}"),
               f"o-{number}")

    assert lane.read_once(wait=1) == []
    assert lane.mailbox().fetch(after=0, wait=0)[0] == []


def test_a_guest_cannot_send_as_another_admitted_guest(lane, guest, mailbox_url, tmp_path):
    other = identity_module.load_or_create(tmp_path / "guest-b")
    token_a = lane.admit(_peer_for(guest, mailbox_url, lane))
    lane.admit(lane_module.GuestPeer(id="guest-2", inbox=other.inbox, sign_public=other.signing_public,
                                     seal_public=other.sealing_public, mailbox_url=mailbox_url,
                                     send_token="unused-token-5678"))
    # Guest A, with its own token, names guest B's link: signed by A, so as B it checks neither sender nor key.
    _leave(mailbox_url, lane, token_a, _sealed(guest, lane, link="guest-2", message_id="m-x"), "m-x")
    # And signed by B's key too, still sent with A's token: the mailbox sender is A's, so it's dropped.
    _leave(mailbox_url, lane, token_a, _sealed(other, lane, link="guest-2", message_id="m-y"), "m-y")

    assert lane.read_once(wait=1) == []
    assert lane.mailbox().fetch(after=0, wait=0)[0] == []


def test_something_that_is_not_an_envelope_is_dropped_and_acked(lane, guest, mailbox_url):
    token = lane.admit(_peer_for(guest, mailbox_url, lane))
    _leave(mailbox_url, lane, token, b"not an envelope", "m-6")
    _leave(mailbox_url, lane, token, _sealed(guest, lane, message_id="m-7"), "m-7")

    [(_, opened)] = lane.read_once(wait=1)

    assert opened.header.id == "m-7"
    assert lane.mailbox().fetch(after=0, wait=0)[0] == []


def test_forget_removes_the_sender(lane, guest, mailbox_url):
    token = lane.admit(_peer_for(guest, mailbox_url, lane))
    lane.forget("guest-1")

    with pytest.raises(mailbox_module.MailboxError):
        _leave(mailbox_url, lane, token, _sealed(guest, lane), "m-8")
    assert lane_module._PeerStore(lane.root).read() == {}


def test_forgetting_an_unknown_guest_does_nothing(lane):
    lane.forget("nobody")


def test_the_lane_sends_to_a_guest_who_opens_it(lane, guest, mailbox_url):
    owner = lane.identity()
    guest_inbox = mailbox_module.Mailbox(mailbox_url, guest)
    guest_inbox.register()
    guest_inbox.put_sender("owner", "owner-token-123456")
    peer = lane_module.GuestPeer(id="guest-1", inbox=guest.inbox, sign_public=guest.signing_public,
                                 seal_public=guest.sealing_public, mailbox_url=mailbox_url,
                                 send_token="owner-token-123456")

    lane.send(peer, protocol.STREAM, protocol.message_id(TURN, 0),
              protocol.stream_body(TURN, 0, [{"t": "delta", "text": "hello"}]))
    lane.send(peer, protocol.STREAM, protocol.message_id(TURN, 0),
              protocol.stream_body(TURN, 0, [{"t": "delta", "text": "hello"}]))

    [delivered], _ = guest_inbox.fetch(after=0, wait=1)
    opened = envelope.open_envelope(guest, delivered.body, owner.signing_public)
    assert (opened.header.link, opened.header.kind, opened.header.id) == ("guest-1", protocol.STREAM, "g.turn-0001.0")
    assert opened.body["items"] == [{"t": "delta", "text": "hello"}]


def test_a_guest_the_lane_cant_use_is_refused(lane, guest, mailbox_url):
    peer = _peer_for(guest, mailbox_url, lane)
    for bad in (lane_module.GuestPeer(**{**peer.__dict__, "id": "has space"}),
                lane_module.GuestPeer(**{**peer.__dict__, "inbox": "x" * 43})):
        with pytest.raises(lane_module.GuestLaneError):
            lane.admit(bad)


class _Refusing:
    """A mailbox whose every read raises ``error``."""

    def __init__(self, error):
        self.error = error
        self.url = "http://127.0.0.1:1"

    def fetch(self, after=0, limit=50, wait=0):
        raise self.error


def test_a_statusless_bad_answer_raises(tmp_path):
    lane = lane_module.GuestLane(tmp_path / "owner")
    lane._mailbox = _Refusing(mailbox_module.MailboxError("bad_answer", "odd", status=None))

    with pytest.raises(lane_module.GuestLaneError) as refused:
        lane.read_once(wait=0)
    assert refused.value.code == "mailbox_bad_answer"


@pytest.mark.parametrize("status", [400, 403, 500])
def test_a_permanent_bad_answer_raises(tmp_path, status):
    lane = lane_module.GuestLane(tmp_path / "owner")
    lane._mailbox = _Refusing(mailbox_module.MailboxError("bad_answer", "odd", status=status))

    with pytest.raises(lane_module.GuestLaneError) as refused:
        lane.read_once(wait=0)
    assert refused.value.code == "mailbox_bad_answer"


def test_a_retryable_bad_answer_is_left_for_the_caller_to_wait_out(tmp_path):
    assert lane_module.RETRYABLE_STATUSES == frozenset({429, 502, 503, 504, 507})
    lane = lane_module.GuestLane(tmp_path / "owner")
    lane._mailbox = _Refusing(mailbox_module.MailboxError("bad_answer", "down", status=503))

    with pytest.raises(mailbox_module.MailboxError) as busy:
        lane.read_once(wait=0)
    assert busy.value.retryable and busy.value.status == 503


class _AckRefusing:
    """A mailbox that reads one envelope and raises ``error`` when it is acked."""

    def __init__(self, error):
        self.error = error
        self.url = "http://127.0.0.1:1"

    def fetch(self, after=0, limit=50, wait=0):
        return [types.SimpleNamespace(seq=1, body=b"not an envelope", sender="x")], 1

    def ack(self, through):
        raise self.error


@pytest.mark.parametrize("status", [None, 0, 400, 500])
def test_a_permanent_bad_answer_from_an_ack_raises_as_from_a_read(tmp_path, status):
    lane = lane_module.GuestLane(tmp_path / "owner")
    lane._mailbox = _AckRefusing(mailbox_module.MailboxError("bad_answer", "odd", status=status))

    with pytest.raises(lane_module.GuestLaneError) as refused:
        lane.read_once(wait=0)
    assert refused.value.code == "mailbox_bad_answer"


def test_a_retryable_bad_answer_from_an_ack_is_left_for_the_caller_to_wait_out(tmp_path):
    lane = lane_module.GuestLane(tmp_path / "owner")
    lane._mailbox = _AckRefusing(mailbox_module.MailboxError("bad_answer", "down", status=503))

    with pytest.raises(mailbox_module.MailboxError) as busy:
        lane.read_once(wait=0)
    assert busy.value.retryable and busy.value.status == 503
