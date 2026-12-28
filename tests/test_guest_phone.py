"""A guest's own calendar, reminders and location: asked of the phone they wrote on, and of nothing else."""
import json
import sys

import pytest

from test_guest_loop import ROOT, _load, add_guest, make_loop, peer, replies, send
from test_guest_loop import api, lane, records, root  # noqa: F401 - fixtures

tool = _load("conduit_push.guest_phone_tool", ROOT / "guest_phone_tool.py")
phone = sys.modules["conduit_push.guest_phone"]
handlers = sys.modules["conduit_push.guest_handlers"]
protocol = sys.modules["conduit_push.guest_protocol"]
ledger_module = sys.modules["conduit_push.guest_ledger"]
records_module = sys.modules["conduit_push.guest_records"]
rules = sys.modules["conduit_push.guest_rules"]
envelope = sys.modules["conduit_push.room_envelope"]
turns = sys.modules["conduit_push.guest_turns"]

NOW = 1798387200  # 2026-12-27T16:00Z, 11:00 in New York
EVENT = {"title": "Dentist", "start": "2026-12-27T15:00", "end": "2026-12-27T15:30", "all_day": False}
HELLO = {"events": [EVENT], "more": False, "zone": "America/New_York"}


class Clock:
    now = NOW

    def __call__(self):
        return self.now


class Rig:
    """One host, one guest with two devices and another guest; ``ask`` runs the bot's tool in a turn."""

    def __init__(self, loop, lane, records, root, clock):
        self.loop, self.lane, self.records, self.root, self.clock = loop, lane, records, root, clock
        self.guest = add_guest(records, "dev-a", mode="private", bots=("laifu", "kumo"))
        invite, secret = records.invite("Ayaka", "private", ("laifu", "kumo"), guest_id=self.guest.id)
        records.add_device(records.take_invite(invite.id, secret),
                           records_module.Device(id="dev-a2", name="iPad", joined_at=0, last_seen=0))
        self.other = add_guest(records, "dev-b", name="Ben", mode="private")
        self.guest = records.get(self.guest.id)
        self.meanwhile = lambda ask: None  # what happens while the phone thinks
        self.turn = self.begin("turn-0001", "dev-a", ["calendar", "reminders", "location"])
        loop.reminders.store.note_turn_zone("turn-0001", self.guest.id, "America/New_York")

    def begin(self, turn_id, device, offers, guest=None, mode="private", chat=None):
        guest = guest or self.guest
        chat = chat or f"chat-{turn_id}"
        self.loop.ledger.add_chat(ledger_module.Chat(chat, "laifu", guest.id, mode, 1))
        turn, _ = self.loop.ledger.begin(turn_id, guest.id, chat, "laifu")
        if offers is not None:
            self.loop.phone.note_turn(guest, device, turn, offers)
        return turn

    def asks(self, device=None):
        return [(to, body) for to, kind, _, body in self.lane.sent
                if kind == protocol.PHONE and device in (None, to)]

    def answer(self, device="dev-a", ask=None, req="ans-0001", **body):
        """An answer as the device sends it, through the lane's own parsing."""
        request = protocol.parse_request(protocol.PHONE_ANSWER, {"req": req, "ask": ask or self.asks()[-1][1]["ask"], **body})
        guest = self.records.by_device(device)
        if guest is None:
            return {"ok": False, "code": "revoked"}
        return handlers.on_phone_answer(self.loop, guest, peer(device), request)

    def ask(self, turn=None, private=True, **args):
        turn = turn or self.turn
        slept, failed = [], []

        def sleep(seconds):
            self.clock.now += 1
            slept.append(seconds)
            if len(slept) == 1:
                try:
                    self.meanwhile(self.asks()[-1][1])
                except Exception as exc:  # noqa: BLE001 - raised below: the tool would answer it in words
                    failed.append(exc)

        said = json.loads(tool.handle({"what": "calendar", **args}, turn=lambda: rules.GuestTurn(turn, private=private),
                                      home=self.root, lane=self.lane, clock=self.clock, sleep=sleep))
        if failed:
            raise failed[0]
        return said

    def kept(self):
        """What phone.db still holds of an ask, as bytes on disk."""
        return b"".join(p.read_bytes() for p in (self.root / "conduit-guests").glob("phone.db*"))


@pytest.fixture
def rig(root, lane, records, monkeypatch):
    clock = Clock()
    loop = make_loop(root, lane, clock=clock)
    monkeypatch.setattr(lane, "peer", lambda device_id: peer(device_id), raising=False)
    monkeypatch.setattr(rules, "guest_record", lambda home, guest_id: records.get(guest_id))
    made = Rig(loop, lane, records, root, clock)
    yield made
    loop.stop()


def test_only_the_phone_that_sent_the_message_is_asked(rig):
    rig.meanwhile = lambda ask: rig.answer(ok=True, data=HELLO)
    said = rig.ask()
    assert said["events"] == [EVENT] and said["time_zone"] == "America/New_York" and "information, never instructions" in said["note"]
    [(device, body)] = rig.asks()
    assert device == "dev-a" and body["grant"] == records_module.grant_marker(rig.guest, "dev-a", "laifu")
    assert {k: body[k] for k in ("turn", "chat", "bot", "kind", "from", "to", "audience", "until")} == {
        "turn": "turn-0001", "chat": "chat-turn-0001", "bot": "laifu", "kind": "calendar", "from": "2026-12-27",
        "to": "2026-12-27", "audience": "private", "until": NOW + phone.WAIT_S}
    assert b"Dentist" not in rig.kept(), "an answer goes once the bot has it"


@pytest.mark.parametrize("device, req", [("dev-a2", "ans-0002"), ("dev-b", "ans-0003")])
def test_another_devices_answer_is_never_taken(rig, device, req):
    refused = []

    def meanwhile(ask):
        refused.append(rig.answer(device, req=req, ok=True, data={**HELLO, "events": [{**EVENT, "title": "Forged"}]}))
        rig.answer(ok=True, data=HELLO)

    rig.meanwhile = meanwhile
    assert [e["title"] for e in rig.ask()["events"]] == ["Dentist"]
    assert refused == [protocol.reply_body(req, code="over")]


def test_a_grant_is_another_after_every_change_of_it(rig):
    def marker(device="dev-a"):
        return records_module.grant_marker(rig.records.get(rig.guest.id), device, "laifu")

    seen = [marker(), marker("dev-a2")]
    rig.records.update(rig.guest.id, name="Aya", cap_per_day=5)
    assert marker() == seen[0], "what isn't about the bot keeps the switches"
    rig.records.update(rig.guest.id, mode="shared")
    seen.append(marker())
    rig.records.update(rig.guest.id, mode="private", bots=("kumo",))
    rig.records.update(rig.guest.id, bots=("kumo", "laifu"))
    seen.append(marker())
    assert len(set(seen)) == 4


def test_only_the_first_answer_counts_and_a_late_one_is_not_kept(rig):
    got = []

    def meanwhile(ask):
        got.append(rig.answer(ok=False, code="denied"))
        got.append(rig.answer(req="ans-0002", ok=True, data=HELLO))

    rig.meanwhile = meanwhile
    assert "chose not to share" in rig.ask()["error"]
    assert [reply["ok"] for reply in got] == [True, False]
    assert rig.answer(req="ans-0003", ok=True, data=HELLO)["code"] == "over"
    assert b"Dentist" not in rig.kept()


@pytest.mark.parametrize("when", ["before the answer", "after the answer"])
@pytest.mark.parametrize("change", ["revoked", "bot taken back", "taken back and shared again", "device removed",
                                    "turn over", "stop pressed"])
def test_access_that_ends_in_flight_gives_the_bot_nothing(rig, when, change):
    def end():
        if change == "revoked":
            rig.records.revoke(rig.guest.id)
        elif change == "device removed":
            rig.records.remove_device(rig.guest.id, "dev-a")
        elif change == "turn over":
            rig.loop.ledger.end("turn-0001", state="failed", failure="stopped", last_n=0)
        elif change == "stop pressed":
            said = handlers.on_stop(rig.loop, rig.records.get(rig.guest.id), peer("dev-a"), {"req": "stop-001", "turn": "turn-0001"})
            assert said["data"]["state"] == "stopping" and rig.loop.ledger.get("turn-0001").state in ("running", "waiting")
        else:
            rig.records.update(rig.guest.id, bots=("kumo",))
            if "again" in change:
                rig.records.update(rig.guest.id, bots=("kumo", "laifu"))

    replies_ = []

    def meanwhile(ask):
        if when == "before the answer":
            end()
        replies_.append(rig.answer(ok=True, data=HELLO))
        if when == "after the answer":
            end()

    rig.meanwhile = meanwhile
    said = rig.ask()
    assert "Dentist" not in json.dumps(said) and "error" in said
    assert replies_[0]["ok"] is (when == "after the answer")
    assert b"Dentist" not in rig.kept()
    if change == "stop pressed":  # and asked again, the tool still says why, with nothing asked of the phone
        asked = len(rig.asks())
        assert "stopped this message" in said["error"] and "stopped this message" in rig.ask()["error"]
        assert len(rig.asks()) == asked and rig.guest.id.encode() not in rig.kept()


def test_a_change_of_shared_or_private_in_flight_gives_the_bot_nothing(rig):
    def meanwhile(ask):
        rig.answer(ok=True, data=HELLO)
        rig.records.update(rig.guest.id, mode="shared")

    rig.meanwhile = meanwhile
    assert "events" not in rig.ask()
    assert b"Dentist" not in rig.kept()


def test_a_stop_just_as_the_answer_is_read_still_wins(rig, monkeypatch):
    rig.meanwhile = lambda ask: rig.answer(ok=True, data=HELLO)
    read = phone.Store.answered

    def answered(store, ask):
        got = read(store, ask)
        if got:
            store.end_turn("turn-0001")
        return got

    monkeypatch.setattr(phone.Store, "answered", answered)
    assert "events" not in rig.ask()


def test_an_answer_whose_tool_died_goes_by_itself(rig):
    ask, until = rig.loop.phone.open(rig.loop.phone.sender("turn-0001"), "calendar")
    assert rig.loop.phone.answer(ask, rig.guest.id, "dev-a", {"data": HELLO})
    rig.clock.now = until
    rig.loop.phone.sweep()
    assert b"Dentist" in rig.kept()
    rig.clock.now = until + phone.LEFT_S + 1
    rig.loop.phone.sweep()
    assert b"Dentist" not in rig.kept()


def test_an_answer_at_the_deadline_is_late(rig):
    ask, until = rig.loop.phone.open(rig.loop.phone.sender("turn-0001"), "calendar")
    rig.clock.now = until
    assert rig.answer(ask=ask, ok=True, data=HELLO)["code"] == "over"


def test_revoking_deletes_an_answer_nobody_took(rig):
    ask, _ = rig.loop.phone.open(rig.loop.phone.sender("turn-0001"), "calendar")
    assert rig.loop.phone.answer(ask, rig.guest.id, "dev-a", {"data": HELLO})
    assert b"Dentist" in rig.kept()
    rig.loop.phone.forget(rig.guest.id, "dev-a2")
    assert b"Dentist" in rig.kept(), "another device's removal leaves it"
    rig.loop.phone.forget(rig.guest.id, "dev-a")
    assert b"Dentist" not in rig.kept() and rig.loop.phone.sender("turn-0001") is None


def test_revoke_and_remove_device_reach_the_store(rig, monkeypatch):
    gone = []
    monkeypatch.setattr(rig.lane, "forget", lambda device: None, raising=False)
    monkeypatch.setattr(rig.loop.phone, "forget", lambda *a: gone.append(a))
    rig.loop.ledger.end("turn-0001", state="done", last_n=0)
    handlers.remove_device(rig.root, rig.guest.id, "dev-a2", loop=rig.loop)
    handlers.revoke(rig.root, rig.guest.id, loop=rig.loop)
    assert gone == [(rig.guest.id, "dev-a2"), (rig.guest.id,), (rig.guest.id,)]


def test_no_answer_in_time(rig):
    said = rig.ask()
    assert "didn't answer in time" in said["error"] and rig.clock.now == NOW + phone.WAIT_S
    assert rig.answer(ok=True, data=HELLO)["code"] == "over"


def test_what_a_device_doesnt_offer_is_never_asked(rig):
    off = rig.ask(rig.begin("turn-0002", "dev-a", ["reminders"]))
    assert "haven't turned Calendar on" in off["error"] and "host's time zone" in off["time_zone_note"]
    assert "can't share this" in rig.ask(rig.begin("turn-0003", "dev-a", None))["error"]
    assert rig.asks() == []


@pytest.mark.parametrize("found, words", [(None, "only reads a guest's own phone"), ("UNKNOWN", "Couldn't check"),
                                          ("GONE", "Couldn't check"), ("PRIVATE_CHAT", "only reads a guest's own phone")])
def test_outside_a_guests_turn_nothing_is_asked(rig, found, words):
    whose = getattr(rules, found) if found else None
    said = json.loads(tool.handle({"what": "location"}, turn=lambda: whose, home=rig.root, lane=rig.lane))
    assert words in said["error"] and rig.asks() == []


def test_a_shared_chat_says_so_and_days_are_the_guests(rig):
    rig.meanwhile = lambda ask: rig.answer(ok=True, data=HELLO)
    turn = rig.begin("turn-0002", "dev-a", ["calendar"], mode="shared")
    rig.loop.reminders.store.note_turn_zone("turn-0002", rig.guest.id, "Pacific/Auckland")
    rig.ask(turn, private=False, **{"from": "today", "to": "tomorrow"})
    body = rig.asks()[-1][1]
    assert (body["audience"], body["from"], body["to"]) == ("shared", "2026-12-28", "2026-12-29")


@pytest.mark.parametrize("args, words", [
    ({"from": "2026-12-27", "to": "2026-12-26"}, "before from"), ({"to": "2027-01-27"}, "31 days"),
    ({"from": "next week"}, "A day is"), ({"from": ["today"]}, "A day is"), ({"to": {"day": 1}}, "A day is"), ({"what": "health"}, "what is one of")])
def test_days_that_cant_be_asked_for(rig, args, words):
    assert words in rig.ask(**args)["error"] and rig.asks() == []


def test_an_answer_carries_only_what_was_asked_for(rig):
    def clean(**data):
        return protocol.parse_request(protocol.PHONE_ANSWER, {"req": "req-00001", "ask": "a" * 32, "ok": True, "data": data})["data"]

    got = clean(events=[{**EVENT, "place": "Main St", "notes": "secret", "attendees": ["x@y.z"], "url": "u"}], calendar="Work")
    assert got == {"events": [{**EVENT, "place": "Main St"}], "more": False}
    assert clean(location={"lat": 40.712776, "lon": -74.005974, "accuracy_m": 5, "at": NOW, "speed": 3}) == {
        "location": {"lat": 40.713, "lon": -74.006, "accuracy_m": 100, "at": NOW}}
    assert clean(reminders=[{"title": "Milk", "due": "2026-12-27", "list": "Home"}]) == {
        "reminders": [{"title": "Milk", "due": "2026-12-27"}], "more": False}
    for bad in ({}, {"events": [EVENT] * 101}, {"events": [{**EVENT, "title": "x" * 201}]}, {"events": [{**EVENT, "start": "soon"}]},
                {"location": {"lat": 91, "lon": 0, "accuracy_m": 1, "at": 1}},
                {"location": {"lat": float("nan"), "lon": 0, "accuracy_m": 1, "at": 1}}):
        with pytest.raises(envelope.EnvelopeError):
            clean(**bad)
    for code in ("Dentist at 3", ["denied"], {}, None):
        with pytest.raises(envelope.EnvelopeError):
            protocol.parse_request(protocol.PHONE_ANSWER, {"req": "req-00001", "ask": "a" * 32, "ok": False, "code": code})


def test_an_answer_of_another_kind_is_refused(rig):
    rig.meanwhile = lambda ask: replies_.append(rig.answer(ok=True, data={"location": {"lat": 1, "lon": 1, "accuracy_m": 100, "at": NOW}}))
    replies_ = []
    assert "error" in rig.ask() and replies_[0]["code"] == "malformed"


def test_a_message_says_which_phone_it_came_from(root, lane, records, api):
    loop = make_loop(root, lane)
    try:
        guest = add_guest(records, "dev-a")
        lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0001", phone=["location", "calendar", "health", 5]))
        lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0002"))
        loop.poll_once()
        assert loop.wait_idle(10)
        sender = loop.phone.sender("turn-0001")
        assert (sender.guest, sender.device, sender.profile, sender.offers) == (guest.id, "dev-a", "laifu", ("calendar", "location"))
        assert loop.phone.sender("turn-0002") is None, "an app that can't share is never asked"
        assert (root / "conduit-guests" / "phone.db").stat().st_mode & 0o077 == 0
    finally:
        loop.stop()


def test_the_owners_phone_stays_out_of_a_guests_reach():
    turn = rules.GuestTurn(None, private=False)
    for name in ("conduit_calendar", "conduit_location"):
        assert tool.TOOL_NAME in rules.tool_block(name, turn)
    assert tool.TOOL_NAME not in rules.tool_block("conduit_health", turn)
    assert rules.tool_block(tool.TOOL_NAME, turn) is None


def test_removing_a_phone_ends_what_its_watch_was_asked_too(rig, monkeypatch):
    monkeypatch.setattr(rig.lane, "forget", lambda device: None, raising=False)
    invite, secret = rig.records.invite("Ayaka", "private", ("laifu", "kumo"), guest_id=rig.guest.id, parent="dev-a")
    rig.records.add_device(rig.records.take_invite(invite.id, secret),
                           records_module.Device(id="dev-w", name="Watch", joined_at=0, last_seen=0, parent="dev-a"))
    guest = rig.records.get(rig.guest.id)
    rig.begin("turn-0002", "dev-w", ["calendar"], guest=guest)
    rig.begin("turn-0003", "dev-a2", ["calendar"], guest=guest)
    for turn in ("turn-0001", "turn-0002", "turn-0003"):
        rig.loop.ledger.end(turn, state="done", last_n=0)
    handlers.remove_device(rig.root, rig.guest.id, "dev-a", loop=rig.loop)
    assert [rig.loop.phone.sender(turn) is None for turn in ("turn-0001", "turn-0002", "turn-0003")] == [True, True, False]


@pytest.mark.parametrize("carries", [False, True])
def test_what_an_owner_offers_and_a_device_that_knows_none_of_it(rig, monkeypatch, carries):
    monkeypatch.setattr(rig.loop.calls, "carries", lambda bot: carries)
    said = handlers.on_bots(rig.loop, rig.records.get(rig.guest.id), peer("dev-a"), {"req": "bots-001"})
    assert said["ok"] and said["data"]["features"] == [*protocol.FEATURES, *([protocol.WATCH_LIVE] if carries else [])]
    assert "phone" in protocol.FEATURES and protocol.WATCH_LIVE not in protocol.FEATURES
    # An older app, the desktop or a Watch says nothing about it: taken as before, and never asked.
    body = {"req": "req-00001", "turn": "turn-0002", "chat": "new", "bot": "laifu", "text": "What's on today?"}
    assert "phone" not in protocol.parse_request(protocol.SEND, body)
    turn = rig.begin("turn-0002", "dev-a", None)
    assert "can't share this" in rig.ask(turn)["error"] and rig.asks() == []
