"""A reminder that calls, over the relay as it really is: an event it took goes once, a copy is told so, a failed one
frees its id, and one whose sender gave up can still arrive. The last push in a reminder's place is what a phone shows.

``Relay`` follows those rules in memory; the tests at the end hold it to the real one (``relay/src/server.mjs``)."""
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error

import pytest

from test_clarify_relay_e2e import RELAY_DIR, _ephemeral_key_pem, _free_port, _request, _wait_healthy
from test_guest_loop import add_guest, make_loop, peer, settle
from test_guest_push import FakeRelay, _e2e, _paired, client
from test_guest_reminder_calls import FIVE, calls, e2e, overs, ring, rings, tick
from test_guest_reminders import NY, ask, at, clock, fire, keep, lane, loop, notes, records, root, store, told  # noqa: F401

guest_push = sys.modules["conduit_push.guest_push"]
reminders = sys.modules["conduit_push.guest_reminders"]
handlers = sys.modules["conduit_push.guest_handlers"]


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


# --- Between the look and the send ---------------------------------------------------------------------------------
#
# ``at``: ``before`` it's decided what goes to dev-b, once that's ``noted``, or as its push is ``going``. Until it goes
# nothing is shown; after that, the end that takes its place is all that can be done.


def when(loop, relay, moment, do):
    """Runs ``do`` once at that moment of dev-b's push."""
    rung, done = loop.reminders.calls, []
    start = rung.start_push

    def once():
        if not done:
            done.append(1)
            do()

    def start_push(delivery, device, *more, **named):
        if device == "dev-b" and moment == "before":
            once()
        started = start(delivery, device, *more, **named)
        if device == "dev-b" and moment == "noted":
            once()
        return started

    rung.start_push = start_push
    if moment == "going":
        relay.before = lambda credential, _payload: once() if credential == "cred-dev-b" else None
    return done


KINDS = {"rings": 0, "in the last seconds": 62, "missed": 75, "notification": 0}


def due_soon(loop, records, relay, store, clock, kind, lost=False):
    """Two phones with a reminder whose next look sends dev-b that kind of push. ``lost``: a ring went before it, unheard."""
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    guest = rings(records, store, guest, "dev-a", "dev-b")
    kept = keep(store, guest, how="notification" if kind == "notification" else "call")
    if KINDS[kind]:
        if lost:
            relay.next = {"cred-dev-a": ["refused"], "cred-dev-b": ["lost"]}
        else:
            relay.status = 503
        fire(loop, clock, FIVE)
        relay.status = None
        retry_at(store, DUE + KINDS[kind])
    clock.now = DUE + KINDS[kind]
    return guest, kept, RINGS if kind == "rings" else "reminder"


def go_on_once(loop):
    loop.reminders._told_at.clear()
    tick(loop)


def go_on(loop, clock):
    go_on_once(loop)
    for _ in range(3):
        later(loop, clock, 16)


@pytest.mark.parametrize("end", ["sent", "refused", "unheard"])
@pytest.mark.parametrize("moment", ["before", "noted", "going"])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("how", ["taken back", "revoked", "deleted"])
def test_access_that_ends_as_a_push_goes(loop, lane, records, relay, store, clock, notes, root, how, kind, moment, end):
    guest, kept, says = due_soon(loop, records, relay, store, clock, kind)

    def ends():
        if how == "taken back":
            records.update(guest.id, bots=("kumo",))
        elif how == "revoked":
            handlers.revoke(root, guest.id, loop=loop)
        else:
            store.delete(records.get(guest.id), kept.id)
        relay.next["cred-dev-b"] = [None] * (moment == "going") + ([] if end == "sent" else [end])

    push = next(d.push for d in guest.devices if d.id == "dev-b")
    done = when(loop, relay, moment, ends)
    go_on(loop, clock)
    assert done
    keys = e2e.keys_from_state(push)
    seen = [e2e.open_event(payload, keys, installation_id=push["installation_id"], gateway_id=push["gateway_id"])
            for credential, payload in relay.shown if credential == push["credential"]]
    if moment != "going":
        assert seen == [], "its words never leave"
        return
    assert seen[0]["body"] == "Pick up the kids"
    # Already handed over. Its end takes its place where one can still go: not once the phone's pairing went with
    # the guest, nor for a reminder that never could ring, or one missed that they delete after: those stay as any
    # that arrived.
    if how == "deleted" and kind == "missed":
        # Whether its end went before the deletion took it is a matter of which came first.
        assert len(seen) == 1 or [one["ring"]["over"] for one in seen[1:]] == ["withdrawn"]
    elif how == "revoked" or kind == "notification":
        assert len(seen) == 1
    else:
        assert [one["ring"]["over"] for one in seen[1:]] == ["withdrawn"] and "kids" not in seen[-1]["body"]
        assert loop.reminders.calls.to_tell() == []
    if how == "taken back" and kind != "notification":
        assert ring(loop, lane, "dev-b", f"{kept.id}.{DUE}")["code"] == "gone"


@pytest.mark.parametrize("end", ["sent", "refused", "unheard"])
@pytest.mark.parametrize("moment", ["before", "noted", "going"])
@pytest.mark.parametrize("kind", ["rings", "in the last seconds"])
@pytest.mark.parametrize("did, outcome", [("answer", "answered"), ("decline", "declined")])
def test_another_phone_settles_it_as_a_push_goes(loop, lane, records, relay, store, clock, notes, did, outcome, kind, moment, end):
    guest, kept, says = due_soon(loop, records, relay, store, clock, kind)
    call_id = f"{kept.id}.{DUE}"

    def settled():
        assert loop.reminders.calls.settle(records.get(guest.id), "dev-a", call_id, did)[0] == "ok"
        relay.next["cred-dev-b"] = [None] * (moment != "before") + ([] if end == "sent" else [end])

    assert when(loop, relay, moment, settled) == []
    go_on(loop, clock)
    assert shows(records, relay, "dev-b") == ([] if moment == "before" else [says, outcome])
    assert ring(loop, lane, "dev-b", call_id)["code"] == "taken" and loop.reminders.calls.to_tell() == []
    assert overs(lane, "dev-b") == [{"id": call_id, "outcome": outcome}]


@pytest.mark.parametrize("kind", ["rings", "in the last seconds"])
@pytest.mark.parametrize("finish", ["before", "after"])
def test_told_from_an_older_look_never_closes_a_phone_noted_since(loop, lane, records, relay, store, clock, notes, kind, finish):
    """Everyone was told, by a look from before this phone's push was noted, and its own end is refused first."""
    guest, kept, says = due_soon(loop, records, relay, store, clock, kind)
    rung, held = loop.reminders.calls, []
    call_id, finishes = f"{kept.id}.{DUE}", rung.finish

    def told_everyone():
        assert rung.settle(records.get(guest.id), "dev-a", call_id, "answer")[0] == "ok"
        relay.next["cred-dev-b"] = [None, "refused"]
        rung.finish = lambda *more: held.append(more)
        calls.tell(loop, rung, rung.get(call_id), "Laifu")
        rung.finish = finishes
        if finish == "after":
            finishes(*held.pop())

    # What was read before the note is written just after it, or the other way round.
    start = rung.start_push

    def start_push(delivery, device, *more, **named):
        if device == "dev-b" and finish == "before" and not held:
            finishes(call_id, [], [])  # nothing had gone anywhere yet
            assert rung.get(call_id).told.get("all") == 1
        started = start(delivery, device, *more, **named)
        if device == "dev-b" and not rung.get(call_id).outcome:
            told_everyone()
        return started

    rung.start_push = start_push
    go_on(loop, clock)
    assert shows(records, relay, "dev-b") == [says, "answered"] and rung.to_tell() == []


def test_what_ends_elsewhere_changes_nothing_here(loop, lane, records, relay, store, clock, notes):
    """Another bot taken back, another reminder deleted and another guest revoked, all as the push goes."""
    guest, kept, says = due_soon(loop, records, relay, store, clock, "rings")
    other = add_guest(records, "dev-x", name="Kazuha")
    spare = keep(store, records.get(guest.id), text="Tea", start="2026-12-26T19:00")

    def elsewhere():
        records.update(guest.id, bots=("laifu",))
        store.delete(records.get(guest.id), spare.id)
        records.revoke(other.id)

    assert when(loop, relay, "noted", elsewhere) == []
    go_on(loop, clock)
    assert shows(records, relay, "dev-a") == shows(records, relay, "dev-b") == [says]
    assert ring(loop, lane, "dev-b", f"{kept.id}.{DUE}")["ok"]


def test_words_that_arrive_after_they_were_taken_back_are_covered_again(loop, lane, records, relay, store, clock, notes):
    guest, _kept, says = due_soon(loop, records, relay, store, clock, "missed")
    relay.next["cred-dev-b"] = ["held"]
    assert when(loop, relay, "going", lambda: records.update(guest.id, bots=("kumo",))) == []
    go_on_once(loop)
    relay.arrive()
    later(loop, clock, calls.LATE_S)
    later(loop, clock, 20)
    seen = shows(records, relay, "dev-b")
    assert seen[-1] == "withdrawn" and seen.count(says) == 1, seen


def test_taken_back_covers_words_after_an_end_that_said_missed(loop, lane, records, relay, store, clock, notes):
    """Its lost ring was ended as missed; the reminder itself goes after, and the bot is taken back as it does."""
    guest, _kept, says = due_soon(loop, records, relay, store, clock, "missed", lost=True)
    rung = loop.reminders.calls
    rung.end_due(records.get)
    calls.tell(loop, rung, rung.to_tell()[0], "Laifu")
    assert shows(records, relay, "dev-b") == ["missed"]
    assert when(loop, relay, "going", lambda: records.update(guest.id, bots=("kumo",))) == []
    go_on(loop, clock)
    assert shows(records, relay, "dev-b") == ["missed", says, "withdrawn"]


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
    assert seen == [RINGS if after < calls.RING_S else "reminder"], "it alerts them, and never rings once its minute is over"
    said = ring(loop, lane, "dev-a", f"{kept.id}.{DUE}")
    assert said["ok"] is ok and (ok or said["code"] == "over")
    later(loop, clock, 20)
    assert overs(lane, "dev-b") == [{"id": f"{kept.id}.{DUE}", "outcome": "answered" if ok else "missed"}]
    assert shows(records, relay, "dev-b")[-1] == ("answered" if ok else "reminder"), "no silent end over the only alert"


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


def hourly(store, guest, how="call"):
    return keep(store, guest, how=how, repeat={"unit": "hour", "interval": 1})


NEXT = "2026-12-26T18:00"
NEXT_RINGS = f"rings {DUE + 3600}"


def places(store):
    with store._read() as connection:
        return connection.execute("SELECT device, due FROM places ORDER BY device").fetchall()


@pytest.mark.parametrize("how", ["revoked", "left"])
def test_a_guest_who_goes_as_a_push_is_refused_leaves_no_place_behind(loop, lane, records, relay, store, clock, notes, two,
                                                                     root, how):
    """Its place is noted before the push, and put back when that never went: not over what was forgotten meanwhile."""
    hourly(store, two)
    fire(loop, clock, FIVE)
    later(loop, clock, 75)  # it rang out, and each phone was told
    assert places(store) == [("dev-a", DUE), ("dev-b", DUE)]
    relay.next["cred-dev-b"] = ["refused"]
    done = when(loop, relay, "going", lambda: handlers.revoke(root, two.id, loop=loop) if how == "revoked"
                else store.forget_guest(two.id))
    fire(loop, clock, NEXT)
    assert done and places(store) == []


def retry_at(store, when):
    """What's still to go is tried again then, wherever its waits had come to."""
    with store._write() as connection:
        connection.execute("UPDATE deliveries SET next_try=?", (int(when),))


@pytest.mark.parametrize("how", ["call", "notification"])
@pytest.mark.parametrize("after", [0, 31, 65, 300])
def test_an_older_retry_never_covers_the_next_hour(loop, lane, records, relay, store, clock, notes, two, how, after):
    """The relay was away for the hour: once it's back, the old one is tried as the next rings, or later."""
    hourly(store, two, how)
    relay.status = 503
    fire(loop, clock, FIVE)
    retry_at(store, DUE + 3600 + after)
    relay.status = None
    fire(loop, clock, NEXT)
    later(loop, clock, after)
    later(loop, clock, 20)
    for device in ("dev-a", "dev-b"):
        seen = shows(records, relay, device)
        assert seen[0] == (NEXT_RINGS if how == "call" else "reminder") and len(seen) == (2 if how == "call" and after > 60 else 1), seen
        assert seen[1:] in ([], ["missed"])


def test_an_older_retry_on_its_way_goes_before_the_next_ring(loop, lane, records, relay, store, clock, notes, two):
    """The other order: the old one is being sent as the next comes due, and that waits for it."""
    kept = hourly(store, two)
    relay.status = 503
    fire(loop, clock, FIVE)
    relay.status = None
    clock.now = DUE + 3599
    retry_at(store, clock.now)
    old, = store.waiting()
    started, go = threading.Event(), threading.Event()

    def slow(credential, _payload):
        if credential == "cred-dev-b" and not started.is_set():
            started.set()
            go.wait(5)

    relay.before = slow
    worker = threading.Thread(target=reminders.deliver, args=(loop, store, old))
    worker.start()
    assert started.wait(5)
    clock.now = DUE + 3600
    loop.reminders.tick()
    time.sleep(0.3)
    assert NEXT_RINGS not in shows(records, relay, "dev-b"), "it waits for the one being sent"
    go.set()
    worker.join(5)
    settle(loop)
    assert shows(records, relay, "dev-b") == ["reminder", NEXT_RINGS]
    assert ring(loop, lane, "dev-b", f"{kept.id}.{DUE + 3600}")["ok"]


def test_through_an_outage_only_the_latest_hour_comes(loop, lane, records, relay, store, clock, notes, two):
    hourly(store, two)
    relay.status = 503
    for hour in ("17", "18", "19"):
        fire(loop, clock, f"2026-12-26T{hour}:00")
        later(loop, clock, 90)
    relay.status = None
    fire(loop, clock, "2026-12-26T20:00")
    for _ in range(4):
        retry_at(store, clock.now)
        later(loop, clock, 12)
    assert shows(records, relay, "dev-a") == shows(records, relay, "dev-b") == [f"rings {DUE + 3 * 3600}"]
    later(loop, clock, 60)
    assert shows(records, relay, "dev-b") == [f"rings {DUE + 3 * 3600}", "missed"]


def test_an_older_app_gets_each_hour_and_never_an_end(loop, lane, records, relay, store, clock, notes, two):
    """Beside a phone that rings, one whose app doesn't: only the reminder, in order, and nothing of the calls."""
    guest = rings(records, store, two, "dev-old")
    store.note_device(guest.id, "dev-old", NY, shows=True, can_ring=False)
    hourly(store, records.get(guest.id))
    fire(loop, clock, FIVE)
    assert ring(loop, lane, "dev-a", told(lane, "dev-a")[0]["id"])["ok"]
    later(loop, clock, 20)
    relay.next["cred-dev-old"] = ["refused"]
    fire(loop, clock, NEXT)
    later(loop, clock, 20)
    later(loop, clock, 80)
    assert shows(records, relay, "dev-old") == ["reminder", "reminder"] and overs(lane, "dev-old") == []
    assert shows(records, relay, "dev-b") == [RINGS, "answered", NEXT_RINGS, "missed"]


def test_an_app_put_back_to_an_older_version_still_hears_the_end(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    fire(loop, clock, FIVE)
    store.note_device(two.id, "dev-b", NY, shows=True, can_ring=False)
    assert ring(loop, lane, "dev-a", told(lane, "dev-a")[0]["id"])["ok"]
    assert shows(records, relay, "dev-b") == [RINGS, "answered"]


def test_the_only_alert_is_never_covered_by_a_silent_end(loop, lane, records, relay, store, clock, notes, two):
    """The ring was refused, so the late reminder is all that alerts them. A phone that's off shows the last push only."""
    for late in (62, 75):
        relay.shown.clear()
        keep(store, two, how="call", start="2026-12-26T17:00" if late == 62 else "2026-12-26T17:30")
        relay.status = 503
        fire(loop, clock, FIVE if late == 62 else "2026-12-26T17:30")
        relay.status = None
        retry_at(store, clock.now + late)
        later(loop, clock, late)
        later(loop, clock, 20)
        later(loop, clock, 20)
        assert shows(records, relay, "dev-b") == ["reminder"]


def test_a_phone_that_never_rang_gets_no_end(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    relay.next["cred-dev-b"] = ["refused"]
    fire(loop, clock, FIVE)
    assert ring(loop, lane, "dev-a", told(lane, "dev-a")[0]["id"])["ok"]
    later(loop, clock, 20)
    assert shows(records, relay, "dev-b") == [] and loop.reminders.calls.to_tell() == []


# --- A restart -----------------------------------------------------------------------------------------------------


class Crash(BaseException):
    """The process stops: nothing after the push runs."""


def crash_after(loop, store, credential):
    """Delivers what's due, and stops right after the relay took ``credential``'s push."""
    store.claim_due()
    due = store.waiting()[-1]
    real = client.request_json

    def stops(url, **more):
        real(url, **more)
        if more["credential"] == credential:
            raise Crash

    client.request_json = stops
    try:
        with pytest.raises(Crash):
            reminders.deliver(loop, store, due)
    finally:
        client.request_json = real


@pytest.fixture
def restarted(root, lane, clock, monkeypatch):
    made = []

    def start():
        again = make_loop(root, lane, clock=clock)
        monkeypatch.setattr(again, "holding", lambda: True)
        made.append(again)
        return again

    yield start
    for one in made:
        one.stop()


def test_a_ring_the_relay_took_before_a_restart_is_answered(loop, lane, records, relay, store, clock, notes, monkeypatch, restarted):
    guest = rings(records, store, add_guest(records, "dev-a"), "dev-a")
    kept = keep(store, guest, how="call")
    monkeypatch.setattr(lane, "peer", lambda _device: None)
    clock.now = DUE
    crash_after(loop, store, "cred-dev-a")
    after = restarted()
    relay.status = 503  # and its next try doesn't get through
    later(after, clock, 5)
    relay.status = None
    monkeypatch.setattr(lane, "peer", lambda device: peer(device))
    assert ring(after, lane, "dev-a", f"{kept.id}.{DUE}")["data"]["text"] == "Pick up the kids"
    later(after, clock, 30)
    assert shows(records, relay, "dev-a") == [RINGS]


def test_a_ring_still_on_its_way_at_a_restart_is_ended_after_it(loop, lane, records, relay, store, clock, notes, two, restarted):
    """Another phone answers after the restart, and only then does Apple bring the first one's ring."""
    kept = keep(store, two, how="call")
    clock.now = DUE
    relay.next["cred-dev-b"] = ["held"]
    real = guest_push.send_one

    def stops(the_loop, guest_id, device, event):
        real(the_loop, guest_id, device, event)
        if device.id == "dev-b":
            raise Crash

    guest_push.send_one = stops
    try:
        store.claim_due()
        with pytest.raises(Crash):
            reminders.deliver(loop, store, store.waiting()[0])
    finally:
        guest_push.send_one = real
    after = restarted()
    assert ring(after, lane, "dev-a", f"{kept.id}.{DUE}")["ok"]
    later(after, clock, 1)
    assert shows(records, relay, "dev-b") == ["answered"]
    relay.arrive()
    later(after, clock, calls.LATE_S + 1)
    later(after, clock, 20)
    assert shows(records, relay, "dev-b") == ["answered", RINGS, "answered"]
    assert ring(after, lane, "dev-b", f"{kept.id}.{DUE}")["code"] == "taken"


@pytest.mark.parametrize("stops", ["in the write", "after it"])
def test_a_stop_before_the_push_goes(loop, lane, records, relay, store, clock, notes, monkeypatch, restarted, stops):
    """Noted whole or not at all. Noted and never sent can't be told from sent: it's kept as it was, and goes once."""
    guest = rings(records, store, add_guest(records, "dev-a"), "dev-a")
    kept = keep(store, guest, how="call")
    monkeypatch.setattr(lane, "peer", lambda _device: None)
    clock.now = DUE
    rung = loop.reminders.calls
    start = rung.start_push

    def stop(*_a, **_k):
        raise Crash

    def then_stop(*more, **named):
        start(*more, **named)
        raise Crash

    if stops == "in the write":
        rung._sent = stop
    else:
        rung.start_push = then_stop
    store.claim_due()
    with pytest.raises(Crash):
        reminders.deliver(loop, store, store.waiting()[0])
    noted = rung.get(f"{kept.id}.{DUE}").told
    assert ("rang:dev-a" in noted) == ("maybe:dev-a" in store.waiting()[0].sent) == (stops == "after it")
    after = restarted()
    relay.status = 503
    later(after, clock, 1)
    relay.status = None
    after_store = after.reminders.store
    if stops == "in the write":
        after_store.update(guest, kept.id, text="Pick up the cake")  # nothing went, so it's theirs to change
    else:
        with pytest.raises(reminders.ReminderError, match="going"):
            after_store.update(guest, kept.id, text="Pick up the cake")
    later(after, clock, 20)
    later(after, clock, 40)
    assert shows(records, relay, "dev-a") == [RINGS]
    monkeypatch.setattr(lane, "peer", lambda device: peer(device))
    said = ring(after, lane, "dev-a", f"{kept.id}.{DUE}")
    assert said["data"]["text"] == ("Pick up the cake" if stops == "in the write" else "Pick up the kids")


def test_after_a_restart_an_old_end_spares_the_ring_it_interrupted(loop, lane, records, relay, store, clock, notes, two, restarted):
    kept = hourly(store, two)
    fire(loop, clock, FIVE)
    relay.status = 503
    moved(store, two, kept, 2)
    tick(loop)  # the first one's end doesn't get through
    relay.status = None
    clock.now = DUE + 120
    crash_after(loop, store, "cred-dev-b")
    after = restarted()
    later(after, clock, 5)
    later(after, clock, 20)
    assert shows(records, relay, "dev-b") == [RINGS, f"rings {DUE + 120}"]


# --- Lost answers --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("end", ["unheard", "held", "lost", "refused"])
def test_a_late_ring_is_ended_whatever_became_of_the_first_end(loop, lane, records, relay, store, clock, notes, two, end):
    keep(store, two, how="call")
    relay.next["cred-dev-b"] = ["held", end]
    fire(loop, clock, FIVE)
    assert ring(loop, lane, "dev-a", told(lane, "dev-a")[0]["id"])["ok"]
    relay.arrive()
    later(loop, clock, calls.LATE_S + 1)
    later(loop, clock, 20)
    assert shows(records, relay, "dev-b")[-1] == "answered" and RINGS in shows(records, relay, "dev-b")
    assert loop.reminders.calls.to_tell() == []


def test_taken_back_goes_on_over_a_reminder_that_didnt_ring(loop, lane, records, relay, store, clock, notes):
    """The one silent push that does cover it: its words may not stay."""
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    guest = rings(records, store, guest, "dev-a", "dev-b")
    keep(store, guest, how="call")
    relay.status = 503
    fire(loop, clock, FIVE)
    relay.status = None
    retry_at(store, clock.now + 62)
    later(loop, clock, 62)
    assert shows(records, relay, "dev-b") == ["reminder"]
    records.update(guest.id, bots=("kumo",))
    later(loop, clock, 2)
    later(loop, clock, 20)
    assert shows(records, relay, "dev-b") == ["reminder", "withdrawn"]


# --- What a failed push means --------------------------------------------------------------------------------------


@pytest.mark.parametrize("error, went", [
    (TimeoutError(), None), (ConnectionResetError(), None), (urllib.error.URLError(TimeoutError()), None),
    (urllib.error.URLError(ConnectionRefusedError()), False),
    (urllib.error.URLError(socket.gaierror()), False), (urllib.error.URLError(ssl.SSLCertVerificationError()), False),
    (guest_push.relay_urls.RelayURLError("not allowed"), False), (urllib.error.URLError(ssl.SSLError()), None),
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


def test_on_the_real_relay_the_next_hour_survives_the_last_ones_retry(loop, lane, records, store, clock, notes, real, monkeypatch, restarted):
    """The relay is out of reach for an hour, then back. Hermes restarts as the next ring goes, and the old one is tried."""
    base, capture = real()
    guest = rings(records, store, add_guest(records, "dev-a"), "dev-a", "dev-b", push=False)
    pair(records, guest, "dev-a", base, "a")
    pair(records, guest, "dev-b", base, "b")
    kept = hourly(store, records.get(guest.id))
    send = client.request_json

    def away(*_a, **_k):
        raise ConnectionRefusedError

    monkeypatch.setattr(client, "request_json", away)
    fire(loop, clock, FIVE)
    monkeypatch.setattr(client, "request_json", send)
    retry_at(store, DUE + 3630)
    clock.now = DUE + 3600
    push = next(d.push for d in records.get(guest.id).devices if d.id == "dev-b")
    crash_after(loop, store, push["credential"])
    after = restarted()
    later(after, clock, 31)
    assert reached(records, "dev-a", capture, "a")[0] == reached(records, "dev-b", capture, "b")[0] == [NEXT_RINGS]
    assert ring(after, lane, "dev-a", f"{kept.id}.{DUE + 3600}")["ok"]
    assert ring(after, lane, "dev-b", f"{kept.id}.{DUE + 3600}")["code"] == "taken"
    later(after, clock, 1)
    later(after, clock, calls.LATE_S + 1)
    later(after, clock, 20)
    got, places = reached(records, "dev-b", capture, "b")
    assert got[0] == NEXT_RINGS and set(got[1:]) == {"answered"} and len(places) == 1
    assert reached(records, "dev-a", capture, "a")[0] == [NEXT_RINGS]
