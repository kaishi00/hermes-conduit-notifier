"""A reminder that calls, over the relay as it really is: an event it took goes once, a copy is told so, a failed one
frees its id, and one whose sender gave up can still arrive. The last push in a reminder's place is what a phone shows.

``Relay`` follows those rules in memory; the tests at the end hold it to the real one (``relay/src/server.mjs``)."""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error

import pytest

from test_clarify_relay_e2e import RELAY_DIR, _ephemeral_key_pem, _free_port, _request, _wait_healthy
from test_guest_loop import add_guest, peer, settle
from test_guest_push import FakeRelay, _e2e, _paired, client
from test_guest_reminder_calls import FIVE, calls, e2e, overs, ring, rings, tick
from test_guest_reminders import NY, ask, at, clock, fire, keep, lane, loop, notes, records, root, store, told  # noqa: F401

guest_push = sys.modules["conduit_push.guest_push"]


class Relay(FakeRelay):
    """``shown``: what reached each phone, in order. ``next`` holds what happens to a phone's next pushes: ``refused``,
    ``unheard`` (it went, and the answer was lost), ``held`` (no answer; it goes at ``arrive``) or ``lost``."""

    def __init__(self):
        super().__init__()
        self.taken, self.shown, self.held, self.next = set(), [], [], {}
        self.before = lambda _credential, _payload: None

    def request(self, url, *, method, payload=None, credential="", **more):
        if not url.endswith("/v1/events"):
            return super().request(url, method=method, payload=payload, credential=credential, **more)
        self.before(credential, payload)
        with self.lock:
            fate = (self.next.get(credential) or [None]).pop(0)
            if self.status is not None or fate == "refused":
                raise client.RelayRejected(self.status or 503, "delivery_failed")
            if fate in ("held", "lost"):
                self.held += [(credential, payload)] if fate == "held" else []
                raise TimeoutError
            taken = self._take(credential, payload)
        if fate == "unheard":
            raise TimeoutError
        return {"accepted": True, **({} if taken else {"duplicate": True})}

    def _take(self, credential, payload):
        if (credential, payload["event_id"]) in self.taken:
            return False
        self.taken.add((credential, payload["event_id"]))
        self.shown.append((credential, payload))
        return True

    def arrive(self):
        with self.lock:
            for credential, payload in self.held:
                self._take(credential, payload)
            self.held = []


@pytest.fixture
def relay(monkeypatch, tmp_path):
    fake = Relay()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(client, "_request", fake.request)
    monkeypatch.setattr(client, "request_json", fake.request)
    monkeypatch.setattr(client, "load_state", lambda: None)
    return fake


@pytest.fixture
def two(records, store):
    guest = add_guest(records, "dev-a")
    return rings(records, store, guest, "dev-a", "dev-b")


def shows(records, relay, device):
    """Each push the phone got: ``rings``, how it ended, or ``reminder`` for one that doesn't ring. The last one shows."""
    push = next(d.push for g in records.all() for d in g.devices if d.id == device)
    keys = e2e.keys_from_state(push)
    out = []
    for credential, payload in relay.shown:
        if credential == push["credential"]:
            says = e2e.open_event(payload, keys, installation_id=push["installation_id"], gateway_id=push["gateway_id"])
            out.append(says["ring"].get("over", f"rings {says['ring']['id'].split('.')[1]}") if "ring" in says else "reminder")
    return out


def later(loop, clock, seconds):
    clock.now += seconds
    loop.reminders._told_at.clear()
    tick(loop)


DUE = at(FIVE, NY)
RINGS = f"rings {DUE}"


# --- No answer from the relay --------------------------------------------------------------------------------------


@pytest.mark.parametrize("fate", ["unheard", "held"])
def test_a_ring_that_arrived_without_an_answer_can_be_answered(loop, lane, records, relay, store, clock, notes, monkeypatch, fate):
    guest = rings(records, store, add_guest(records, "dev-a"), "dev-a")
    kept = keep(store, guest, how="call")
    monkeypatch.setattr(lane, "peer", lambda _device: None)  # only its push can reach it
    relay.next["cred-dev-a"] = [fate]
    fire(loop, clock, FIVE)
    relay.arrive()
    assert shows(records, relay, "dev-a") == [RINGS]
    monkeypatch.setattr(lane, "peer", lambda device: peer(device))
    said = ring(loop, lane, "dev-a", f"{kept.id}.{DUE}")
    assert said["ok"] and said["data"]["text"] == "Pick up the kids"
    later(loop, clock, 20)
    assert shows(records, relay, "dev-a") == [RINGS], "the same push again, and it doesn't ring twice"


def test_one_that_may_be_ringing_keeps_its_words(loop, lane, records, relay, store, clock, notes, monkeypatch):
    """The phone shows them already: an edit would be lost, so it's refused, as for any that went."""
    guest = rings(records, store, add_guest(records, "dev-a"), "dev-a")
    kept = keep(store, guest, how="call")
    monkeypatch.setattr(lane, "peer", lambda _device: None)
    relay.next["cred-dev-a"] = ["unheard"]
    fire(loop, clock, FIVE)
    with pytest.raises(Exception, match="going"):
        store.update(guest, kept.id, text="Pick up the cake")


def test_one_refused_before_anyone_was_told_can_still_change(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = rings(records, store, add_guest(records, "dev-a"), "dev-a")
    kept = keep(store, guest, how="call")
    monkeypatch.setattr(lane, "peer", lambda _device: None)
    relay.next["cred-dev-a"] = ["refused"]
    fire(loop, clock, FIVE)
    store.update(guest, kept.id, text="Pick up the cake")
    later(loop, clock, 20)
    assert shows(records, relay, "dev-a") == [RINGS]
    assert ring(loop, lane, "dev-a", f"{kept.id}.{DUE}")["data"]["text"] == "Pick up the cake"


def test_a_ring_that_arrives_after_its_end_is_ended_again(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    relay.next["cred-dev-b"] = ["held"]
    fire(loop, clock, FIVE)
    assert ring(loop, lane, "dev-a", told(lane, "dev-a")[0]["id"])["ok"]
    assert shows(records, relay, "dev-b") == ["answered"]
    relay.arrive()
    assert shows(records, relay, "dev-b") == ["answered", RINGS], "late, over the end"
    later(loop, clock, calls.LATE_S + 1)
    later(loop, clock, 20)
    assert shows(records, relay, "dev-b") == ["answered", RINGS, "answered"]
    assert overs(lane, "dev-b") == [{"id": told(lane, "dev-a")[0]["id"], "outcome": "answered"}]
    assert loop.reminders.calls.to_tell() == []


def test_an_end_without_an_answer_goes_once(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    fire(loop, clock, FIVE)
    relay.next["cred-dev-b"] = ["unheard"]
    assert ring(loop, lane, "dev-a", told(lane, "dev-a")[0]["id"], "decline")["ok"]
    later(loop, clock, 20)
    assert shows(records, relay, "dev-b") == [RINGS, "declined"] and loop.reminders.calls.to_tell() == []


# --- One settled while its pushes go -------------------------------------------------------------------------------


@pytest.mark.parametrize("did, outcome", [("answer", "answered"), ("decline", "declined")])
def test_the_end_never_goes_before_a_ring_on_its_way(loop, lane, records, relay, store, clock, notes, two, did, outcome):
    """Another phone settles it and everyone is told, all while this one's ring is still being sent."""
    kept = keep(store, two, how="call")
    done = []

    def settled_meanwhile(credential, _payload):
        if credential == "cred-dev-b" and not done:
            done.append(1)
            rung = loop.reminders.calls
            assert rung.settle(records.get(two.id), "dev-a", f"{kept.id}.{DUE}", did)[0] == "ok"
            assert rung.settle(records.get(two.id), "dev-b", f"{kept.id}.{DUE}", "answer")[0] == "taken"
            calls.tell(loop, rung, rung.get(f"{kept.id}.{DUE}"), "Laifu")

    relay.before = settled_meanwhile
    fire(loop, clock, FIVE)
    assert done and shows(records, relay, "dev-b") == [RINGS, outcome]
    later(loop, clock, 20)
    assert shows(records, relay, "dev-b") == [RINGS, outcome] and overs(lane, "dev-b")[0]["outcome"] == outcome


def test_a_ring_waits_its_turn_and_never_follows_its_end(loop, records, relay, store, clock, two):
    """From two threads: while one push is going to a phone's place, the next waits; another phone's doesn't."""
    rung, order, inside, go = loop.reminders.calls, [], threading.Event(), threading.Event()

    def first():
        with rung.slot("r1", "dev-a") as mine:
            inside.set()
            go.wait(5)
            order.append(("first", mine))

    def second():
        with rung.slot("r1", "dev-a") as mine:
            order.append(("second", mine))

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    threads[0].start()
    assert inside.wait(5)
    threads[1].start()
    with rung.slot("r1", "dev-a", wait=False) as mine:
        assert mine is False
    with rung.slot("r1", "dev-b", wait=False) as mine, rung.slot("r2", "dev-a", wait=False) as other:
        assert mine and other
    go.set()
    for thread in threads:
        thread.join(5)
    assert order == [("first", True), ("second", True)] and not rung._busy


def test_taken_back_while_its_pushes_go_leaves_no_words(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    guest = rings(records, store, guest, "dev-a", "dev-b")
    kept = keep(store, guest, how="call")

    def taken_back(credential, _payload):
        if credential == "cred-dev-a" and "laifu" in records.get(guest.id).bots:
            records.update(guest.id, bots=("kumo",))
            loop.reminders.calls.end_due(records.get)

    relay.before = taken_back
    fire(loop, clock, FIVE)
    later(loop, clock, 1)
    assert RINGS not in shows(records, relay, "dev-b")
    assert shows(records, relay, "dev-a") == [RINGS, "withdrawn"]
    assert ring(loop, lane, "dev-a", f"{kept.id}.{DUE}")["code"] == "gone"


# --- The last seconds ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("after, ok", [(calls.RING_S - 1, True), (calls.RING_S, True), (calls.RING_S + calls.GRACE_S, True),
                                       (calls.RING_S + calls.GRACE_S + 1, False)])
def test_nobody_is_told_it_was_missed_while_an_answer_counts(loop, lane, records, relay, store, clock, notes, two, monkeypatch, after, ok):
    kept = keep(store, two, how="call")
    monkeypatch.setattr(lane, "peer", lambda device: None if device == "dev-b" else peer(device))
    relay.status = 503
    fire(loop, clock, FIVE)
    relay.status = None
    monkeypatch.setattr(lane, "peer", lambda device: peer(device))
    later(loop, clock, after)
    late, = told(lane, "dev-b")
    assert late["ring"].get("over") == (None if ok else "missed")
    seen = shows(records, relay, "dev-b")
    if after < calls.RING_S:
        assert seen == [RINGS]
    else:  # beside it, the silent end of one that's missed can go first
        assert "reminder" in seen and RINGS not in seen, "it alerts them, and never rings once its minute is over"
    said = ring(loop, lane, "dev-a", f"{kept.id}.{DUE}")
    assert said["ok"] is ok and (ok or said["code"] == "over")
    later(loop, clock, 20)
    assert overs(lane, "dev-b") == [{"id": f"{kept.id}.{DUE}", "outcome": "answered" if ok else "missed"}]
    assert ("answered" if ok else "missed") in shows(records, relay, "dev-b")


# --- The same reminder again ---------------------------------------------------------------------------------------


def moved(store, guest, kept, minutes, **more):
    """Its guest moved it while it rang: it comes again soon, in the same place on their phones."""
    return store.update(guest, kept.id, start=f"2026-12-26T17:{minutes:02d}", zone=NY, **more)


@pytest.mark.parametrize("how, next_one", [("call", f"rings {DUE + 120}"), ("notification", "reminder")])
def test_an_old_end_never_takes_the_place_of_the_next(loop, lane, records, relay, store, clock, notes, two, how, next_one):
    kept = keep(store, two, how="call", repeat={"unit": "day", "interval": 1})
    fire(loop, clock, FIVE)
    relay.status = 503
    moved(store, two, kept, 2, how=how)
    tick(loop)  # the first one's end doesn't get through
    relay.status = None
    fire(loop, clock, "2026-12-26T17:02")
    later(loop, clock, 20)
    assert shows(records, relay, "dev-b") == [RINGS, next_one], "and the old end stays away"


def test_an_old_ring_ends_where_the_next_didnt_arrive(loop, lane, records, relay, store, clock, notes, two):
    kept = keep(store, two, how="call", repeat={"unit": "day", "interval": 1})
    fire(loop, clock, FIVE)
    relay.status = 503
    moved(store, two, kept, 2)
    tick(loop)
    relay.status = None

    def refuse(credential, _payload):
        if credential == "cred-dev-b":
            raise client.RelayRejected(503, "delivery_failed")

    relay.before = refuse
    loop.reminders._told_at.clear()
    fire(loop, clock, "2026-12-26T17:02")
    relay.before = lambda *_a: None
    loop.reminders._told_at.clear()
    tick(loop)
    assert shows(records, relay, "dev-b")[:2] == [RINGS, "withdrawn"], "the old one doesn't stay up"
    assert shows(records, relay, "dev-a")[-1] == f"rings {DUE + 120}"
    later(loop, clock, 20)
    assert shows(records, relay, "dev-b")[-1] == f"rings {DUE + 120}", "and the next still comes"


def test_an_end_right_after_its_own_ring_spares_a_newer_one(loop, records, relay, store, clock, two):
    """What ``deliver`` does once a slow ring is out: by then the same reminder may ring anew."""
    with store._write() as connection:
        for due, outcome, device in ((100, "answered", "dev-a"), (200, None, None)):
            connection.execute("INSERT INTO calls (id, reminder, guest, profile, text, due, until, outcome, device, over_at) "
                               "VALUES (?,?,?,?,?,?,?,?,?,?)", (f"{'a' * 16}.{due}", "a" * 16, two.id, "laifu", "x", due,
                                                                 due + 60, outcome, device, int(clock.now)))
    rung = loop.reminders.calls
    phone = next(d for d in two.devices if d.id == "dev-b")
    replaced = rung.replace("a" * 16, 200, "dev-b")
    calls.push_end(loop, rung, rung.get(f"{'a' * 16}.100"), phone, "Laifu")
    assert replaced == [f"{'a' * 16}.100"] and relay.shown == []
    rung.put_back(replaced, "dev-b")
    calls.push_end(loop, rung, rung.get(f"{'a' * 16}.100"), phone, "Laifu")
    assert len(relay.shown) == 1


# --- What a failed push means --------------------------------------------------------------------------------------


@pytest.mark.parametrize("error, went", [
    (TimeoutError(), None), (ConnectionResetError(), None), (urllib.error.URLError(TimeoutError()), None),
    (urllib.error.URLError(ConnectionRefusedError()), False),
    (urllib.error.URLError(socket.gaierror()), False),
    (lambda: client.RelayRejected(503, "delivery_failed"), False), (lambda: client.RelayRejected(502, "apns_rejected"), False),
    (lambda: client.RelayRejected(502, "apns_unreachable"), None), (lambda: client.RelayRejected(504, "x", from_relay=False), None),
    (lambda: client.RelayRejected(429, "rate_limited"), False), (lambda: client.RelayRejected(400, "bad"), False)])
def test_only_a_push_that_may_have_gone_counts_as_unknown(loop, records, relay, two, monkeypatch, error, went):
    def fail(*_a, **_k):
        raise error() if callable(error) else error  # made here: another test may have loaded the client anew

    monkeypatch.setattr(client, "request_json", fail)
    event = calls.push_event(delivery_id=f"{'a' * 16}.5", reminder="a" * 16, profile="laifu", bot_name="Laifu", body="x",
                             inbox="inbox", until=65)
    assert guest_push.send_one(loop, two.id, two.devices[0], event) is went


# --- The real relay ------------------------------------------------------------------------------------------------


def start_relay(folder, **env):
    node, port = shutil.which("node"), _free_port()
    folder.mkdir()
    (folder / "key.pem").write_text(_ephemeral_key_pem(node), encoding="utf-8")
    process = subprocess.Popen([node, "src/server.mjs"], cwd=str(RELAY_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={
        **os.environ, "HOST": "127.0.0.1", "PORT": str(port), "PUBLIC_URL": f"https://relay-{port}.example",
        "DATA_PATH": str(folder / "data.json"), "APNS_KEY_PATH": str(folder / "key.pem"), "APNS_KEY_ID": "A" * 10,
        "APNS_TEAM_ID": "B" * 10, "APNS_TOPIC": "com.milim.relay", "RELAY_TOKEN_PROOF": "optional", "APNS_MODE": "accept",
        "RELAY_TEST_SEAMS": "1", "APNS_CAPTURE_PATH": str(folder / "capture.jsonl"), **env})
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_healthy(base, process)
    except BaseException:
        process.kill()
        raise
    return base, process, folder / "capture.jsonl"


@pytest.fixture
def real(tmp_path, monkeypatch):
    if shutil.which("node") is None:
        pytest.skip("node is required to run the real relay")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(client, "load_state", lambda: None)
    started = []

    def start(**env):
        base, process, capture = start_relay(tmp_path / f"relay-{len(started)}", **env)
        started.append(process)
        return base, capture

    yield start
    for process in started:
        process.terminate()
        try:
            process.wait(15)
        except subprocess.TimeoutExpired:
            process.kill()


def pair(records, guest, device, base, token):
    """The device's own pairing at the real relay, kept as ``guest.push`` keeps it."""
    _, made = _request(base, "/v1/installations", method="POST",
                       body={"bundle_id": "com.milim.relay", "device_token": token * 64, "environment": "production"})
    where = made["installation"]["id"]
    _, pairing = _request(base, f"/v1/installations/{where}/pairings", method="POST", credential=made["credential"])
    _, claimed = _request(base, "/v1/pairings/claim", method="POST",
                          body={"pairing_code": pairing["pairing_code"], "gateway_name": "Guest access"})
    records.set_push(guest.id, device, {"installation_id": where, "gateway_id": claimed["gateway_id"],
                                        "credential": claimed["credential"], "relay_url": base, "e2e": _e2e()})


def captured(capture, token):
    lines = capture.read_text(encoding="utf-8").splitlines() if capture.exists() else []
    return [entry["notification"] for entry in map(json.loads, lines) if entry["deviceToken"] == token * 64]


def reached(records, device, capture, token):
    """As ``shows``, from what the real relay handed to Apple, and the places (collapse ids) it named."""
    push = next(d.push for g in records.all() for d in g.devices if d.id == device)
    out, places = [], set()
    for notification in captured(capture, token):
        says = e2e.open_event({"type": "response.ready", "e2e": notification["payload"]["conduit_e2e"]}, e2e.keys_from_state(push),
                              installation_id=push["installation_id"], gateway_id=push["gateway_id"])
        out.append(says["ring"].get("over", f"rings {says['ring']['id'].split('.')[1]}") if "ring" in says else "reminder")
        places.add(notification["collapseId"])
    return out, places


def test_the_double_does_what_the_real_relay_does(loop, records, store, real, monkeypatch, tmp_path):
    guest = rings(records, store, add_guest(records, "dev-a"), "dev-a", push=False)

    def event(due, over=None, again=False):
        return calls.push_event(delivery_id=f"{'a' * 16}.{due}", reminder="a" * 16, profile="laifu", bot_name="Laifu", body="x",
                                inbox="inbox", until=due + 60, over=over, again=again)

    script = [event(5), event(5), event(5), event(5), event(5, "answered"), event(5, "answered"), event(5, "answered", True), event(65)]

    def run():
        device = records.get(guest.id).devices[0]
        return [guest_push.send_one(loop, guest.id, device, one) for one in script]

    base, capture = real(APNS_FAIL_FIRST="2")  # a dropped connection to Apple, then a refusal
    pair(records, guest, "dev-a", base, "a")
    answers, (got, places) = run(), reached(records, "dev-a", capture, "a")
    assert answers == [None, False, True, True, True, True, True, True]
    assert got == ["rings 5", "answered", "answered", "rings 65"], "each id once, and the second end by its own"
    assert len(places) == 1, "each takes the place of the one before"

    double, failures = Relay(), [client.RelayRejected(502, "apns_unreachable"), client.RelayRejected(502, "apns_rejected")]

    def failing(url, **more):
        if failures:
            raise failures.pop(0)
        return double.request(url, **more)

    monkeypatch.setattr(client, "request_json", failing)
    _paired(records, guest, "dev-a")
    assert run() == answers and shows(records, double, "dev-a") == got


def test_on_the_real_relay_a_ring_given_up_on_arrives_and_is_answered_and_ended(loop, lane, records, store, clock, notes, real, monkeypatch):
    """The relay takes longer than the plugin waits: both phones ring though neither send had an answer."""
    base, capture = real(APNS_SEND_DELAY_MS="1200")
    guest = rings(records, store, add_guest(records, "dev-a"), "dev-a", "dev-b", push=False)
    pair(records, guest, "dev-a", base, "a")
    pair(records, guest, "dev-b", base, "b")
    kept = keep(store, records.get(guest.id), how="call")
    monkeypatch.setattr(lane, "peer", lambda _device: None)
    monkeypatch.setattr(guest_push, "TIMEOUT_S", 0.4)
    fire(loop, clock, FIVE)
    assert reached(records, "dev-a", capture, "a")[0] == [], "not there yet when the plugin gave up"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (captured(capture, "a") and captured(capture, "b")):
        time.sleep(0.05)
    assert reached(records, "dev-a", capture, "a")[0] == [RINGS] == reached(records, "dev-b", capture, "b")[0]
    monkeypatch.setattr(lane, "peer", lambda device: peer(device))
    monkeypatch.setattr(guest_push, "TIMEOUT_S", 15.0)
    assert ring(loop, lane, "dev-a", f"{kept.id}.{DUE}")["ok"]
    assert ring(loop, lane, "dev-b", f"{kept.id}.{DUE}")["code"] == "taken"
    later(loop, clock, calls.LATE_S + 1)
    settle(loop)
    later(loop, clock, 20)
    got, places = reached(records, "dev-b", capture, "b")
    assert got[0] == RINGS and set(got[1:]) == {"answered"} and len(places) == 1
    assert reached(records, "dev-a", capture, "a")[0] == [RINGS], "the retry was a copy: it rang once"
    assert ask(loop, lane, "dev-a", zone=NY)["ok"] and loop.reminders.calls.to_tell() == []
