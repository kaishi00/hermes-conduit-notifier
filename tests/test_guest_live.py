"""Guests' Live calls (guest access, stage 4B) with a stand-in OpenAI: who may
start one, what the voice is told, everything that ends one, and what goes to
OpenAI and to the guest."""
import json
import queue
import threading
import time

import pytest

import test_guest_loop as base
from test_guest_loop import (WAIT, FakeLane, Waits, add_guest, api, approval_frame, lane, make_loop, peer,  # noqa: F401
                             records, replies, reply_frames, root, send, settle)
from test_api_guests import api as plugin_api

protocol, ledger_module = base.protocol, base.ledger_module
live = base.loop_module.guest_live
OFFER = "v=0\r\no=guest"
CALL = "call-0001"


class FakeSession:
    def __init__(self, session_id="live_sess_1", answer="v=0\r\no=openai"):
        self.id, self.answer = session_id, answer
        self.origin = ("https://api.openai.com/v1", "key-then")
        self.confirms = True
        self.events = queue.Queue()
        self.sent, self.closed, self.dropped = [], False, False
        self.seconds = 90

    def recv(self, timeout):
        if self.dropped:
            raise live.Closed("gone")
        try:
            return self.events.get(timeout=min(timeout, 0.02))
        except queue.Empty:
            return None

    def send(self, event):
        if self.dropped:
            raise live.Closed("gone")
        self.sent.append(event)
        if event["type"] == "session.close" and self.confirms:
            self.events.put({"type": "session.closed", "reason": "close_requested", "usage": {"seconds": self.seconds}})

    def close(self):
        self.closed = True

    def said(self):
        return [event for event in self.sent if event["type"].endswith(".append")]


class FakeProvider:
    def __init__(self):
        self.on, self.sessions, self.opened, self.reopened = True, [], [], []
        self.before_answer = lambda: None
        self.fail = None
        self.can_reopen = True
        self.origins, self.reopen_error = [], None

    def ready(self, bot):
        return self.on and bot == "laifu"

    def allowed(self, bot):
        return self.on

    def open(self, bot, offer, instructions, person, on_session):
        self.opened.append((bot, offer, instructions, person))
        if self.fail:
            raise live.LiveError(self.fail)
        if callable(offer):
            offer = offer()
            self.opened[-1] = (bot, offer, instructions, person)
        session = FakeSession(f"live_sess_{len(self.opened)}")
        self.sessions.append(session)
        on_session(session.id, session.origin)
        self.before_answer()
        return session

    def reopen(self, bot, session_id, origin):
        self.reopened.append((bot, session_id))
        self.origins.append(origin)
        if self.reopen_error:
            raise self.reopen_error
        if not self.can_reopen:
            raise OSError("no such call")
        session = FakeSession(session_id)
        self.sessions.append(session)
        return session


@pytest.fixture
def openai(monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(live, "provider", fake)
    monkeypatch.setattr(live, "CHECK_S", 0.05)
    monkeypatch.setattr(live, "BILLING_CHECK_S", 0.05)
    monkeypatch.setattr(live, "REATTACH_S", 0.2)
    monkeypatch.setattr(live, "CLOSE_WAIT_S", 0.3)
    monkeypatch.setattr(live, "RECOVER_S", 0.05)
    return fake


@pytest.fixture
def loop(root, lane, openai):  # noqa: F811
    made = make_loop(root, lane)
    yield made
    made.stop()
    assert made.calls.wait_idle(5)


def until(check, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def deliver(loop, lane, device, kind, body):  # noqa: F811
    lane.deliver(device, kind, body)
    assert loop.poll_once(wait=0) == 1


def answer(lane, device, req):  # noqa: F811
    assert until(lambda: any(body["req"] == req for body in replies(lane, device))), f"{req} wasn't answered"
    return next(body for body in replies(lane, device) if body["req"] == req)


def marker_of(loop, lane, device, req="roster-01"):  # noqa: F811
    deliver(loop, lane, device, protocol.BOTS, {"req": req, "classic_bot": "laifu"})
    return answer(lane, device, req)["data"]["classic"]


def begin(loop, lane, records, device_id="dev-a", call=CALL, **guest):  # noqa: F811
    made = add_guest(records, device_id, **guest)
    device = peer(device_id)
    marker = marker_of(loop, lane, device, f"roster-{call}")
    deliver(loop, lane, device, protocol.LIVE,
            {"req": f"start-{call}", "call": call, "bot": "laifu", "classic": marker, "sdp": OFFER})
    return made, device, marker, answer(lane, device, f"start-{call}")


def live_turn(turn, marker, call=CALL, delegation="item_1", **more):
    return send(turn, classic=marker, call=call, delegation=delegation, **more)


def ended(root, call=CALL):  # noqa: F811
    row = ledger_module.Ledger(root).call(call)
    return row if row is not None and row["ended_at"] is not None else None


@pytest.mark.parametrize("mode", ["private", "shared"])
def test_a_call_runs_what_is_handed_over_as_the_guests_own_turn(loop, lane, api, records, root, openai, mode):  # noqa: F811
    api.stream = lambda session_id, body: reply_frames("Dinner is at seven.")
    guest, device, marker, started = begin(loop, lane, records, mode=mode)
    assert started["data"] == {"call": CALL, "sdp": "v=0\r\no=openai"}
    session = openai.sessions[0]
    session.events.put({"type": "session.delegation.created", "delegation": {"id": "item_1", "target": "client"}})
    assert until(lambda: session.events.empty())
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker, text="When is dinner?"))
    settle(loop)
    turn = ledger_module.Ledger(root).get("turn-0001")
    assert turn.state == "done" and turn.guest_id == guest.id
    assert ledger_module.Ledger(root).chat(turn.chat_id).mode == mode
    assert until(lambda: session.said())
    assert session.said() == [{"type": "session.commentary.append", "delegation_id": "item_1",
                               "content": "Dinner is at seven."}]
    # The same handover again runs nothing more and is read out once.
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker, req="again-0001", text="When is dinner?"))
    settle(loop)
    assert len(api.streams()) == 1 and len(session.said()) == 1

    deliver(loop, lane, device, protocol.LIVE_END, {"req": "end-0001", "call": CALL})
    assert until(lambda: ended(root))
    assert session.closed and session.sent[-1] == {"type": "session.close"}
    assert ended(root)["reason"] == "hung_up" and ended(root)["seconds"] == 90
    assert ledger_module.Ledger(root).usage_today(guest.id)["call_seconds"] == 90
    assert ledger_module.Ledger(root).usage_today(guest.id)["call_cost_usd"] == 0.08
    assert not lane.to(device, protocol.LIVE_OVER), "the guest hung up: there's nothing to tell them"


def test_what_the_guest_and_the_voice_are_given(loop, lane, records, openai):  # noqa: F811
    guest, device, _, started = begin(loop, lane, records, bots=("laifu", "kumo"))
    bots = {bot["id"]: bot for bot in replies(lane, device)[0]["data"]["bots"]}
    assert bots["laifu"]["live"] is True and "live" not in bots["kumo"]
    assert set(started["data"]) == {"call", "sdp"}, "no key, pass or session id reaches the guest"
    _, offer, instructions, person = openai.opened[0]
    assert offer == OFFER and "Ayaka" in instructions and "a spoken yes doesn't count" in instructions
    assert guest.id not in person and len(person) == 64


def _taken_away(loop, records, guest, openai):  # noqa: F811
    records.update(guest.id, bots=("kumo",))


def _mode(loop, records, guest, openai):  # noqa: F811
    records.update(guest.id, mode="private")


def _revoked(loop, records, guest, openai):  # noqa: F811
    records.revoke(guest.id)  # as another process does it: only the record says so


def _device(loop, records, guest, openai):  # noqa: F811
    records.remove_device(guest.id, "dev-a")


def _billing(loop, records, guest, openai):  # noqa: F811
    openai.on = False


@pytest.mark.parametrize("change, reason", [(_taken_away, "access_changed"), (_mode, "access_changed"),
                                            (_revoked, "revoked"), (_device, "revoked"), (_billing, "live_off")])
def test_a_change_of_access_ends_the_call_and_runs_nothing_after(loop, lane, api, records, root, openai, change, reason):  # noqa: F811
    guest, device, marker, _ = begin(loop, lane, records, bots=("laifu", "kumo"))
    began = time.monotonic()
    change(loop, records, guest, openai)
    assert until(lambda: ended(root), 2) and time.monotonic() - began < 2
    assert ended(root)["reason"] == reason
    session = openai.sessions[0]
    assert session.closed and {"type": "session.close"} in session.sent
    assert until(lambda: lane.to(device, protocol.LIVE_OVER))
    assert lane.to(device, protocol.LIVE_OVER)[0][3] == {"call": CALL, "reason": reason}
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0009", marker))
    settle(loop)
    assert api.streams() == [] and ledger_module.Ledger(root).get("turn-0009") is None


def test_a_regrant_never_revives_a_call(loop, lane, api, records, root, openai):  # noqa: F811
    guest, device, marker, _ = begin(loop, lane, records, bots=("laifu", "kumo"))
    removed = records.update(guest.id, bots=("kumo",))
    records.update(guest.id, bots=guest.bots, grant_revision=removed.grant_revision)
    assert until(lambda: ended(root))
    deliver(loop, lane, device, protocol.LIVE, {"req": "start-0002", "call": "call-0002", "bot": "laifu",
                                                "classic": marker, "sdp": OFFER})
    assert answer(lane, device, "start-0002")["code"] == "not_yours" and len(openai.opened) == 1


def test_revoked_while_openai_answers_gives_no_call(loop, lane, records, root, openai):  # noqa: F811
    guest = add_guest(records, "dev-a")
    device = peer("dev-a")
    marker = marker_of(loop, lane, device)
    openai.before_answer = lambda: records.revoke(guest.id)
    deliver(loop, lane, device, protocol.LIVE, {"req": "start-0001", "call": CALL, "bot": "laifu",
                                                "classic": marker, "sdp": OFFER})
    refusal = answer(lane, device, "start-0001")
    assert refusal == {"req": "start-0001", "ok": False, "code": "not_yours"}
    assert openai.sessions[0].closed and {"type": "session.close"} in openai.sessions[0].sent
    assert ended(root)["reason"] == "revoked"


def test_revoke_stops_the_running_turn_and_the_call(loop, lane, api, records, root, openai, monkeypatch):  # noqa: F811
    api.stream = lambda session_id, body: Waits(api, [*reply_frames()[:1], WAIT, *reply_frames()[1:]])
    guest, device, marker, _ = begin(loop, lane, records)
    monkeypatch.setattr(lane, "forget", lambda device_id: None, raising=False)
    monkeypatch.setattr(lane, "peer", lambda device_id: device, raising=False)
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    assert until(lambda: api.streams())
    base.handlers.revoke(root, guest.id, loop=loop)
    settle(loop)
    session = openai.sessions[0]
    assert session.closed and session.said() == [], "nothing of the turn is read out once access is gone"
    assert any(request["path"].endswith("/stop") for request in api.requests)


def test_only_its_own_device_keeps_or_ends_a_call(loop, lane, records, root, openai, monkeypatch):  # noqa: F811
    _, device, marker, _ = begin(loop, lane, records)
    add_guest(records, "dev-b", name="Itto")
    other = peer("dev-b")
    deliver(loop, lane, other, protocol.LIVE_ON, {"req": "beat-other", "call": CALL})
    assert answer(lane, other, "beat-other")["code"] == "call_ended"
    deliver(loop, lane, other, protocol.LIVE_END, {"req": "end-other", "call": CALL})
    other_marker = marker_of(loop, lane, other, "roster-other")
    deliver(loop, lane, other, protocol.LIVE_TURN, live_turn("turn-0005", other_marker))
    assert answer(lane, other, "q-turn-0005")["code"] == "call_ended"
    deliver(loop, lane, device, protocol.LIVE_ON, {"req": "beat-own-1", "call": CALL})
    assert answer(lane, device, "beat-own-1")["ok"] and ended(root) is None
    monkeypatch.setattr(live, "LEASE_S", 0.1)
    assert until(lambda: ended(root)) and ended(root)["reason"] == "guest_gone"


def test_a_guests_other_device_cannot_use_the_call(loop, lane, records, root, openai):  # noqa: F811
    guest, device, _, _ = begin(loop, lane, records)
    invite, secret = records.invite(guest.name, guest.mode, guest.bots, guest_id=guest.id)
    records.join(invite.id, secret, base.records_module.Device(id="dev-c", name="iPad", joined_at=0, last_seen=0))
    other = peer("dev-c")
    deliver(loop, lane, other, protocol.LIVE_ON, {"req": "beat-ipad", "call": CALL})
    assert answer(lane, other, "beat-ipad")["code"] == "call_ended"
    deliver(loop, lane, other, protocol.LIVE_END, {"req": "end-ipad1", "call": CALL})
    marker = marker_of(loop, lane, other, "roster-ipad")
    deliver(loop, lane, other, protocol.LIVE_TURN, live_turn("turn-0006", marker))
    assert answer(lane, other, "q-turn-0006")["code"] == "call_ended"
    time.sleep(0.2)
    assert ended(root) is None


def test_a_reply_during_standby_waits_until_someone_speaks(loop, lane, api, records, openai):  # noqa: F811
    _, device, marker, _ = begin(loop, lane, records)
    session = openai.sessions[0]
    session.events.put({"type": "session.paused"})
    assert until(lambda: session.events.empty())
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    time.sleep(0.2)
    assert session.said() == []
    session.events.put({"type": "session.resumed"})
    assert until(lambda: [event["content"] for event in session.said()] == ["Hello there."])


def test_a_handover_that_never_became_a_turn_is_owned_up_to(loop, lane, records, openai, monkeypatch):  # noqa: F811
    monkeypatch.setattr(live, "HANDOVER_S", 0.1)
    begin(loop, lane, records)
    session = openai.sessions[0]
    event = {"type": "session.delegation.created", "delegation": {"id": "item_1", "target": "client"}}
    session.events.put(event)
    session.events.put(event)
    assert until(lambda: session.said())
    time.sleep(0.2)
    assert len(session.said()) == 1 and session.said()[0]["delegation_id"] == "item_1"
    assert "couldn't start" in session.said()[0]["content"]


def test_a_request_that_arrives_late_is_said_to_be_running(loop, lane, api, records, openai, monkeypatch):  # noqa: F811
    monkeypatch.setattr(live, "HANDOVER_S", 0.1)
    _, device, marker, _ = begin(loop, lane, records)
    session = openai.sessions[0]
    session.events.put({"type": "session.delegation.created", "delegation": {"id": "item_1", "target": "client"}})
    assert until(lambda: session.said())  # told that it couldn't start
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    assert until(lambda: len(session.said()) == 3)
    assert [event["type"] for event in session.said()] == [
        "session.commentary.append", "session.thinking.append", "session.commentary.append"]
    assert "did get through" in session.said()[1]["content"] and "couldn't" not in session.said()[2]["content"]


def test_a_request_that_got_through_during_standby_is_never_said_to_have_failed(loop, lane, api, records, openai, monkeypatch):  # noqa: F811
    monkeypatch.setattr(live, "HANDOVER_S", 0.1)
    _, device, marker, _ = begin(loop, lane, records)
    session = openai.sessions[0]
    session.events.put({"type": "session.delegation.created", "delegation": {"id": "item_1", "target": "client"}})
    session.events.put({"type": "session.paused"})
    call = loop.calls._calls[CALL]
    assert until(lambda: not call.outbox.empty()) and session.said() == []
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    session.events.put({"type": "session.resumed"})
    assert until(lambda: session.said())
    time.sleep(0.1)
    # Only its answer: nothing said it had failed, so nothing has to be put right either.
    assert len(session.said()) == 1 and "get through" not in session.said()[0]["content"]


def test_a_bots_reply_worded_like_a_failure_is_read_out(loop, lane, api, records, openai):  # noqa: F811
    api.stream = lambda session_id, body: reply_frames(live.NOT_STARTED[None])
    _, device, marker, _ = begin(loop, lane, records)
    session = openai.sessions[0]
    session.events.put({"type": "session.delegation.created", "delegation": {"id": "item_1", "target": "client"}})
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    assert until(lambda: session.said()) and session.said()[0]["content"] == live.NOT_STARTED[None]


def test_a_repeated_start_opens_one_call_and_a_new_one_replaces_it(loop, lane, records, root, openai):  # noqa: F811
    _, device, marker, _ = begin(loop, lane, records)
    again = {"call": CALL, "bot": "laifu", "classic": marker, "sdp": OFFER}
    deliver(loop, lane, device, protocol.LIVE, {"req": f"start-{CALL}", **again})
    assert len(openai.opened) == 1
    deliver(loop, lane, device, protocol.LIVE, {"req": "start-0002", **again, "call": "call-0002"})
    assert answer(lane, device, "start-0002")["ok"]
    assert until(lambda: ended(root)) and ended(root)["reason"] == "replaced" and ended(root, "call-0002") is None
    deliver(loop, lane, device, protocol.LIVE, {"req": "start-0003", **again})
    assert answer(lane, device, "start-0003")["code"] == "call_ended" and len(openai.opened) == 2


def test_an_approval_waits_for_the_guests_tap(loop, lane, api, records, openai):  # noqa: F811
    api.stream = lambda session_id, body: Waits(api, [reply_frames()[0], approval_frame("ap-1"), WAIT,
                                                      *reply_frames("Deleted.")[1:]])
    _, device, marker, _ = begin(loop, lane, records)
    session = openai.sessions[0]
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker, text="Delete the build folder"))
    assert until(lambda: lane.to(device, protocol.PROMPT) and session.said())
    assert "OK first" in session.said()[0]["content"]
    assert not [r for r in api.requests if r["path"].endswith("/approval")]
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0002", marker, delegation="item_2", text="Yes, do it"))
    assert not [r for r in api.requests if r["path"].endswith("/approval")], "a spoken yes answers nothing"
    deliver(loop, lane, device, protocol.ANSWER,
            {"req": "tap-0001", "turn": "turn-0001", "prompt": "ap-1", "choice": "once"})
    settle(loop)
    assert len([r for r in api.requests if r["path"].endswith("/approval")]) == 1
    assert until(lambda: "Deleted." in [event["content"] for event in session.said()])


def test_a_call_keeps_to_one_chat(loop, lane, api, records, root, openai):  # noqa: F811
    _, device, marker, _ = begin(loop, lane, records)
    for turn in ("turn-0001", "turn-0002", "turn-0001"):  # each said before the device heard which chat it is
        deliver(loop, lane, device, protocol.LIVE_TURN, live_turn(turn, marker, req=f"q-{turn}-{len(lane.sent)}", delegation=f"item_{turn}"))
        settle(loop)
    ledger = ledger_module.Ledger(root)
    assert ledger.get("turn-0001").chat_id == ledger.get("turn-0002").chat_id
    assert len(api.streams()) == 2


def test_at_five_in_a_call_is_five_where_the_guest_is(loop, lane, api, records, openai):  # noqa: F811
    guest, device, marker, _ = begin(loop, lane, records)
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker, text="Remind me at five", zone="Asia/Tokyo"))
    settle(loop)
    assert loop.reminders.store.zone_for(guest.id, "turn-0001") == "Asia/Tokyo"


def test_a_refused_request_is_said_at_once(loop, lane, api, records, openai):  # noqa: F811
    guest, device, marker, _ = begin(loop, lane, records)
    session = openai.sessions[0]
    records.update(guest.id, cap_per_day=1)
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0002", marker, delegation="item_2"))
    assert answer(lane, device, "q-turn-0002")["code"] == "cap_reached"
    assert until(lambda: any("messages for today" in event["content"] for event in session.said()))


def test_a_stopped_or_failed_request_is_said_as_that(loop, lane, api, records, openai):  # noqa: F811
    _, device, marker, _ = begin(loop, lane, records)
    session = openai.sessions[0]
    api.stream = lambda session_id, body: Waits(api, [reply_frames()[0], WAIT, base._frame("error", {"message": "x"})])
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    assert until(lambda: api.streams())
    deliver(loop, lane, device, protocol.STOP, {"req": "stop-0001", "turn": "turn-0001"})
    settle(loop)
    assert until(lambda: session.said())
    assert session.said()[0]["type"] == "session.thinking.append", "a stop isn't read out"


def test_a_dropped_socket_is_opened_again_or_the_call_ends(loop, lane, records, root, openai):  # noqa: F811
    begin(loop, lane, records)
    openai.sessions[0].dropped = True
    assert until(lambda: len(openai.sessions) == 2) and ended(root) is None
    assert openai.origins == [("https://api.openai.com/v1", "key-then")], "the key and address the call was made with"
    openai.can_reopen = False
    openai.sessions[1].dropped = True
    ledger = ledger_module.Ledger(root)
    assert until(lambda: ledger.call(CALL)["reason"] == "lost") and loop.calls.wait_idle(2)
    assert ended(root) is None, "it may still be going at OpenAI: it isn't closed until that's known"
    time.sleep(0.1)
    loop.poll_once(wait=0)
    settle(loop)
    assert ended(root) is None
    openai.can_reopen = True
    time.sleep(0.1)
    loop.poll_once(wait=0)
    settle(loop)
    assert ended(root)["reason"] == "lost" and openai.sessions[-1].sent == [{"type": "session.close"}]


def test_a_close_openai_never_confirms_is_asked_for_again(loop, lane, records, root, openai):  # noqa: F811
    _, device, _, _ = begin(loop, lane, records)
    openai.sessions[0].confirms = False
    deliver(loop, lane, device, protocol.LIVE_END, {"req": "end-0001", "call": CALL})
    assert loop.calls.wait_idle(2) and ended(root) is None
    openai.reopen_error = live.Gone()
    time.sleep(0.1)
    loop.poll_once(wait=0)
    settle(loop)
    assert ended(root)["reason"] == "hung_up", "OpenAI has no such call: it's closed"


def test_a_call_made_but_never_held_is_closed_later(loop, lane, records, root, openai):  # noqa: F811
    def unheld():
        raise live.LiveError("live_failed")

    openai.before_answer = unheld
    _, _, _, refusal = begin(loop, lane, records)
    assert refusal["code"] == "live_failed" and until(lambda: loop.calls.wait_idle(1)) and ended(root) is None
    time.sleep(0.1)
    loop.poll_once(wait=0)
    settle(loop)
    assert ended(root)["reason"] == "live_failed" and openai.reopened == [("laifu", "live_sess_1")]
    assert openai.origins == [("https://api.openai.com/v1", "key-then")], "the key it was made with, not the bot's now"
    assert loop.calls._origins == {}, "the key isn't kept past its call"


@pytest.mark.parametrize("now, closes", [("reaches", True), ("gone", False), ("fails", False)])
def test_a_call_whose_own_key_was_revoked_is_closed_with_the_bots_key(  # noqa: F811
        loop, lane, records, root, openai, monkeypatch, now, closes):
    reopen = openai.reopen

    def revoked(bot, session_id, origin):
        if origin is not None:
            raise OSError("401")
        if now == "gone":  # another account's key says so of every call that isn't its own
            raise live.Gone()
        if now == "fails":
            raise OSError("401")
        return reopen(bot, session_id, origin)

    monkeypatch.setattr(openai, "reopen", revoked)
    _, device, _, _ = begin(loop, lane, records)
    openai.sessions[0].confirms = False
    deliver(loop, lane, device, protocol.LIVE_END, {"req": "end-0001", "call": CALL})
    assert loop.calls.wait_idle(2)
    time.sleep(0.1)
    loop.poll_once(wait=0)
    settle(loop)
    assert (ended(root) is not None) is closes and (loop.calls._origins == {}) is closes


def test_a_reply_goes_on_where_a_dropped_socket_cut_it(loop, lane, api, records, openai):  # noqa: F811
    words = " ".join(f"word{number}" for number in range(300))
    api.stream = lambda session_id, body: reply_frames(words)
    _, device, marker, _ = begin(loop, lane, records)
    first = openai.sessions[0]
    send_event = first.send

    def once(event):
        if event["type"].endswith(".append") and first.said():
            first.dropped = True
        send_event(event)

    first.send = once
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    assert until(lambda: len(openai.sessions) == 2
                 and " ".join(event["content"] for event in first.said() + openai.sessions[1].said()) == words)


def test_nothing_more_is_read_out_once_the_guest_hangs_up(openai):  # noqa: F811
    call = live._Call(CALL, None, None, "laifu", "m")
    session = FakeSession()
    call.outbox.put((None, "session.commentary.append", "x " * 2000, False))
    send_event = session.send
    session.send = lambda event: (send_event(event), call.end("hung_up"))
    live.Calls(None)._send_waiting(call, session)
    assert len(session.said()) == 1


def test_the_switch_going_off_while_openai_answers_gives_no_call(loop, lane, records, root, openai):  # noqa: F811
    openai.before_answer = lambda: setattr(openai, "on", False)
    _, _, _, refusal = begin(loop, lane, records)
    assert refusal == {"req": f"start-{CALL}", "ok": False, "code": "live_off"}
    assert {"type": "session.close"} in openai.sessions[0].sent and ended(root)["reason"] == "live_off"


def test_a_device_never_has_two_calls_being_made(loop, lane, records, root, openai):  # noqa: F811
    guest = add_guest(records, "dev-a")
    device = peer("dev-a")
    marker = marker_of(loop, lane, device)
    go, making, most = threading.Event(), [], []

    def slow():
        making.append(1)
        most.append(len(making))
        go.wait(3)
        making.pop()

    openai.before_answer = slow
    ask = {"bot": "laifu", "classic": marker, "sdp": OFFER}
    for number in range(1, 5):
        deliver(loop, lane, device, protocol.LIVE, {"req": f"start-000{number}", "call": f"call-000{number}", **ask})
        assert until(lambda: making)
    time.sleep(0.2)
    go.set()
    assert answer(lane, device, "start-0004")["ok"] is True and guest.id
    assert len(openai.opened) == 2 and max(most) == 1, "the ones replaced while waiting are never asked of OpenAI"
    assert answer(lane, device, "start-0002")["code"] == "call_ended"


def test_a_start_asked_again_is_answered_as_the_call_is_now(loop, lane, records, root, openai):  # noqa: F811
    _, device, marker, first = begin(loop, lane, records)
    ask = {"call": CALL, "bot": "laifu", "classic": marker, "sdp": OFFER}
    deliver(loop, lane, device, protocol.LIVE, {"req": "start-again", **ask})  # its first answer was lost
    assert answer(lane, device, "start-again")["data"] == first["data"] and len(openai.opened) == 1
    deliver(loop, lane, device, protocol.LIVE_ON, {"req": "beat-0001", "call": CALL})
    deliver(loop, lane, device, protocol.LIVE_END, {"req": "end-0001", "call": CALL})
    assert until(lambda: ended(root))
    for kind, body in ((protocol.LIVE, {"req": f"start-{CALL}", **ask}), (protocol.LIVE_ON, {"req": "beat-0001", "call": CALL})):
        lane.sent.clear()
        deliver(loop, lane, device, kind, body)
        assert answer(lane, device, body["req"])["code"] == "call_ended", "never an earlier yes"


def test_one_handover_is_one_turn_in_the_calls_chat(loop, lane, api, records, root, openai):  # noqa: F811
    _, device, marker, _ = begin(loop, lane, records)
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0002", marker))  # item_1 again
    assert answer(lane, device, "q-turn-0002")["code"] == "call_ended"
    time.sleep(0.2)
    assert not any("couldn't start" in event["content"] for event in openai.sessions[0].said())
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0003", marker, delegation="item_3", chat="another-chat"))
    settle(loop)
    ledger = ledger_module.Ledger(root)
    assert ledger.get("turn-0002") is None and ledger.get("turn-0003").chat_id == ledger.get("turn-0001").chat_id


def test_a_request_whose_call_ends_as_it_is_made_ready_never_runs(loop, lane, api, records, root, openai, monkeypatch):  # noqa: F811
    _, device, marker, _ = begin(loop, lane, records)
    openai.sessions[0].confirms = False  # it takes a moment to close, and is still held meanwhile
    make = base.handlers.guest_turns.create_chat

    def slow(*args, **kwargs):
        chat = make(*args, **kwargs)
        loop.calls.end_all("hung_up")
        return chat

    monkeypatch.setattr(base.handlers.guest_turns, "create_chat", slow)
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    assert answer(lane, device, "q-turn-0001")["code"] == "call_ended" and api.streams() == []
    assert ledger_module.Ledger(root).get("turn-0001").state == "failed"


def test_a_process_that_exits_closes_its_calls_first(loop, lane, records, root, openai):  # noqa: F811
    begin(loop, lane, records)
    loop.calls.close_all()  # what it registers with atexit
    assert ended(root)["reason"] == "host_stopped" and openai.sessions[0].closed


def test_a_call_a_crash_left_open_is_closed(root, lane, records, openai):  # noqa: F811
    guest = add_guest(records, "dev-a")
    ledger = ledger_module.Ledger(root)
    ledger.begin_call(CALL, guest.id, "dev-a", "laifu")
    ledger.set_call_session(CALL, "live_sess_9")
    made = make_loop(root, lane)
    try:
        made.poll_once(wait=0)
        settle(made)
        assert openai.reopened == [("laifu", "live_sess_9")]
        assert openai.sessions[0].sent == [{"type": "session.close"}] and openai.sessions[0].closed
        assert ended(root)["reason"] == "host_restarted" and ended(root)["seconds"] == 90
    finally:
        made.stop()


def test_a_crashed_call_openai_no_longer_has_still_counts(root, lane, records, openai):  # noqa: F811
    guest = add_guest(records, "dev-a")
    ledger = ledger_module.Ledger(root)
    ledger.begin_call(CALL, guest.id, "dev-a", "laifu")
    ledger.set_call_session(CALL, "live_sess_9")
    openai.reopen_error = live.Gone()
    made = make_loop(root, lane)
    try:
        made.poll_once(wait=0)
        settle(made)
        assert ended(root)["seconds"] == live.MIN_S and ledger.usage_today(guest.id)["call_cost_usd"] == 0.02
    finally:
        made.stop()


def test_stopping_the_lane_ends_its_calls(loop, lane, records, root, openai):  # noqa: F811
    begin(loop, lane, records)
    loop.stop()
    assert until(lambda: ended(root)) and ended(root)["reason"] == "host_stopped"
    assert openai.sessions[0].closed


def test_a_bot_without_live_calls_and_a_refusal_say_why(loop, lane, records, root, openai):  # noqa: F811
    openai.on = False
    _, device, marker, refusal = begin(loop, lane, records)
    assert refusal["code"] == "live_off" and openai.opened == []
    openai.on, openai.fail = True, "live_limit"
    deliver(loop, lane, device, protocol.LIVE, {"req": "start-0002", "call": "call-0002", "bot": "laifu",
                                                "classic": marker, "sdp": OFFER})
    assert answer(lane, device, "start-0002")["code"] == "live_limit"
    assert openai.sessions == [], "refused before there is a call: no voice to say it, the device's screen does"


def test_the_cost_shown_is_never_under_what_was_used(root):  # noqa: F811
    ledger = ledger_module.Ledger(root)
    for number, (seconds, total) in enumerate([(4, 0.01), (13, 0.02), (583, 0.5)]):
        ledger.begin_call(f"call-{number}", "g1", "dev-a", "laifu")
        ledger.end_call(f"call-{number}", "hung_up", seconds)
        assert ledger.usage_today("g1")["call_cost_usd"] == total


def test_long_replies_are_cut_for_the_voice():
    text = "Zwölf Boxkämpfer. " * 400
    assert all(len(piece.encode()) <= live.APPEND_BYTES for piece in live.pieces(text))
    assert " ".join(live.pieces(text)).split() == text.split()
    assert live.pieces("水" * 400) == ["水" * 166, "水" * 166, "水" * 68] and live.pieces("  ") == []


# --- What goes to OpenAI -------------------------------------------------------------------


guest_live_api = plugin_api.guest_live
gpt_live = plugin_api.gpt_live
OPENED = json.dumps({"session": {"id": "live_sess_7"}, "transport": {"type": "webrtc", "sdp": "v=0\r\no=openai"}})
lane_module = plugin_api.core._plugin_package_module("guest_live")


@pytest.fixture
def host(monkeypatch, tmp_path):
    settings = {"conduit_api_billing": True, "api_key": "sk-test-secret"}
    monkeypatch.setattr(gpt_live, "_gpt_live_settings", lambda: settings)
    monkeypatch.setattr(plugin_api.core, "_profile_scope", lambda profile: __import__("contextlib").nullcontext())
    monkeypatch.setattr(gpt_live, "_gpt_live_api_daily", gpt_live._PersistentDailyLimiter(
        20, message="no more", path_fn=lambda: tmp_path / "daily.json"))
    return settings


def test_openai_is_sent_a_locked_down_call_and_the_host_holds_it_first(host):
    posted, order = [], []

    def post(url, headers, body):
        posted.append((url, headers, body))
        return 201, OPENED, ""

    def attach(session, base_url, key):
        order.append(("attach", session.id, base_url))
        return session

    provider = guest_live_api.Provider(post, attach)
    session = provider.open("laifu", OFFER, "rules", "p" * 64, lambda session_id, origin: order.append(("kept", session_id, origin)))
    assert order == [("kept", "live_sess_7", (gpt_live.GPT_LIVE_API_BASE_URL, host["api_key"])),
                     ("attach", "live_sess_7", gpt_live.GPT_LIVE_API_BASE_URL)]
    assert session.answer == "v=0\r\no=openai"
    url, headers, body = posted[0]
    assert url == "https://api.openai.com/v1/live/sessions" and headers == {"Authorization": "Bearer sk-test-secret"}
    sent = body["session"]
    assert sent["client"]["data_channel"]["allowed_client_events"] == []
    assert {"type": "session.delegation.created"} in sent["client"]["data_channel"]["allowed_server_events"]
    assert sent["store"] is False and sent["delegation"] == {"type": "client"} and sent["instructions"] == "rules"
    assert sent["idle_timeout_s"] == 60 and sent["wake_policy"] == {"type": "speech"}
    assert sent["safety_identifier"] == "p" * 64 and "sk-test" not in json.dumps(body)


def test_a_call_the_host_cannot_hold_is_never_handed_over(host):
    def attach(*args):
        raise OSError("no")

    provider = guest_live_api.Provider(lambda *args: (201, OPENED, ""), attach)
    with pytest.raises(lane_module.LiveError) as refused:
        provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: None)
    assert refused.value.code == "live_failed"


def test_only_the_owners_own_number_limits_guests(host):
    provider = guest_live_api.Provider(lambda *args: (201, OPENED, ""), lambda session, *args: session)
    for number in range(25):  # past the plugin's default of 20
        provider.open("laifu", OFFER, "rules", f"p{number}", lambda session_id, origin: None)
    host["conduit_api_daily_calls"] = 1
    provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: None)
    with pytest.raises(lane_module.LiveError) as refused:
        provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: None)
    assert refused.value.code == "live_limit"
    host["conduit_api_daily_calls"] = 0
    assert not provider.ready("laifu")


@pytest.mark.parametrize("change, reason", [
    ({"conduit_api_billing": False}, None), ({"conduit_api_billing": "yes"}, None),
    ({"api_key": "", "base_url": "https://voice.example/v1"}, "no_key"),
    ({"base_url": "https://voice.example/v1"}, "other_service")])
def test_a_bot_offers_live_only_on_openai_with_the_switch_on(host, change, reason):
    host.update(change)
    provider = guest_live_api.Provider(lambda *args: pytest.fail("nothing is asked of OpenAI"))
    assert not provider.ready("laifu") and guest_live_api.state(host)["reason"] == reason
    with pytest.raises(lane_module.LiveError) as refused:
        provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: None)
    assert refused.value.code == "live_off"


def test_a_device_asking_in_a_loop_is_turned_away(host):
    posts = []
    provider = guest_live_api.Provider(lambda *args: (posts.append(1), (201, OPENED, ""))[1], lambda session, *args: session)
    for _ in range(gpt_live.GPT_LIVE_LIMIT):
        provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: None)
    with pytest.raises(lane_module.LiveError):
        provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: None)
    assert len(posts) == gpt_live.GPT_LIVE_LIMIT
    provider.open("laifu", OFFER, "rules", "someone else", lambda session_id, origin: None)


@pytest.mark.parametrize("moved", ["https://voice.example/v1", "not a url"])
def test_a_call_is_only_reached_again_at_openai(host, monkeypatch, moved):
    reached, keys, gone = [], [], []

    def attach(session, base_url, key):
        reached.append((session.id, base_url, key))
        if gone:
            raise lane_module.Gone()

    def creds(live_settings, real=gpt_live._gpt_live_api_credentials):
        if live_settings:
            return real(live_settings)
        if not keys:
            raise plugin_api.core.TokenError(503, "no key")
        return keys[0], gpt_live.GPT_LIVE_API_BASE_URL, gpt_live.GPT_LIVE_API_HOST

    monkeypatch.setattr(gpt_live, "_gpt_live_api_credentials", creds)
    provider = guest_live_api.Provider(None, attach)
    host.update(base_url=moved, api_key="sk-other")
    with pytest.raises(plugin_api.core.TokenError):
        provider.reopen("laifu", "live_sess_7")
    assert reached == [], "the other service's key never goes to OpenAI, nor the call to it"
    keys.append("sk-host")
    provider.reopen("laifu", "live_sess_7")
    provider.reopen("laifu", "live_sess_7", ("https://api.openai.com/v1", "sk-then"))
    assert reached == [("live_sess_7", "https://api.openai.com/v1", "sk-host"),
                       ("live_sess_7", "https://api.openai.com/v1", "sk-then")]
    gone.append(1)
    with pytest.raises(lane_module.LiveError):  # maybe another account's key: not proof that it's closed
        provider.reopen("laifu", "live_sess_7")
    with pytest.raises(lane_module.Gone):
        provider.reopen("laifu", "live_sess_7", ("https://api.openai.com/v1", "sk-then"))


def test_a_call_made_without_a_usable_answer_is_kept_to_be_closed(host):
    kept = []
    unusable = json.dumps({"session": {"id": "live_sess_7"}, "transport": {"type": "webrtc", "sdp": "no"}})
    provider = guest_live_api.Provider(lambda *args: (201, unusable, ""), lambda *args: pytest.fail("nobody can join it"))
    with pytest.raises(lane_module.LiveError) as refused:
        provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: kept.append(session_id))
    assert refused.value.code == "live_failed" and kept == ["live_sess_7"]


def test_a_refused_call_gives_its_place_back(host):
    host["conduit_api_daily_calls"] = 1
    answers = [(429, "{}", ""), (201, OPENED, "")]
    provider = guest_live_api.Provider(lambda *args: answers.pop(0), lambda session, *args: session)
    with pytest.raises(lane_module.LiveError):
        provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: None)
    assert provider.open("laifu", OFFER, "rules", "p", lambda session_id, origin: None).id == "live_sess_7"


def test_the_owners_switch_changes_one_bots_config_and_nothing_else(monkeypatch, tmp_path):
    import contextlib
    import copy
    import types

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    kept = {"laifu": {"model": {"default": "x"}, "voice": {"gpt_live": {"voice": "marin"}}}, "kumo": {}}
    before, scope, managed = copy.deepcopy(kept), [], [None]

    @contextlib.contextmanager
    def scoped(profile):
        scope.append(profile)
        yield
        scope.pop()

    fake = types.SimpleNamespace(managed=lambda: managed[0], read_config=lambda path: kept[path.parent.name],
                                 write_config=lambda path, config: kept.__setitem__(path.parent.name, config))
    loop = types.SimpleNamespace(profile_home=lambda bot: tmp_path / bot,
                                 records=types.SimpleNamespace(_profile_names=lambda: set(kept)))
    monkeypatch.setattr(plugin_api.guests, "_loop", lambda: loop)
    monkeypatch.setattr(plugin_api.core._plugin_package_module("room_setup").Hermes, "load", classmethod(lambda cls: fake))
    monkeypatch.setattr(plugin_api.core, "_profile_scope", scoped)
    monkeypatch.setattr(gpt_live, "_gpt_live_settings",
                        lambda: {**(kept[scope[-1]].get("voice") or {}).get("gpt_live", {}), "api_key": "sk-test-secret"})
    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/p")
    client = TestClient(app)
    assert client.get("/p/guests/live?bots=laifu,kumo").json()["bots"] == {
        bot: {"enabled": False, "available": True, "reason": None} for bot in ("laifu", "kumo")}
    turned = client.post("/p/guests/live", json={"bot": "laifu", "enabled": True})
    assert turned.status_code == 200 and turned.json()["enabled"] is True and "sk-" not in turned.text
    assert kept["laifu"] == {"model": {"default": "x"}, "voice": {"gpt_live": {"voice": "marin", "conduit_api_billing": True}}}
    assert kept["kumo"] == {}
    client.post("/p/guests/live", json={"bot": "laifu", "enabled": False})
    assert kept["laifu"]["voice"]["gpt_live"] == {"voice": "marin", "conduit_api_billing": False}
    for body in ({"bot": "laifu", "enabled": 1}, {"bot": "../x", "enabled": True}, {"bot": "laifu"}):
        assert client.post("/p/guests/live", json=body).json()["code"] == "invalid"
    assert client.post("/p/guests/live", json={"bot": "gone", "enabled": True}).json()["code"] == "unknown_bot"
    managed[0] = "Your administrator manages this Hermes."
    assert client.post("/p/guests/live", json={"bot": "laifu", "enabled": True}).status_code == 409
    assert kept["laifu"]["voice"]["gpt_live"]["conduit_api_billing"] is False and before["kumo"] == kept["kumo"]


def test_the_hosts_socket_attaches_reads_and_closes():
    """The real socket code against a local server speaking OpenAI's events."""
    from websockets.sync.server import serve

    seen = {}

    def talk(ws):
        seen["path"], seen["auth"] = ws.request.path, ws.request.headers["Authorization"]
        ws.send(json.dumps({"type": "session.usage.updated", "usage": {"seconds": 12}}))
        seen["got"] = json.loads(ws.recv())
        ws.send(json.dumps({"type": "session.closed", "usage": {"seconds": 15}, "reason": "close_requested"}))

    with serve(talk, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]
        session = guest_live_api.Session("live/sess 1")
        connect = guest_live_api.grok_live._connect_realtime

        async def local(url, *args, **kwargs):
            return await connect(url.replace("wss://", "ws://"), *args, **kwargs)

        guest_live_api.grok_live._connect_realtime = local
        try:
            session.attach(f"https://127.0.0.1:{port}/v1", "sk-test")
        finally:
            guest_live_api.grok_live._connect_realtime = connect
        assert session.recv(2)["usage"] == {"seconds": 12}
        assert session.recv(0.05) is None
        assert lane_module._finish(session) == (15, True)
        server.shutdown()
    assert seen == {"path": "/v1/live/sessions/live%2Fsess%201/attach", "auth": "Bearer sk-test",
                    "got": {"type": "session.close"}}
