"""A guest's notifications: a pairing of their own kept on the device, sealed pushes to that guest only."""
import base64
import os
import secrets
import sys
import threading
import time

import pytest

from test_guest_loop import (FakeApi, FakeLane, KEY, _load, ROOT, add_guest, make_loop, peer, replies,  # noqa: F401
                             send, settle)

guest_push = _load("conduit_push.guest_push", ROOT / "guest_push.py")
handlers = _load("conduit_push.guest_handlers", ROOT / "guest_handlers.py")
client = sys.modules["conduit_push.client"]
events = sys.modules["conduit_push.events"]
protocol = sys.modules["conduit_push.guest_protocol"]
records_module = sys.modules["conduit_push.guest_records"]
turns = sys.modules["conduit_push.guest_turns"]

RELAY = "https://push.milim.dev"


def _e2e():
    return {"kid": secrets.token_hex(16), "secret": base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()}


class FakeRelay:
    """client._request and client.request_json, captured: claims answer a pairing, events and deletes ``status``."""

    def __init__(self):
        self.calls = []
        self.status = None
        self.lock = threading.Lock()

    def request(self, url, *, method, payload=None, credential="", timeout=15.0, **_):
        with self.lock:
            self.calls.append({"url": url, "method": method, "payload": payload, "credential": credential})
        if url.endswith("/v1/pairings/claim"):
            return {"credential": "cred-" + payload["pairing_code"], "installation_id": "inst-1",
                    "gateway_id": "gw-1"}
        if self.status is not None:
            raise client.RelayRejected(self.status, "nope")
        return {"ok": True}

    def posts(self):
        with self.lock:
            return [c for c in self.calls if c["url"].endswith("/v1/events")]


@pytest.fixture
def relay(monkeypatch, tmp_path):
    fake = FakeRelay()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(client, "_request", fake.request)
    monkeypatch.setattr(client, "request_json", fake.request)
    monkeypatch.setattr(client, "load_state", lambda: None)
    return fake


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: (fake.url, KEY))
    yield fake
    fake.close()


@pytest.fixture
def root(tmp_path):
    return tmp_path / "hermes"


@pytest.fixture
def records(root):
    return records_module.GuestRecords(root, profile_names=lambda: {"laifu", "kumo"})


@pytest.fixture
def lane(monkeypatch):
    made = FakeLane()
    made.identity = lambda: type("Identity", (), {"inbox": "owner-guest-inbox"})()
    made.forget = lambda device_id: None
    made.peer = lambda device_id: None
    return made


@pytest.fixture
def loop(root, lane):
    made = make_loop(root, lane)
    yield made
    made.stop()


def _push_request(code="ABC123", relay_url=RELAY, e2e=None):
    return {"req": "push-0001", "relay_url": relay_url, "code": code, "installation_id": "inst-1",
            "e2e": e2e or _e2e()}


def _paired(records, guest, device_id, e2e=True, credential=None):
    push = {"installation_id": f"inst-{device_id}", "gateway_id": "gw", "credential": credential or f"cred-{device_id}",
            "relay_url": RELAY, **({"e2e": _e2e()} if e2e else {})}
    records.set_push(guest.id, device_id, push)
    return push


def _until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def test_a_push_request_claims_and_keeps_the_pairing_on_the_device(loop, lane, records, relay, root):
    guest = add_guest(records, "dev-a")
    lane.deliver(peer("dev-a"), protocol.PUSH, _push_request())
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert replies(lane, "dev-a")[-1] == protocol.reply_body("push-0001", {"push": True, "gateway_id": "gw-1"})
    device, = records.get(guest.id).devices
    assert device.push["credential"] == "cred-ABC123" and device.push["e2e"]["kid"]
    claim, = relay.calls
    assert claim["payload"]["gateway_name"].endswith("uest access")
    assert not [p for p in root.rglob("*") if "conduit-push" in p.name]  # no profile pairing file


def test_a_watch_gets_no_pairing_of_its_own(loop, lane, records, relay):
    guest = add_guest(records, "dev-a")
    invite, secret = records.invite("Ann", "shared", ("laifu",), guest_id=guest.id, parent="dev-a")
    records.join(invite.id, secret, records_module.Device("dev-w", "Apple Watch", 0, 0))
    lane.deliver(peer("dev-w"), protocol.PUSH, _push_request())
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert replies(lane, "dev-w")[-1] == protocol.reply_body("push-0001", code="not_yours")
    assert relay.calls == [] and not any(device.push for device in records.get(guest.id).devices)
    _paired(records, guest, "dev-w")  # one kept before a Watch was refused
    assert not any(device.push for device in records.get(guest.id).devices)


def test_a_guest_turns_close_pushes_only_that_guests_devices(loop, lane, api, records, relay):
    guest = add_guest(records, "dev-a")
    other = add_guest(records, "dev-b", name="Kai")
    _paired(records, guest, "dev-a")
    _paired(records, other, "dev-b")
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0001", "Hi"))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert _until(lambda: len(relay.posts()) == 1)
    time.sleep(0.1)
    post, = relay.posts()
    assert post["credential"] == "cred-dev-a"
    assert post["payload"]["type"] == "response.ready" and "e2e" in post["payload"]
    assert "body" not in post["payload"] and "guest" not in post["payload"]
    assert lane.to("dev-a", protocol.DONE)  # the close went over the lane


def test_an_owner_reply_never_reaches_a_guest_pairing(loop, records, relay):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    with pytest.raises(RuntimeError):
        client.send_now(events.push_event("response.ready", identifier="owner-1", body="Owner's reply"))
    assert relay.posts() == []


def test_a_device_without_an_e2e_key_gets_no_push(loop, lane, api, records, relay):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a", e2e=False)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0001", "Hi"))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    time.sleep(0.2)
    assert relay.posts() == []


def test_a_refused_guest_push_forgets_the_pairing(loop, lane, api, records, relay):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    relay.status = 401
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0001", "Hi"))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert _until(lambda: records.get(guest.id).devices[0].push is None)
    assert lane.to("dev-a", protocol.DONE)


def test_revoke_drops_every_device_pairing_on_the_relay(loop, records, relay, root):
    guest = add_guest(records, "dev-a")
    invite, secret = records.invite("Ayaka", "shared", ("laifu",), guest_id=guest.id)
    taken = records.take_invite(invite.id, secret)
    records.add_device(taken, records_module.Device(id="dev-c", name="ipad", joined_at=0, last_seen=0))
    _paired(records, guest, "dev-a")
    _paired(records, guest, "dev-c")
    relay.status = 500  # the relay fails every delete
    handlers.revoke(root, guest.id, loop=loop)
    deletes = [c for c in relay.calls if c["method"] == "DELETE"]
    assert sorted(c["credential"] for c in deletes) == ["cred-dev-a", "cred-dev-c"]
    assert all(c["url"].endswith("/v1/gateways/current") for c in deletes)
    assert records.get(guest.id) is None  # and the pairings with the record


def test_remove_device_drops_that_devices_pairing(loop, records, relay, root):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    handlers.remove_device(root, guest.id, "dev-a", loop=loop)
    assert [c["credential"] for c in relay.calls if c["method"] == "DELETE"] == ["cred-dev-a"]


def test_a_push_relay_url_off_the_allowlist_is_refused(loop, lane, records, relay):
    add_guest(records, "dev-a")
    lane.deliver(peer("dev-a"), protocol.PUSH, _push_request(relay_url="https://relay.example.com"))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert replies(lane, "dev-a")[-1]["code"] == "relay_refused" and relay.calls == []


def test_a_new_pairing_deletes_the_one_it_replaced(loop, lane, records, relay):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a", credential="cred-old")
    lane.deliver(peer("dev-a"), protocol.PUSH, _push_request(code="NEW999"))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert [c["credential"] for c in relay.calls if c["method"] == "DELETE"] == ["cred-old"]
    assert records.get(guest.id).devices[0].push["credential"] == "cred-NEW999"


def test_a_late_push_refusal_does_not_clear_a_newer_pairing(loop, records, relay):
    guest = add_guest(records, "dev-a")
    old = _paired(records, guest, "dev-a", credential="cred-old")
    newer = {**old, "credential": "cred-new"}
    records.set_push(guest.id, "dev-a", newer)
    relay.status = 401
    device = records_module.Device(id="dev-a", name="phone", joined_at=0, last_seen=0, push=old)
    event = guest_push.event_for("response.ready", turn_id="turn-old", chat_id="chat", bot="laifu",
                                 bot_name="Furina", title="Furina", body="Hi", inbox="owner-guest-inbox")
    guest_push.send_one(loop, guest.id, device, event)
    assert records.get(guest.id).devices[0].push["credential"] == "cred-new"


def test_a_push_request_claims_off_the_reading_thread(loop, lane, records, relay, monkeypatch):
    import threading
    add_guest(records, "dev-a")
    seen = []
    real = guest_push.claim

    def recording(request, *, owner):
        seen.append(threading.current_thread())
        return real(request, owner=owner)

    monkeypatch.setattr(guest_push, "claim", recording)
    lane.deliver(peer("dev-a"), protocol.PUSH, _push_request())
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert seen and seen[0] is not threading.current_thread()
    assert replies(lane, "dev-a")[-1]["ok"] is True


def test_a_push_whose_device_went_before_it_was_kept_drops_the_new_pairing(loop, lane, records, relay, monkeypatch):
    guest = add_guest(records, "dev-a")
    entered, release = threading.Event(), threading.Event()
    real = guest_push.claim

    def slow(request, *, owner):
        entered.set()
        assert release.wait(5)
        return real(request, owner=owner)

    monkeypatch.setattr(guest_push, "claim", slow)
    lane.deliver(peer("dev-a"), protocol.PUSH, _push_request())
    assert loop.poll_once(wait=0) == 1
    assert entered.wait(5)
    records.remove_device(guest.id, "dev-a")
    release.set()
    settle(loop)
    assert replies(lane, "dev-a")[-1]["code"] == "revoked"
    assert [c["credential"] for c in relay.calls if c["method"] == "DELETE"] == ["cred-ABC123"]


def test_a_redelivered_push_request_claims_only_once(loop, lane, records, relay, monkeypatch):
    guest = add_guest(records, "dev-a")
    entered, release = threading.Event(), threading.Event()
    claims = []
    real = guest_push.claim

    def slow(request, *, owner):
        claims.append(request["req"])
        entered.set()
        assert release.wait(5)
        return real(request, owner=owner)

    monkeypatch.setattr(guest_push, "claim", slow)
    body = _push_request()
    lane.deliver(peer("dev-a"), protocol.PUSH, body)
    lane.deliver(peer("dev-a"), protocol.PUSH, dict(body))  # same req, before the first reply is cached
    assert loop.poll_once(wait=0) == 2
    assert entered.wait(5)
    release.set()
    settle(loop)
    assert claims == ["push-0001"]
    assert [r["ok"] for r in replies(lane, "dev-a")] == [True]
    assert records.get(guest.id).devices[0].push["credential"] == "cred-ABC123"


def test_a_push_whose_pairing_cannot_be_saved_forgets_it_and_answers_unavailable(loop, lane, records, relay,
                                                                                monkeypatch):
    guest = add_guest(records, "dev-a")

    def broken_set_push(*args, **kwargs):
        raise records_module.GuestRecordError("unreadable", "can't write")

    monkeypatch.setattr(loop.records, "set_push", broken_set_push)
    lane.deliver(peer("dev-a"), protocol.PUSH, _push_request())
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert replies(lane, "dev-a")[-1]["code"] == "unavailable"
    assert [c["credential"] for c in relay.calls if c["method"] == "DELETE"] == ["cred-ABC123"]
