"""A guest's reminders: kept with their grant, fired once, and brought to that guest alone."""
import json
import sqlite3
import sys
from datetime import datetime, timezone

import pytest

from test_guest_loop import ROOT, _load, add_guest, make_loop, peer, replies, settle
from test_guest_push import FakeRelay, _paired  # noqa: F401 - FakeRelay is the relay fixture's

tool = _load("conduit_push.guest_reminders_tool", ROOT / "guest_reminders_tool.py")
reminders = sys.modules["conduit_push.guest_reminders"]
times = sys.modules["conduit_push.guest_reminder_times"]
handlers = sys.modules["conduit_push.guest_handlers"]
protocol = sys.modules["conduit_push.guest_protocol"]
records_module = sys.modules["conduit_push.guest_records"]
ledger_module = sys.modules["conduit_push.guest_ledger"]
chats = sys.modules["conduit_push.guest_chats"]
rules = sys.modules["conduit_push.guest_rules"]
turns = sys.modules["conduit_push.guest_turns"]
from test_guest_push import lane, records, relay, root  # noqa: E402,F401 - fixtures

NY = "America/New_York"


def at(text, zone="UTC"):
    return times.epoch(datetime.strptime(text, "%Y-%m-%dT%H:%M"), zone)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock(at("2026-12-26T15:00", NY))


@pytest.fixture
def notes(monkeypatch):
    """Hermes' keyed note, once per key as the real one takes it; ``fail`` holds it back."""
    written = {}

    def write(home, chat, text, key, **more):
        if write.fail:
            return "busy"
        assert more["in_process"](home) is False and more["marks"] == {"conduit_guest_reminder": True}
        written.setdefault(key, (chat, text))
        return None

    write.fail = False
    write.written = written
    monkeypatch.setattr(reminders.cron_bot_chat, "write_note", write)
    monkeypatch.setattr(reminders, "can_post", lambda: True)
    monkeypatch.setattr(rules, "_session_row", lambda home, chat: {"id": chat})
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: ("http://127.0.0.1:1", "key"))
    made = []
    monkeypatch.setattr(turns, "create_chat", lambda *a, **k: made.append("fresh-1") or "fresh-1")
    monkeypatch.setattr(turns, "delete_chat", lambda *a, **k: True)
    write.made = made
    return write


@pytest.fixture
def loop(root, lane, clock, monkeypatch):
    made = make_loop(root, lane, clock=clock)
    monkeypatch.setattr(lane, "peer", lambda device_id: peer(device_id))
    monkeypatch.setattr(made, "holding", lambda: True)
    yield made
    made.stop()


@pytest.fixture
def store(loop):
    return loop.reminders.store


def keep(store, guest, *, text="Pick up the kids", start="2026-12-26T17:00", chat="chat-1", **more):
    return store.add(guest, "laifu", chat, text=text, start=start, zone=more.pop("zone", NY), **more)


def own_chat(loop, guest, chat="chat-1", mode=None):
    loop.ledger.add_chat(ledger_module.Chat(chat, "laifu", guest.id, mode or guest.mode, 1))


def fire(loop, clock, when, zone=NY):
    clock.now = at(when, zone)
    loop.reminders.tick()
    settle(loop)


def told(lane, device):
    return [body for _, kind, _, body in _sent(lane, device) if kind == protocol.REMINDER]


def _sent(lane, device):
    return [entry for entry in lane.sent if entry[0] == device]


# --- When it comes round ------------------------------------------------------------


@pytest.mark.parametrize("start, repeat, after, want", [
    ("2026-12-26T17:00", None, "2026-12-26T16:59", "2026-12-26T17:00"),
    ("2026-12-26T17:00", None, "2026-12-26T17:00", None),
    ("2026-12-26T07:00", {"unit": "day", "interval": 1}, "2026-12-26T07:00", "2026-12-27T07:00"),
    ("2026-12-26T07:00", {"unit": "day", "interval": 3}, "2026-12-27T09:00", "2026-12-29T07:00"),
    ("2026-12-25T07:00", {"unit": "week", "interval": 1, "days": [0, 1, 2, 3, 4]}, "2026-12-25T07:00", "2026-12-28T07:00"),
    # Saturday's reminder for Mondays first comes on the Monday.
    ("2026-12-26T07:00", {"unit": "week", "interval": 1, "days": [0]}, "2026-12-20T07:00", "2026-12-28T07:00"),
    ("2026-12-22T07:00", {"unit": "week", "interval": 2, "days": [1, 4]}, "2026-12-25T08:00", "2027-01-05T07:00"),
    ("2026-01-31T09:00", {"unit": "month", "interval": 1}, "2026-01-31T09:00", "2026-02-28T09:00"),
    ("2026-01-31T09:00", {"unit": "month", "interval": 1}, "2026-02-28T09:00", "2026-03-31T09:00"),
    ("2028-02-29T09:00", {"unit": "year", "interval": 1}, "2028-02-29T09:00", "2029-02-28T09:00"),
    ("2026-12-26T09:00", {"unit": "hour", "interval": 2}, "2026-12-26T12:30", "2026-12-26T13:00"),
    # The clocks go forward on 8 March: seven stays seven.
    ("2027-03-13T07:00", {"unit": "day", "interval": 1}, "2027-03-14T06:00", "2027-03-14T07:00"),
])
def test_the_next_time(start, repeat, after, want):
    got = times.next_after(start, NY, repeat, at(after, NY))
    assert got == (at(want, NY) if want else None)


def test_a_repeat_agrees_with_counting_day_by_day():
    from datetime import timedelta

    for unit, interval, days in (("day", 5, None), ("week", 3, [2, 6]), ("month", 5, None), ("year", 1, None)):
        repeat = {"unit": unit, "interval": interval, **({"days": days} if days else {})}
        start = datetime(2026, 8, 31, 8, 15)
        seen, now = [], at("2026-08-31T08:14", NY)
        while len(seen) < 30:
            now = times.next_after("2026-08-31T08:15", NY, repeat, now)
            seen.append(times.local(now, NY).replace(tzinfo=None))
        assert seen == sorted(set(seen)) and all((s.hour, s.minute) == (8, 15) for s in seen)
        if unit == "day":
            assert seen == [start + timedelta(days=5 * i) for i in range(30)]
        if unit == "week":
            assert {s.weekday() for s in seen} == {2, 6}


def test_an_unknown_zone_or_an_offset_is_never_taken():
    assert times.zone_name("Mars/Olympus") is None and times.zone_name("../../etc/passwd") is None
    assert times.zone_name(NY) == NY
    for bad in ("2026-12-26T17:00+02:00", "2026-12-26", "five", None, 5):
        with pytest.raises(times.TimeError):
            times.check_start(bad)


# --- Firing ---------------------------------------------------------------------------


def test_a_reminder_goes_to_its_guests_devices_only_and_once(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a")
    other = add_guest(records, "dev-b", name="Kazuha")
    _paired(records, guest, "dev-a")
    _paired(records, other, "dev-b")
    keep(store, records.get(guest.id))
    fire(loop, clock, "2026-12-26T16:59")
    assert not lane.sent and not relay.posts()
    fire(loop, clock, "2026-12-26T17:00")
    fire(loop, clock, "2026-12-26T17:01")
    body, = told(lane, "dev-a")
    assert (body["text"], body["bot"], body["due"]) == ("Pick up the kids", "laifu", at("2026-12-26T17:00", NY))
    assert "chat" not in body and not notes.written
    assert not _sent(lane, "dev-b")
    post, = relay.posts()
    assert post["credential"] == "cred-dev-a" and "e2e" in post["payload"]
    assert "Pick up" not in json.dumps(post["payload"]) and post["payload"]["level"] == "time-sensitive"
    assert store.of(records.get(guest.id)) == []


def test_a_restart_mid_delivery_sends_only_the_rest(loop, lane, records, relay, store, clock, notes, root):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    keep(store, records.get(guest.id))
    relay.status = 503
    fire(loop, clock, "2026-12-26T17:00")
    assert len(told(lane, "dev-a")) == 1 and len(relay.posts()) == 1
    relay.status = None
    again = make_loop(root, lane, clock=clock)
    again.holding = lambda: True
    clock.now += 60
    again.reminders.tick()
    settle(again)
    assert len(told(lane, "dev-a")) == 1 and len(relay.posts()) == 2
    ids = [post["payload"]["event_id"] for post in relay.posts()]
    assert ids[0] == ids[1]  # the relay takes an event once
    clock.now += 3600
    again.reminders.tick()
    settle(again)
    assert len(relay.posts()) == 2
    again.stop()


def test_a_repeating_reminder_missed_for_days_comes_once_or_waits(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    keep(store, records.get(guest.id), start="2026-12-27T07:00", repeat={"unit": "day", "interval": 1})
    fire(loop, clock, "2026-12-30T08:00")
    assert [body["due"] for body in told(lane, "dev-a")] == [at("2026-12-30T07:00", NY)]
    fire(loop, clock, "2027-01-02T20:00")  # thirteen hours late: the next is on its way
    assert len(told(lane, "dev-a")) == 1
    kept, = store.of(records.get(guest.id))
    assert kept.next_at == at("2027-01-03T07:00", NY)


def test_one_that_happens_once_comes_late_and_says_when(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    keep(store, records.get(guest.id))
    said = []
    real = reminders.guest_push.event_for
    monkeypatch.setattr(reminders.guest_push, "event_for",
                        lambda *a, **k: said.append(k["body"]) or real(*a, **k))
    fire(loop, clock, "2026-12-28T09:00")
    assert said == ["Pick up the kids (Sat 26 Dec 2026, 17:00)"]
    assert told(lane, "dev-a")[0]["text"] == "Pick up the kids"


def test_a_message_goes_in_the_guests_own_chat(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a", mode="private")
    _paired(records, guest, "dev-a")
    own_chat(loop, guest)
    keep(store, records.get(guest.id), how="message")
    fire(loop, clock, "2026-12-26T17:00")
    (chat, text), = notes.written.values()
    assert chat == "chat-1" and text.endswith("\nPick up the kids")
    assert told(lane, "dev-a")[0]["chat"] == "chat-1"


@pytest.mark.parametrize("owner", ["owner", "someone"])
def test_a_message_never_goes_in_a_chat_someone_else_started(loop, lane, records, relay, store, clock, notes, owner):
    guest = add_guest(records, "dev-a")
    if owner == "someone":
        loop.ledger.add_chat(ledger_module.Chat("chat-1", "laifu", "other-guest", "shared", 1))
    keep(store, records.get(guest.id), how="message")
    fire(loop, clock, "2026-12-26T17:00")
    (chat, _), = notes.written.values()
    assert chat == "fresh-1"
    made = loop.ledger.chat("fresh-1")
    assert (made.started_by, made.mode) == (guest.id, "shared")


def test_a_busy_chat_holds_the_message_not_the_notification(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    own_chat(loop, guest)
    keep(store, records.get(guest.id), how="message")
    notes.fail = True
    fire(loop, clock, "2026-12-26T17:00")
    assert len(relay.posts()) == 1 and "chat" not in told(lane, "dev-a")[0]
    notes.fail = False
    fire(loop, clock, "2026-12-26T17:02")
    assert len(notes.written) == 1 and len(relay.posts()) == 1 and len(told(lane, "dev-a")) == 1


def test_with_no_device_to_tell_it_is_written_in_the_chat(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a")
    own_chat(loop, guest)
    keep(store, records.get(guest.id))
    fire(loop, clock, "2026-12-26T17:00")
    assert len(notes.written) == 1
    store.note_device(guest.id, "dev-a", NY, shows=True)  # an app that shows reminders needs no message
    keep(store, records.get(guest.id), start="2026-12-26T18:00")
    fire(loop, clock, "2026-12-26T18:00")
    assert len(notes.written) == 1


def test_no_chat_is_made_for_a_notification_nobody_can_show(loop, lane, records, relay, store, clock, notes):
    """Asked for in the owner's chat, with nothing to show it on: it waits for a device, and is never put in a chat."""
    guest = add_guest(records, "dev-a")
    keep(store, records.get(guest.id))
    fire(loop, clock, "2026-12-26T17:00")
    assert not notes.written and not notes.made
    assert len(store.of(records.get(guest.id))) == 1  # still theirs to see and stop
    _paired(records, guest, "dev-a")
    fire(loop, clock, "2026-12-26T17:10")
    assert len(relay.posts()) == 1 and not notes.made and store.of(records.get(guest.id)) == []


def test_a_chat_that_fails_never_holds_the_notification(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")

    def down(*_args, **_more):
        raise turns.GuestTurnError("api_server_off")

    monkeypatch.setattr(turns, "create_chat", down)
    keep(store, records.get(guest.id), how="message")
    fire(loop, clock, "2026-12-26T17:00")
    assert len(relay.posts()) == 1 and len(told(lane, "dev-a")) == 1 and not notes.written


def test_messages_that_repeat_share_one_new_chat(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    keep(store, records.get(guest.id), how="message", start="2026-12-27T07:00", repeat={"unit": "day", "interval": 1})
    notes.fail = True
    monkeypatch.setattr(reminders, "NOTE_WAIT_S", 0.0)
    fire(loop, clock, "2026-12-27T07:00")
    notes.fail = False
    fire(loop, clock, "2026-12-27T07:05")
    fire(loop, clock, "2026-12-28T07:00")
    assert notes.made == ["fresh-1"] and [chat for chat, _ in notes.written.values()] == ["fresh-1"] * 2


def test_a_late_message_says_the_time_it_was_for(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a")
    own_chat(loop, guest)
    keep(store, records.get(guest.id), how="message")
    fire(loop, clock, "2026-12-26T19:00")
    (_, text), = notes.written.values()
    assert text.endswith("Pick up the kids (17:00)")


def test_a_repeat_held_up_past_its_time_waits_for_the_next(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    keep(store, records.get(guest.id), repeat={"unit": "day", "interval": 1})
    relay.status = 503
    fire(loop, clock, "2026-12-26T17:00")
    relay.status = None
    tried = len(relay.posts())
    fire(loop, clock, "2026-12-27T08:00")
    assert len(relay.posts()) == tried


# --- Whose it is ------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["revoked", "forgotten", "bot removed", "removed and given back"])
def test_nothing_comes_once_the_grant_is_gone(loop, lane, records, relay, store, clock, notes, how):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    _paired(records, guest, "dev-a")
    keep(store, records.get(guest.id))
    if how == "revoked":
        records.revoke(guest.id)
    elif how == "forgotten":
        records.forget(guest.id)
    else:
        records.update(guest.id, bots=("kumo",))
        if how == "removed and given back":
            records.update(guest.id, bots=("kumo", "laifu"),
                           grant_revision=records.get(guest.id).grant_revision)
            assert store.of(records.get(guest.id)) == []
    fire(loop, clock, "2026-12-26T17:00")
    assert not lane.sent and not relay.posts() and not notes.written
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM reminders").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM deliveries").fetchone() == (0,)


def test_revoke_and_leave_delete_them(loop, lane, records, relay, store, clock, notes, root):
    for name in ("Ayaka", "Kazuha"):
        guest = add_guest(records, f"dev-{name}", name=name)
        store.note_device(guest.id, f"dev-{name}", NY, shows=True)
        keep(store, records.get(guest.id))
    first, second = records.all()
    handlers.revoke(root, first.id, loop=loop)
    assert store.of(second) and store.zone_of(first.id) is None
    lane.deliver(peer(second.devices[0].id), protocol.LEAVE, {"req": "leave-0001"})
    loop.poll_once(wait=0)
    settle(loop)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT (SELECT COUNT(*) FROM reminders) + (SELECT COUNT(*) FROM devices)").fetchone() == (0,)


def test_a_reminder_deleted_while_its_chat_was_busy_is_never_sent(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    kept = keep(store, records.get(guest.id), repeat={"unit": "day", "interval": 1})
    real = notes.__call__

    def deleting(*args, **more):
        store.delete(records.get(guest.id), kept.id)
        return real(*args, **more)

    monkeypatch.setattr(reminders.cron_bot_chat, "write_note", deleting)
    own_chat(loop, guest)
    store.update(records.get(guest.id), kept.id, how="message")
    fire(loop, clock, "2026-12-26T17:00")
    assert not relay.posts() and not told(lane, "dev-a")


@pytest.mark.parametrize("do", ["pause", "delete"])
@pytest.mark.parametrize("repeat", [None, {"unit": "day", "interval": 1}])
def test_one_on_its_way_can_still_be_stopped(loop, lane, records, relay, store, clock, notes, do, repeat, monkeypatch):
    guest = add_guest(records, "dev-a")
    real = lane.send

    def send(to, kind, *args, **more):
        if kind == protocol.REMINDER:
            raise OSError("the mailbox is away")
        return real(to, kind, *args, **more)

    monkeypatch.setattr(lane, "send", send)
    _paired(records, guest, "dev-a")
    kept = keep(store, records.get(guest.id), repeat=repeat)
    relay.status = 503
    fire(loop, clock, "2026-12-26T17:00")
    tried = len(relay.posts())
    listed = ask(loop, lane, "dev-a")["data"]["reminders"]
    assert [r["id"] for r in listed] == [kept.id] and listed[0]["at"] >= at("2026-12-26T17:00", NY)
    assert ask(loop, lane, "dev-a", do=do, id=kept.id)["ok"] is True
    relay.status = None
    fire(loop, clock, "2026-12-26T17:10")
    assert len(relay.posts()) == tried
    assert len(store.of(records.get(guest.id))) == (do == "pause")


def test_the_list_read_as_one_arrives_no_longer_has_it(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    keep(store, records.get(guest.id))
    real, listed = lane.send, []

    def send(to, kind, *args, **more):
        if kind == protocol.REMINDER:
            listed.append(store.of(records.get(guest.id)))
        return real(to, kind, *args, **more)

    monkeypatch.setattr(lane, "send", send)
    store.note_device(guest.id, "dev-a", NY)
    fire(loop, clock, "2026-12-26T17:00")
    assert listed == [[]]


def test_new_words_replace_the_old_on_one_still_to_go(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    own_chat(loop, guest)
    monkeypatch.setattr(reminders, "NOTE_WAIT_S", 0.0)
    kept = keep(store, records.get(guest.id), how="message", repeat={"unit": "day", "interval": 1})
    notes.fail = True
    fire(loop, clock, "2026-12-26T17:00")
    store.update(records.get(guest.id), kept.id, text="Fetch the kids")
    notes.fail = False
    fire(loop, clock, "2026-12-26T17:02")
    (_, text), = notes.written.values()
    assert text.endswith("\nFetch the kids")


def test_one_already_going_out_refuses_new_words_and_says_so(loop, lane, records, relay, store, clock, notes, call, monkeypatch):
    """Its device was told and its message still waits: a change then would be confirmed and lost."""
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    own_chat(loop, guest)
    monkeypatch.setattr(reminders, "NOTE_WAIT_S", 0.0)
    kept = keep(store, records.get(guest.id), how="message")
    notes.fail = True
    fire(loop, clock, "2026-12-26T17:00")
    said = call(records.get(guest.id), action="update", id=kept.id, text="Fetch the kids")
    assert "going out right now" in said["error"] and "reminder" not in said
    # Another time is another reminder: that still works, and what was waiting goes.
    moved = store.update(records.get(guest.id), kept.id, start="2026-12-26T19:00", text="Fetch the kids")
    assert moved.next_at == at("2026-12-26T19:00", NY) and not moved.going
    notes.fail = False
    fire(loop, clock, "2026-12-26T17:02")
    assert not notes.written


@pytest.mark.parametrize("repeat", [None, {"unit": "day", "interval": 1}])
def test_new_words_after_its_message_is_written_never_split_the_two(loop, lane, records, store, clock, notes, call, monkeypatch, repeat):
    """Between its chat message and its notification: the two say the same, and no change is confirmed and lost."""
    guest = add_guest(records, "dev-a")
    own_chat(loop, guest)
    kept = keep(store, records.get(guest.id), how="message", repeat=repeat)
    real, said = store.going_out, []

    def reworded_first(delivery_id, sent):
        said.append(call(records.get(guest.id), action="update", id=kept.id, text="Fetch the kids"))
        return real(delivery_id, sent)

    monkeypatch.setattr(store, "going_out", reworded_first)
    fire(loop, clock, "2026-12-26T17:00")
    (_, written), = notes.written.values()
    assert written.endswith("\nPick up the kids") and [b["text"] for b in told(lane, "dev-a")] == ["Pick up the kids"]
    if repeat is None:
        assert "how it arrives" in said[0]["error"] and "reminder" not in said[0]
    else:
        assert [r.text for r in store.of(records.get(guest.id))] == ["Fetch the kids"]  # from the next time


def test_a_repeating_one_going_out_takes_new_words_from_the_next_time(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    _paired(records, guest, "dev-a")
    own_chat(loop, guest)
    monkeypatch.setattr(reminders, "NOTE_WAIT_S", 0.0)
    kept = keep(store, records.get(guest.id), how="message", repeat={"unit": "day", "interval": 1})
    notes.fail = True
    fire(loop, clock, "2026-12-26T17:00")
    store.update(records.get(guest.id), kept.id, text="Fetch the kids")
    notes.fail = False
    fire(loop, clock, "2026-12-26T17:02")
    fire(loop, clock, "2026-12-27T17:00")
    assert [text.split("\n")[-1] for _, text in notes.written.values()] == ["Pick up the kids", "Fetch the kids"]


def test_words_changed_while_its_chat_is_busy_are_the_ones_every_device_gets(loop, lane, records, relay, store, clock, notes, monkeypatch):
    guest = add_guest(records, "dev-a")
    own_chat(loop, guest)
    kept = keep(store, records.get(guest.id), how="message")
    real, tries = reminders.cron_bot_chat.write_note, []

    def busy_once(home, chat, text, key, **more):
        tries.append(text)
        if len(tries) == 1:
            store.update(records.get(guest.id), kept.id, text="Fetch the kids")
            return "busy"
        return real(home, chat, text, key, **more)

    monkeypatch.setattr(reminders.cron_bot_chat, "write_note", busy_once)
    fire(loop, clock, "2026-12-26T17:00")
    (_, text), = notes.written.values()
    assert text.endswith("\nFetch the kids") and [body["text"] for body in told(lane, "dev-a")] == ["Fetch the kids"]


def test_a_list_too_long_to_send_goes_without_the_bots_jobs(loop, lane, records, store, monkeypatch):
    guest = add_guest(records, "dev-a")
    kept = keep(store, records.get(guest.id))
    monkeypatch.setattr(reminders, "owner_jobs", lambda *_: [{"bot": "laifu", "name": "x" * 900, "at": 1, "paused": False}])
    monkeypatch.setattr(protocol, "DONE_PART_BYTES", 800)
    data = ask(loop, lane, "dev-a", do="pause", id=kept.id)["data"]
    assert [r["paused"] for r in data["reminders"]] == [True] and data["others"] == []


def test_a_request_sent_again_undoes_nothing(loop, lane, records, store):
    guest = add_guest(records, "dev-a")
    kept = keep(store, records.get(guest.id))
    ask(loop, lane, "dev-a", do="pause", id=kept.id, req="same-0001")
    ask(loop, lane, "dev-a", do="resume", id=kept.id)
    again = ask(loop, lane, "dev-a", do="pause", id=kept.id, req="same-0001")
    assert again["data"]["reminders"][0]["paused"] is False
    ask(loop, lane, "dev-a", do="delete", id=kept.id, req="same-0002")
    again = ask(loop, lane, "dev-a", do="delete", id=kept.id, req="same-0002")
    assert again["ok"] is True and again["data"]["reminders"] == []


def test_a_repeat_of_many_years_goes_on_after_a_pause(records, store, clock):
    guest = add_guest(records, "dev-a")
    kept = keep(store, records.get(guest.id), repeat={"unit": "year", "interval": 6})
    clock.now = at("2026-12-27T09:00", NY)
    store.claim_due()
    store.pause(records.get(guest.id), kept.id)
    assert store.resume(records.get(guest.id), kept.id).next_at == at("2032-12-26T17:00", NY)


def ask(loop, lane, device, *, req=None, **body):
    req = req or f"rem-{len(lane.sent):05d}"
    lane.deliver(peer(device), protocol.REMINDERS, {"req": req, **body})
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    return next(body for body in reversed(replies(lane, device)) if body["req"] == req)


def test_the_list_pauses_resumes_and_deletes_only_their_own(loop, lane, records, store, clock):
    guest, other = add_guest(records, "dev-a"), add_guest(records, "dev-b", name="Kazuha")
    mine = keep(store, records.get(guest.id))
    theirs = keep(store, records.get(other.id), text="Secret")
    listed = ask(loop, lane, "dev-a", zone=NY)["data"]
    assert [r["text"] for r in listed["reminders"]] == ["Pick up the kids"] and listed["others"] == []
    assert store.zone_of(guest.id) == NY and store.shows_on(guest.id) == {"dev-a"}
    for do in ("pause", "resume", "delete"):
        assert ask(loop, lane, "dev-a", do=do, id=theirs.id) | {"req": 0} == {"req": 0, "ok": False, "code": "gone"}
    paused = ask(loop, lane, "dev-a", do="pause", id=mine.id)["data"]["reminders"][0]
    assert paused["paused"] is True and paused["at"] is None
    clock.now = at("2026-12-26T18:00", NY)
    assert ask(loop, lane, "dev-a", do="resume", id=mine.id)["code"] == "past"
    assert ask(loop, lane, "dev-a", do="delete", id=mine.id)["data"]["reminders"] == []
    assert len(store.of(records.get(other.id))) == 1


def test_a_paused_reminder_stays_silent(loop, lane, records, relay, store, clock, notes):
    guest = add_guest(records, "dev-a")
    kept = keep(store, records.get(guest.id), repeat={"unit": "day", "interval": 1})
    store.pause(records.get(guest.id), kept.id)
    fire(loop, clock, "2026-12-29T17:00")
    assert not lane.sent and not notes.written
    assert store.resume(records.get(guest.id), kept.id).next_at == at("2026-12-30T17:00", NY)


def test_a_shared_guest_sees_the_bots_jobs_by_name_only(loop, lane, records, root):
    shared, private = add_guest(records, "dev-a"), add_guest(records, "dev-b", name="Mei", mode="private")
    home = root / "profiles" / "laifu" / "cron"
    home.mkdir(parents=True)
    job = {"id": "j1", "name": "Morning news", "prompt": "PROMPT", "deliver": "telegram:1", "enabled": True,
           "state": "scheduled", "next_run_at": "2026-12-27T08:00:00-05:00"}
    (home / "jobs.json").write_text(json.dumps({"jobs": [
        job, {**job, "name": "Off", "enabled": False, "state": "completed"},
        {**job, "name": "Held", "enabled": False, "state": "paused", "next_run_at": None}, {**job, "name": None}]}))
    others = ask(loop, lane, "dev-a")["data"]["others"]
    assert others == [{"bot": "laifu", "name": "Morning news", "at": at("2026-12-27T08:00", NY), "paused": False},
                      {"bot": "laifu", "name": "Held", "at": None, "paused": True}]
    assert ask(loop, lane, "dev-b")["data"]["others"] == []


def test_the_newest_device_says_where_the_guest_is(records, store, clock):
    guest = add_guest(records, "dev-a")
    store.note_device(guest.id, "dev-a", NY)
    clock.now += 10
    store.note_device(guest.id, "dev-b", "Europe/Paris")
    assert store.zone_of(guest.id) == "Europe/Paris"
    clock.now += 10
    store.note_device(guest.id, "dev-a", NY)
    assert store.zone_of(guest.id) == NY
    store.note_device(guest.id, "dev-a", "Nowhere/Land")
    assert store.zone_of(guest.id) == NY


# --- In the chat --------------------------------------------------------------------------


def _page(messages):
    return {"messages": messages, "more": False}


def test_a_reminder_reads_as_the_bots_words_and_typed_text_never_does(loop, records):
    guest = add_guest(records, "dev-a", name="Mei")
    note = chats.reminder_note("Mei", "Pick up the kids")
    chat = ledger_module.Chat("chat-1", "laifu", guest.id, "shared", 1)
    rows = [turns._message({"id": 1, "role": "user", "content": note, "timestamp": 5,
                            "display_kind": "internal_notification"}),
            turns._message({"id": 2, "role": "user", "content": note, "timestamp": 6})]
    shown = chats._with_authors(_page(rows), chat, {guest.id: "Mei"}, loop.ledger, "chat-1", {})["messages"]
    assert shown[0] == {"id": 1, "role": "assistant", "text": "Pick up the kids", "at": 5}
    assert shown[1]["role"] == "user" and shown[1]["author"] == "owner"
    # A compaction folded into its row takes the kind away and leaves the marks.
    folded = turns._message({"id": 3, "role": "user", "content": "\n" + note, "timestamp": 7,
                             "display_metadata": {turns.REMINDER_MARK: True}})
    shown, = chats._with_authors(_page([folded]), chat, {guest.id: "Mei"}, loop.ledger, "chat-1", {})["messages"]
    assert (shown["role"], shown["text"]) == ("assistant", "Pick up the kids")


# --- The bot's tool -------------------------------------------------------------------------


@pytest.fixture
def call(root, records, clock, monkeypatch):
    monkeypatch.setattr(rules, "guest_record", lambda home, guest_id: records.get(guest_id))

    def run(guest, chat="chat-1", **args):
        turn = ledger_module.Turn("turn-0001", guest.id, chat, "laifu", None, "running", 0, None, None, (), None, 1,
                                  None, {})
        return json.loads(tool.handle(args, turn=lambda: rules.GuestTurn(turn, private=guest.mode == "private"),
                                      home=root, clock=clock))
    return run


def test_the_bot_sets_lists_changes_and_deletes_one(records, store, call):
    guest = add_guest(records, "dev-a")
    store.note_device(guest.id, "dev-a", NY)
    made = call(guest, action="create", text="Pick up the kids", at="2026-12-26T17:00")
    assert made["reminder"]["next"] == "Sat 26 Dec 2026, 17:00" and made["now"] == "Sat 26 Dec 2026, 15:00"
    assert made["time_zone"] == NY and "time_zone_note" not in made
    changed = call(guest, action="update", id=made["reminder"]["id"], repeat="weekdays")
    assert changed["reminder"]["next"] == "Mon 28 Dec 2026, 17:00"
    assert changed["reminder"]["repeats"]["days"] == ["mon", "tue", "wed", "thu", "fri"]
    assert len(call(guest, action="list")["reminders"]) == 1
    assert call(guest, action="delete", id=made["reminder"]["id"])["deleted"] is True
    assert "error" in call(guest, action="pause", id=made["reminder"]["id"])


def test_in_minutes_and_a_zone_nobody_said(records, store, call, monkeypatch):
    monkeypatch.setattr(tool, "host_zone", lambda: "Europe/Paris")
    guest = add_guest(records, "dev-a")
    made = call(guest, action="create", text="Tea", in_minutes=20)
    assert made["reminder"]["next"] == "Sat 26 Dec 2026, 21:20" and "time_zone_note" in made


def test_an_update_changes_only_what_it_names(records, store, call):
    guest = add_guest(records, "dev-a")
    store.note_device(guest.id, "dev-a", NY)
    made = call(guest, action="create", text="Bins", at="2026-12-29T19:00", repeat="weekly", every=2, days=["tue", "fri"])
    which = made["reminder"]["id"]
    assert call(guest, action="update", id=which, every=3)["reminder"]["repeats"] == {
        "every": 3, "unit": "week", "days": ["tue", "fri"]}
    assert call(guest, action="update", id=which, days=["tue"])["reminder"]["repeats"] == {
        "every": 3, "unit": "week", "days": ["tue"]}
    moved = call(guest, action="update", id=which, at="2026-12-30T19:00")["reminder"]
    assert moved["next"] == "Wed 30 Dec 2026, 19:00" and moved["repeats"]["days"] == ["wed"]
    assert "repeats" not in call(guest, action="update", id=which, repeat="once")["reminder"]
    assert "error" in call(guest, action="update", id=which, every=2)


@pytest.mark.parametrize("now", [
    at("2027-03-14T07:00") - 600,  # ten minutes before the clocks go forward, 14 March 2027
    at("2027-11-07T06:00") + 600,  # in the second 1 o'clock hour of 7 November 2027
])
def test_in_minutes_counts_minutes_when_the_clocks_change(records, store, call, clock, now):
    guest = add_guest(records, "dev-a")
    store.note_device(guest.id, "dev-a", NY)
    clock.now = now
    call(guest, action="create", text="Tea", in_minutes=20)
    kept, = store.of(records.get(guest.id))
    assert kept.next_at == now + 1200
    clock.now = now + 1200
    store.claim_due()  # and still says so while it's on its way
    assert [reminders.row(r)["at"] for r in store.of(records.get(guest.id))] == [now + 1200]


def test_a_message_keeps_the_zone_it_was_written_in(records, store, call, clock):
    guest = add_guest(records, "dev-a")
    store.note_device(guest.id, "dev-a", NY)
    store.note_turn_zone("turn-0001", guest.id, NY)
    clock.now += 5
    store.note_device(guest.id, "dev-b", "Europe/Paris")
    store.note_turn_zone("turn-0001", guest.id, "Europe/Paris")  # sent again from there
    assert call(guest, action="list")["time_zone"] == NY


def test_the_bot_says_how_it_really_reaches_them(loop, records, store, call, monkeypatch):
    monkeypatch.setattr(reminders, "can_post", lambda: True)
    guest = add_guest(records, "dev-a")
    store.note_turn_zone("turn-0001", guest.id, NY)
    args = {"action": "create", "text": "Tea", "at": "2026-12-26T17:00"}
    assert call(guest, **args)["reaches_them"].startswith("Nothing on their side")
    assert "not this one" in call(guest, how="message", **args)["reaches_them"]
    own_chat(loop, guest)
    assert call(guest, **args)["reaches_them"].startswith("A message in this chat.")
    store.note_device(guest.id, "dev-a", NY, shows=True)
    said = call(guest, how="message", **args)["reaches_them"]
    assert said.startswith("In their Conduit app when it's open, and a message in this chat.")
    _paired(records, guest, "dev-a")
    assert call(records.get(guest.id), **args)["reaches_them"] == "A notification on their phone."


def test_a_removed_bots_reminders_dont_count(records, store):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    for _ in range(reminders.MAX_PER_GUEST):
        store.add(records.get(guest.id), "kumo", "chat-1", text="Tea", start="2026-12-27T17:00", zone=NY)
    records.update(guest.id, bots=("laifu",))
    assert keep(store, records.get(guest.id)).text == "Pick up the kids"


@pytest.mark.parametrize("args", [
    {"at": "2026-12-26T14:00"}, {"at": "tomorrow"}, {}, {"at": "2099-01-01T09:00"},
    {"at": "2026-12-26T17:00", "text": " "}, {"at": "2026-12-26T17:00", "repeat": "sometimes"},
    {"at": "2026-12-26T17:00", "how": "call"}, {"at": "2026-12-26T17:00", "repeat": "weekly", "days": ["noday"]},
    {"in_minutes": True}, {"at": "2026-12-26T17:00", "in_minutes": 20}, {"at": "2026-12-26T17:00", "every": 2}])
def test_what_cant_be_kept_is_said_and_nothing_kept(records, store, call, args):
    guest = add_guest(records, "dev-a")
    assert "error" in call(guest, **{"action": "create", "text": "Tea", **args})
    assert store.of(records.get(guest.id)) == []


def test_only_a_guests_turn_sets_one(root, records, store):
    add_guest(records, "dev-a")
    args = {"action": "create", "text": "Tea", "in_minutes": 5}
    for whose in (None, rules.UNKNOWN, rules.GONE, rules.PRIVATE_CHAT):
        assert "error" in json.loads(tool.handle(args, turn=lambda: whose, home=root))

    def broken():
        raise RuntimeError("no")

    assert "error" in json.loads(tool.handle(args, turn=broken, home=root))
    assert not store.path.exists()


def test_one_set_as_the_guest_is_revoked_isnt_kept(root, records, store, call, monkeypatch):
    guest = add_guest(records, "dev-a")
    real = tool.guest_reminders.Store.add

    def revoking(self, *args, **more):
        kept = real(self, *args, **more)
        records.revoke(guest.id)
        return kept

    monkeypatch.setattr(tool.guest_reminders.Store, "add", revoking)
    assert "error" in call(guest, action="create", text="Tea", in_minutes=5)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM reminders").fetchone() == (0,)


def test_it_is_offered_from_the_first_invite_on(root, records, monkeypatch):
    constants = sys.modules.get("hermes_constants") or pytest.skip("no Hermes stub")
    monkeypatch.setattr(constants, "get_hermes_home", lambda: root, raising=False)
    assert tool.available() is False
    records.invite("Mei", "shared", ("laifu",))
    assert tool.available() is True


def test_there_is_a_most(records, store, call):
    guest = add_guest(records, "dev-a")
    for _ in range(reminders.MAX_PER_GUEST):
        assert "reminder" in call(guest, action="create", text="Tea", in_minutes=5)
    assert "delete one" in call(guest, action="create", text="Tea", in_minutes=5)["error"]


def test_it_needs_no_commands_switch_and_a_scheduled_job_still_does():
    turn = rules.GuestTurn(None, private=False, commands=False)
    assert rules.tool_block(tool.TOOL_NAME, turn) is None and rules.commands_block(tool.TOOL_NAME, turn) is None
    assert tool.TOOL_NAME in rules.commands_block("cronjob_manage", turn)
    assert tool.TOOL_NAME not in rules.commands_block("terminal", turn)


def test_a_reminder_request_is_checked():
    parse = lambda **body: protocol.parse_request(protocol.REMINDERS, {"req": "rem-00001", **body})  # noqa: E731
    assert parse() == {"req": "rem-00001", "do": "list"}
    assert parse(zone="a b") == {"req": "rem-00001", "do": "list"}
    assert parse(do="pause", id="0" * 16, zone=NY)["zone"] == NY
    for bad in ({"do": "run"}, {"do": "pause"}, {"do": "delete", "id": "../x"}):
        with pytest.raises(Exception):
            parse(**bad)


def test_a_watch_is_never_told_of_a_reminder_its_iphone_is(loop, lane, records, relay, store, clock):
    guest = add_guest(records, "dev-a")
    invite, secret = records.invite("Ann", "shared", ("laifu",), guest_id=guest.id, parent="dev-a")
    records.join(invite.id, secret, records_module.Device("dev-w", "Apple Watch", 0, 0))
    for device in ("dev-a", "dev-w"):  # both have opened their list
        assert ask(loop, lane, device, zone=NY)["ok"]
    keep(store, records.get(guest.id))
    fire(loop, clock, "2026-12-26T17:00")
    assert [row["text"] for row in told(lane, "dev-a")] == ["Pick up the kids"]
    assert told(lane, "dev-w") == []
