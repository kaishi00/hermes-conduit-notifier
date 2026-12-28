"""A reminder that calls its guest: one ring, one answer, and every other device told."""
import sqlite3
import sys

import pytest

from test_guest_reminders import (NY, _sent, ask, at, call, clock, fire, keep, lane, loop, notes, records,  # noqa: F401
                                  relay, reminders, root, store, told)
from test_guest_loop import add_guest, make_loop, peer, replies, settle
from test_guest_push import _paired

calls = sys.modules["conduit_push.guest_reminder_calls"]
protocol = sys.modules["conduit_push.guest_protocol"]
handlers = sys.modules["conduit_push.guest_handlers"]
records_module = sys.modules["conduit_push.guest_records"]
e2e = sys.modules["conduit_push.e2e"]

FIVE = "2026-12-26T17:00"


def rings(records, store, guest, *devices, push=True):
    """The guest's devices, each with an app that rings, and notifications on."""
    for device in devices:
        if device not in {d.id for d in records.get(guest.id).devices}:
            invite, secret = records.invite(guest.name, guest.mode, guest.bots, guest_id=guest.id)
            records.add_device(records.take_invite(invite.id, secret),
                               records_module.Device(id=device, name="phone", joined_at=0, last_seen=0))
        store.note_device(guest.id, device, NY, shows=True, can_ring=True)
        if push:
            _paired(records, guest, device)
    return records.get(guest.id)


def ring(loop, lane, device, call_id, did="answer"):
    req = f"ring-{len(lane.sent):05d}"
    lane.deliver(peer(device), protocol.RING, {"req": req, "id": call_id, "did": did})
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    return next(body for body in reversed(replies(lane, device)) if body["req"] == req)


def overs(lane, device):
    return [body for _, kind, _, body in _sent(lane, device) if kind == protocol.RING_OVER]


def pushed(records, relay, device):
    """What each push to a device says once its phone opened it, with its level."""
    push = next(d.push for g in records.all() for d in g.devices if d.id == device)
    keys = e2e.keys_from_state(push)
    return [(post["payload"].get("level"), e2e.open_event(post["payload"], keys, installation_id=push["installation_id"],
                                                          gateway_id=push["gateway_id"]))
            for post in relay.posts() if post["credential"] == push["credential"]]


def tick(loop):
    loop.reminders.tick()
    settle(loop)


@pytest.fixture
def two(records, store):
    guest = add_guest(records, "dev-a")
    return rings(records, store, guest, "dev-a", "dev-b")


def test_the_first_answer_speaks_and_the_other_device_stops(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    fire(loop, clock, FIVE)
    body, = told(lane, "dev-a")
    until = at(FIVE, NY) + calls.RING_S
    assert body["ring"] == {"until": until} and body == told(lane, "dev-b")[0] and not notes.written
    (level, first), = pushed(records, relay, "dev-b")
    assert level == "time-sensitive" and first["ring"] == {"id": body["id"], "until": until}
    clock.now += 5
    said = ring(loop, lane, "dev-a", body["id"])
    assert said["ok"] and said["data"] == {"text": "Pick up the kids", "bot": "laifu", "due": body["due"]}
    assert ring(loop, lane, "dev-b", body["id"])["code"] == "taken"
    assert ring(loop, lane, "dev-b", body["id"], "decline")["code"] == "taken"
    assert ring(loop, lane, "dev-a", body["id"])["ok"]  # its ok was lost: the same answer again
    stopped = ring(loop, lane, "dev-a", body["id"], "decline")
    assert stopped["ok"] and "text" not in stopped["data"], "its own, so never told another took it"
    tick(loop)
    assert overs(lane, "dev-b") == [{"id": body["id"], "outcome": "answered"}] and overs(lane, "dev-a") == []
    level, second = pushed(records, relay, "dev-b")[1]
    assert level == "passive" and second["ring"]["over"] == "answered" and len(pushed(records, relay, "dev-a")) == 1
    slots = {post["payload"]["e2e"]["tok"] for post in relay.posts() if post["credential"] == "cred-dev-b"}
    assert len(slots) == 1  # it takes the ringing one's place


def test_a_decline_ends_it_everywhere(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    fire(loop, clock, FIVE)
    call_id = told(lane, "dev-a")[0]["id"]
    said = ring(loop, lane, "dev-b", call_id, "decline")
    assert said["ok"] and "text" not in said["data"], "declined: no words to read"
    assert ring(loop, lane, "dev-b", call_id)["code"] == "taken", "nor by answering after all"
    assert ring(loop, lane, "dev-a", call_id)["code"] == "taken"
    assert overs(lane, "dev-a") == [{"id": call_id, "outcome": "declined"}]


def test_nobody_answering_is_missed_once(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    fire(loop, clock, FIVE)
    call_id = told(lane, "dev-a")[0]["id"]
    clock.now += calls.RING_S + 5
    tick(loop)
    assert not overs(lane, "dev-a")  # an answer may still be on its way
    clock.now += 10
    tick(loop)
    tick(loop)
    tick(loop)
    for device in ("dev-a", "dev-b"):
        assert overs(lane, device) == [{"id": call_id, "outcome": "missed"}]
        assert [p["ring"].get("over") for _, p in pushed(records, relay, device)] == [None, "missed"]
        assert pushed(records, relay, device)[1][1]["body"] == "Pick up the kids"
    assert ring(loop, lane, "dev-a", call_id)["code"] == "over"


@pytest.mark.parametrize("do", ["pause", "delete"])
def test_a_repeat_paused_or_deleted_while_it_rings_stops(loop, lane, records, relay, store, clock, notes, two, do):
    kept = keep(store, two, how="call", repeat={"unit": "day", "interval": 1})
    fire(loop, clock, FIVE)
    call_id = told(lane, "dev-a")[0]["id"]
    assert ask(loop, lane, "dev-a", do=do, id=kept.id)["ok"]
    tick(loop)
    assert overs(lane, "dev-b") == [{"id": call_id, "outcome": "withdrawn"}]
    assert "Pick up" not in pushed(records, relay, "dev-b")[1][1]["body"]
    assert ring(loop, lane, "dev-b", call_id)["code"] == "gone"


@pytest.mark.parametrize("how", ["bot removed", "removed and given back", "revoked", "left"])
def test_a_ring_never_outlives_its_grant(loop, lane, records, relay, store, clock, notes, root, how):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    rings(records, store, guest, "dev-a")
    keep(store, records.get(guest.id), how="call")
    fire(loop, clock, FIVE)
    call_id = told(lane, "dev-a")[0]["id"]
    if how == "revoked":
        handlers.revoke(root, guest.id, loop=loop)
    elif how == "left":
        lane.deliver(peer("dev-a"), protocol.LEAVE, {"req": "leave-0001"})
        loop.poll_once(wait=0)
    else:
        records.update(guest.id, bots=("kumo",))
        if how != "bot removed":
            records.update(guest.id, bots=("kumo", "laifu"), grant_revision=records.get(guest.id).grant_revision)
        assert ring(loop, lane, "dev-a", call_id)["code"] == "gone"
    settle(loop)
    tick(loop)
    if how in ("revoked", "left"):
        with sqlite3.connect(store.path) as db:
            assert db.execute("SELECT COUNT(*) FROM calls").fetchone() == (0,)
        assert not overs(lane, "dev-a")
    else:
        assert overs(lane, "dev-a") == [{"id": call_id, "outcome": "withdrawn"}]


def test_a_restart_rings_no_second_time_and_keeps_the_answer(loop, lane, records, relay, store, clock, notes, root, two):
    keep(store, two, how="call")
    relay.status = 503
    fire(loop, clock, FIVE)
    body, = told(lane, "dev-a")
    assert ring(loop, lane, "dev-a", body["id"])["ok"]
    relay.status = None
    again = make_loop(root, lane, clock=clock)
    again.holding = lambda: True
    clock.now += 40
    tick(again)
    assert again.reminders.calls.get(body["id"]).device == "dev-a" and len(told(lane, "dev-b")) == 1
    # The push that failed isn't tried again once it was answered. That phone never rang, so there's no end to push:
    # only its app, which has the card, hears it.
    assert [p["ring"].get("over") for _, p in pushed(records, relay, "dev-b")] == [None], "the one the relay refused"
    assert overs(lane, "dev-b") == [{"id": body["id"], "outcome": "answered"}]
    again.stop()


def test_a_phone_told_late_hears_it_was_missed(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    relay.status = 503
    fire(loop, clock, FIVE)
    relay.status = None
    clock.now += 120
    tick(loop)
    tick(loop)
    clock.now += 40
    loop.reminders._told_at.clear()
    tick(loop)
    says = [(level, p.get("ring", {}).get("over", "rings" if "ring" in p else None)) for level, p in pushed(records, relay, "dev-a")]
    assert says[0] == ("time-sensitive", "rings"), "the one the relay refused"
    # Its phone hadn't alerted them at all: the reminder does, and it never rings.
    # Nothing silent covers it after: with the phone off, that would be all it shows.
    assert says[1:] == [("time-sensitive", None)] and overs(lane, "dev-a")[0]["outcome"] == "missed"


@pytest.mark.parametrize("late", [True, False])
def test_late_or_with_no_app_that_rings_it_is_a_notification(loop, lane, records, relay, store, clock, notes, late):
    guest = add_guest(records, "dev-a")
    if late:
        rings(records, store, guest, "dev-a")
    else:
        store.note_device(guest.id, "dev-a", NY, shows=True)
        _paired(records, guest, "dev-a")
    keep(store, records.get(guest.id), how="call")
    fire(loop, clock, "2026-12-26T17:20" if late else FIVE)
    body, = told(lane, "dev-a")
    assert "ring" not in body and body["text"] == "Pick up the kids"
    (level, push), = pushed(records, relay, "dev-a")
    assert "ring" not in push and push["body"] == ("Pick up the kids (17:00)" if late else "Pick up the kids")
    assert ring(loop, lane, "dev-a", body["id"])["code"] == "gone"


def test_another_guest_can_neither_answer_nor_hear_it(loop, lane, records, relay, store, clock, notes, two):
    other = add_guest(records, "dev-x", name="Kazuha")
    rings(records, store, other, "dev-x")
    keep(store, two, how="call")
    fire(loop, clock, FIVE)
    call_id = told(lane, "dev-a")[0]["id"]
    assert ring(loop, lane, "dev-x", call_id)["code"] == "gone"
    assert not told(lane, "dev-x") and not pushed(records, relay, "dev-x")
    assert ring(loop, lane, "dev-a", call_id)["ok"]


def test_the_other_ways_a_reminder_comes_never_ring(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two)
    fire(loop, clock, FIVE)
    assert "ring" not in told(lane, "dev-a")[0] and "ring" not in pushed(records, relay, "dev-a")[0][1]
    assert not overs(lane, "dev-a")


def test_a_device_says_it_rings_with_its_zone_and_an_older_app_takes_it_back(loop, lane, records, store):
    guest = add_guest(records, "dev-a")
    ask(loop, lane, "dev-a", zone=NY, rings=True)
    assert store.rings_on(guest) == {"dev-a"}
    ask(loop, lane, "dev-a", zone=NY, rings="yes")
    assert store.rings_on(guest) == frozenset()


def test_reminders_kept_by_the_plugin_before_stay(root, records, clock):
    """A store of version 1, with a reminder, a device and one that's going out."""
    guest = add_guest(records, "dev-a")
    made = reminders.Store(root, clock=clock)
    kept = keep(made, records.get(guest.id))
    made.note_device(guest.id, "dev-a", NY, shows=True)
    with sqlite3.connect(made.path) as db:
        db.execute("DROP TABLE calls")
        db.execute("DROP TABLE places")
        db.execute("ALTER TABLE devices DROP COLUMN rings")
        db.execute("PRAGMA user_version=1")
    again = reminders.Store(root, clock=clock)
    assert again.rings_on(guest) == frozenset() and again.zone_of(guest.id) == NY
    assert [r.id for r in again.of(records.get(guest.id))] == [kept.id]
    again.note_device(guest.id, "dev-a", NY, shows=True, can_ring=True)
    assert again.rings_on(guest) == {"dev-a"}


def test_the_bot_says_how_it_really_rings(records, store, call):
    guest = add_guest(records, "dev-a")
    args = {"action": "create", "text": "Tea", "at": FIVE, "how": "call"}
    store.note_device(guest.id, "dev-a", NY, shows=True)
    assert "can't ring yet" in call(guest, **args)["reaches_them"]
    store.note_device(guest.id, "dev-a", NY, shows=True, can_ring=True)
    assert "while Conduit is open" in call(guest, **args)["reaches_them"]
    _paired(records, guest, "dev-a")
    said = call(records.get(guest.id), **args)
    assert "Answer and Decline" in said["reaches_them"] and said["reminder"]["how"] == "call"


def add_watch(records, store, guest, watch="dev-watch", phone="dev-a"):
    """The guest's Watch, let in by their iPhone, saying it rings as a phone does."""
    invite, secret = records.invite("Mei", "shared", ("laifu",), guest_id=guest.id, parent=phone)
    records.join(invite.id, secret, records_module.Device(id=watch, name="Apple Watch", joined_at=0, last_seen=0))
    store.note_device(guest.id, watch, NY, shows=True, can_ring=True)
    guest = records.get(guest.id)
    assert {d.id: d.parent for d in guest.devices}[watch] == phone
    return guest


def test_their_watch_never_rings_or_takes_the_answer(loop, lane, records, relay, store, clock, notes, two):
    """However it asks: their iPhone still rings, and answers."""
    guest = add_watch(records, store, two)
    assert store.rings_on(guest) == {"dev-a", "dev-b"}
    keep(store, guest, how="call")
    fire(loop, clock, FIVE)
    call_id = told(lane, "dev-a")[0]["id"]
    assert ring(loop, lane, "dev-watch", call_id)["code"] == "gone"
    assert ring(loop, lane, "dev-watch", call_id, "decline")["code"] == "gone"
    assert ring(loop, lane, "dev-a", call_id)["ok"]
    assert told(lane, "dev-watch") == []


def test_with_only_their_watch_to_ring_it_is_a_reminder_not_a_call(loop, lane, records, store, clock, notes):
    guest = add_guest(records, "dev-a")
    store.note_device(guest.id, "dev-a", NY, shows=True)
    guest = add_watch(records, store, guest)
    keep(store, guest, how="call")
    fire(loop, clock, FIVE)
    body, = told(lane, "dev-a")
    assert "ring" not in body and told(lane, "dev-watch") == []
    assert loop.reminders.calls.get(body["id"]) is None, "no call was started for a Watch alone"


# --- What the last review found ---------------------------------------------------------------


def older(records, store, guest, device):
    """One more phone of theirs, with notifications on and an app that doesn't ring."""
    guest = rings(records, store, guest, device)
    store.note_device(guest.id, device, NY, shows=True, can_ring=False)
    return records.get(guest.id)


def test_an_older_phone_still_gets_its_reminder_after_another_answered(loop, lane, records, relay, store, clock, notes, two):
    guest = older(records, store, two, "dev-old")
    keep(store, guest, how="call")
    relay.status = 503
    fire(loop, clock, FIVE)
    assert ring(loop, lane, "dev-a", told(lane, "dev-a")[0]["id"])["ok"]
    relay.status = None
    before = len(pushed(records, relay, "dev-old"))
    clock.now += 40
    tick(loop)
    after = pushed(records, relay, "dev-old")[before:]
    assert [(level, p["body"], "ring" in p) for level, p in after] == [("time-sensitive", "Pick up the kids", False)]


def test_a_minute_that_is_over_never_rings_a_phone_told_late(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call")
    relay.status = 503
    fire(loop, clock, FIVE)
    relay.status = None
    before = len(pushed(records, relay, "dev-a"))
    clock.now += calls.RING_S + 5  # over, and not marked missed yet
    tick(loop)
    late = pushed(records, relay, "dev-a")[before:]
    assert late and not any("ring" in p and not p["ring"].get("over") for _, p in late)
    assert late[0][0] == "time-sensitive" and late[0][1]["body"] == "Pick up the kids"


def test_one_answered_while_the_pushes_go_stops_the_phones_after_it(loop, lane, records, relay, store, clock, notes, two, monkeypatch):
    keep(store, two, how="call")
    push, real, seen = sys.modules["conduit_push.guest_push"], sys.modules["conduit_push.guest_push"].send_one, []

    def slow(the_loop, guest_id, device, event):
        if not seen:  # answered on the first phone while its push is still going
            call_id = event["ring"]["id"]
            assert the_loop.reminders.calls.settle(records.get(guest_id), "dev-a", call_id, "answer")[0] == "ok"
        seen.append((device.id, event["ring"].get("over")))
        return real(the_loop, guest_id, device, event)

    monkeypatch.setattr(push, "send_one", slow)
    fire(loop, clock, FIVE)
    tick(loop)
    assert seen == [("dev-a", None)] and overs(lane, "dev-b")[0]["outcome"] == "answered", "the second never rings"


def test_one_answered_while_its_push_goes_is_told_after_it(loop, lane, records, relay, store, clock, notes, two, monkeypatch):
    """The end may have gone first: the ringing push took its place, so the end goes again."""
    keep(store, two, how="call")
    push, real, seen = sys.modules["conduit_push.guest_push"], sys.modules["conduit_push.guest_push"].send_one, []

    def slow(the_loop, guest_id, device, event):
        if device.id == "dev-b" and not event["ring"].get("over") and not seen.count(("dev-b", None)):
            the_loop.reminders.calls.settle(records.get(guest_id), "dev-a", event["ring"]["id"], "decline")
        seen.append((device.id, event["ring"].get("over")))
        return real(the_loop, guest_id, device, event)

    monkeypatch.setattr(push, "send_one", slow)
    fire(loop, clock, FIVE)
    mine = [over for device, over in seen if device == "dev-b"]
    assert mine[:2] == [None, "declined"], seen


def test_one_that_happens_once_deleted_while_it_rings_stops(loop, lane, records, relay, store, clock, notes, two):
    kept = keep(store, two, how="call")
    fire(loop, clock, FIVE)
    call_id = told(lane, "dev-a")[0]["id"]
    assert store.of(two) == []
    assert ask(loop, lane, "dev-a", do="delete", id=kept.id)["ok"]
    tick(loop)
    assert overs(lane, "dev-b") == [{"id": call_id, "outcome": "withdrawn"}]
    assert ask(loop, lane, "dev-a", do="delete", id=kept.id)["code"] == "gone"


def test_an_edit_before_anyone_was_told_is_what_comes(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    guest = rings(records, store, guest, "dev-a")
    kept = keep(store, guest, how="call")
    monkeypatch.setattr(lane, "peer", lambda _device: None)
    relay.status = 503
    fire(loop, clock, FIVE)
    assert loop.reminders.calls.get(f"{kept.id}.{at(FIVE, NY)}") is None, "nobody was told, so nothing rings yet"
    store.update(guest, kept.id, text="Pick up the cake")
    monkeypatch.setattr(lane, "peer", lambda device: peer(device))
    relay.status = None
    clock.now += 40
    tick(loop)
    body, = told(lane, "dev-a")
    assert body["text"] == "Pick up the cake" and body["ring"]["until"] == int(clock.now) + calls.RING_S
    assert ring(loop, lane, "dev-a", body["id"])["data"]["text"] == "Pick up the cake"


def test_the_same_request_again_is_answered_as_things_stand_now(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    guest = rings(records, store, guest, "dev-a", "dev-b")
    keep(store, guest, how="call")
    fire(loop, clock, FIVE)
    asked = {"req": "ring-same", "id": told(lane, "dev-a")[0]["id"], "did": "answer"}

    def again(device):
        lane.deliver(peer(device), protocol.RING, dict(asked))
        assert loop.poll_once(wait=0) == 1
        settle(loop)
        return replies(lane, device)[-1]

    assert again("dev-a")["data"]["text"] == "Pick up the kids"
    assert again("dev-b")["code"] == "taken"
    records.update(guest.id, bots=("kumo",))
    assert again("dev-a")["code"] == "gone"


def test_an_end_told_after_the_bot_was_taken_back_keeps_the_words(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    guest = rings(records, store, guest, "dev-a", "dev-b")
    keep(store, guest, how="call")
    fire(loop, clock, FIVE)
    call_id = told(lane, "dev-a")[0]["id"]
    relay.status = 503
    assert ring(loop, lane, "dev-a", call_id)["ok"]
    records.update(guest.id, bots=("kumo",))
    relay.status = None
    before = len(pushed(records, relay, "dev-b"))
    loop.reminders._told_at.clear()
    tick(loop)
    late = pushed(records, relay, "dev-b")[before:]
    assert late and all("Pick up" not in p["body"] and p["ring"]["over"] == "withdrawn" for _, p in late)


def test_an_old_end_never_takes_a_newer_rings_place(loop, lane, records, relay, store, clock, notes, two):
    keep(store, two, how="call", repeat={"unit": "day", "interval": 1})
    fire(loop, clock, FIVE)
    first = told(lane, "dev-a")[0]["id"]
    relay.status = 503
    assert ring(loop, lane, "dev-a", first)["ok"]
    old = loop.reminders.calls.get(first)
    relay.status = None
    with store._write() as connection:
        connection.execute("INSERT INTO calls (id, reminder, guest, profile, identity, epoch, text, due, until) "
                           "VALUES (?,?,?,?,?,?,?,?,?)", (f"{old.reminder}.{old.due + 60}", old.reminder, old.guest, old.profile,
                                                          old.identity, old.epoch, old.text, old.due + 60, old.until + 60))
        connection.execute("UPDATE places SET due=due+60 WHERE device='dev-b'")  # and its push went to that phone
    before = len(pushed(records, relay, "dev-b"))
    loop.reminders._told_at.clear()
    tick(loop)
    assert not [p for _, p in pushed(records, relay, "dev-b")[before:] if p["ring"].get("over") == "answered"]


def test_every_open_app_hears_the_end_before_any_push_goes(loop, lane, records, relay, store, clock, notes, two, monkeypatch):
    guest = rings(records, store, two, "dev-c")
    keep(store, guest, how="call")
    fire(loop, clock, FIVE)
    heard = []
    monkeypatch.setattr(sys.modules["conduit_push.guest_push"], "send_one",
                        lambda *_a: heard.append((len(overs(lane, "dev-b")), len(overs(lane, "dev-c")))) or True)
    assert ring(loop, lane, "dev-a", told(lane, "dev-a")[0]["id"])["ok"]
    assert heard and heard[0] == (1, 1)


def test_many_already_told_never_hide_the_next(store, two, clock):
    with store._write() as connection:
        for n in range(60):
            connection.execute("INSERT INTO calls (id, reminder, guest, profile, text, due, until, outcome, told, over_at) "
                               "VALUES (?,?,?,?,?,?,?,?,?,?)", (f"{n:016x}.5", f"{n:016x}", two.id, "laifu", "x", 5, 65, "missed",
                                                                 '{"all": 1}' if n < 55 else "{}", int(clock.now) - 100 + n))
    assert len(sys.modules["conduit_push.guest_reminders"].rings.Calls(store, lambda *_a: True).to_tell()) == 5


@pytest.mark.parametrize("words", ["\U0001f9f8" * 500, "\u5b69" * 500, "a" * 500])
def test_a_long_reminder_keeps_its_buttons(loop, lane, records, relay, store, clock, notes, two, words):
    import random

    if words[0] != "a":  # not one that packs small
        random.seed(5)
        words = "".join(chr(ord(words[0]) + random.randrange(200)) for _ in range(500))
    keep(store, two, how="call", text=words)
    fire(loop, clock, FIVE)
    (_, push), = pushed(records, relay, "dev-b")
    assert push["ring"]["id"] and push["guest"], "Answer and Decline"
    assert push["body"].rstrip("\u2026")[:50] == words[:50]
    assert ring(loop, lane, "dev-b", told(lane, "dev-b")[0]["id"])["data"]["text"] == words


def test_the_bot_says_how_to_turn_ringing_on_though_an_older_phone_has_notifications(records, store, call):
    guest = add_guest(records, "dev-a")
    guest = rings(records, store, guest, "dev-a", push=False)
    guest = older(records, store, guest, "dev-old")
    said = call(guest, action="create", text="Tea", at=FIVE, how="call")["reaches_them"]
    assert "while Conduit is open" in said and "To ring when it's closed" in said
