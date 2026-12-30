"""A guest's Live call on their Watch: the host carries the sound (dashboard/api/guest_watch_live.py), and the
call itself is the phone's (guest_live.py), with the same checks, count and end."""
import asyncio
import base64
import contextlib
import json
import os
import threading
import time
import types

import pytest

import test_guest_live as live_tests
from test_guest_live import (CALL, OFFER, answer, deliver, ended, live, live_turn, loop, marker_of, openai,  # noqa: F401
                             protocol, until)
from test_guest_loop import add_guest, api, lane, peer, records, replies, reply_frames, root, settle  # noqa: F401
from test_api_guests import api as plugin_api

watch, audio = plugin_api.guest_watch_live, plugin_api.watch_audio
UP, DOWN = audio.WATCH_AUDIO_UP, audio.WATCH_AUDIO_DOWN


# --- The call, with the sound stood in for --------------------------------------------------


class FakeCarrier:
    def __init__(self, bot, on_lost):
        self.bot, self.on_lost = bot, on_lost
        self.audio = {"url": "wss://relay.example/v1/watch-audio/a/watch", "grant": "a"}
        self.joined, self.closed, self.fail, self.before_offer = None, 0, None, lambda: None

    def offer(self):
        self.before_offer()
        return "v=0\r\no=host"

    def join(self, sdp, over=None):
        if self.fail:
            raise live.LiveError(self.fail)
        self.joined = sdp

    def close(self, wait=True):
        self.closed += 1


@pytest.fixture
def carried(openai):  # noqa: F811
    made = []
    openai.can_carry, openai.prepare = True, lambda carrier: None
    openai.carries = lambda bot: openai.can_carry

    def carry(bot, on_lost):
        carrier = FakeCarrier(bot, on_lost)
        openai.prepare(carrier)
        made.append(carrier)
        return carrier

    openai.carry = carry
    return made


def ring(loop, lane, records, call=CALL, device_id="dev-w", **guest):  # noqa: F811
    made = add_guest(records, device_id, **guest)
    device = peer(device_id)
    marker = marker_of(loop, lane, device, f"roster-{call}")
    deliver(loop, lane, device, protocol.LIVE,
            {"req": f"start-{call}", "call": call, "bot": "laifu", "classic": marker, "audio": "host"})
    return made, device, marker, answer(lane, device, f"start-{call}")


def test_a_watch_gets_the_way_to_the_sound_and_the_call_is_the_phones(loop, lane, api, records, root, openai, carried):  # noqa: F811
    api.stream = lambda session_id, body: reply_frames("Dinner is at seven.")
    guest, device, marker, started = ring(loop, lane, records)
    assert started["data"] == {"call": CALL, "audio": carried[0].audio}, "never OpenAI's answer, or a key"
    assert openai.opened[0][1] == "v=0\r\no=host" and carried[0].joined == openai.sessions[0].answer
    deliver(loop, lane, device, protocol.LIVE_TURN, live_turn("turn-0001", marker))
    settle(loop)
    turn = live_tests.ledger_module.Ledger(root).get("turn-0001")
    assert turn.state == "done" and turn.guest_id == guest.id, "the guest's own turn, like a phone's"
    assert until(lambda: [event["content"] for event in openai.sessions[0].said()] == ["Dinner is at seven."])
    carried[0].audio = {"url": "wss://relay.example/v1/watch-audio/b/watch", "grant": "b"}
    deliver(loop, lane, device, protocol.LIVE_ON, {"req": "beat-0001", "call": CALL})
    assert answer(lane, device, "beat-0001")["data"]["audio"]["grant"] == "b"
    deliver(loop, lane, device, protocol.LIVE_END, {"req": "end-00001", "call": CALL})
    assert until(lambda: ended(root)) and openai.sessions[0].closed and carried[0].closed


def test_revoke_ends_the_watchs_call_and_its_sound(loop, lane, records, root, openai, carried):  # noqa: F811
    guest, *_ = ring(loop, lane, records)
    records.revoke(guest.id)
    assert until(lambda: ended(root)) and ended(root)["reason"] == "revoked"
    assert openai.sessions[0].closed and until(lambda: carried[0].closed)


def test_taking_away_the_iphone_ends_the_call_on_the_watch_it_let_in(loop, lane, records, root, openai, carried):  # noqa: F811
    guest = add_guest(records, "phone")
    invite, secret = records.invite(guest.name, "shared", ("laifu",), guest_id=guest.id, parent="phone")
    records.join(invite.id, secret, live_tests.base.records_module.Device("watch", "Apple Watch", 0, 0))
    assert next(d.parent for d in records.get(guest.id).devices if d.id == "watch") == "phone"
    device = peer("watch")
    marker = marker_of(loop, lane, device, "roster-01")
    deliver(loop, lane, device, protocol.LIVE,
            {"req": "start-0001", "call": CALL, "bot": "laifu", "classic": marker, "audio": "host"})
    assert answer(lane, device, "start-0001")["ok"]
    lane.forget = lambda device_id: None
    live.guest_handlers.remove_device(root, guest.id, "phone", loop=loop)
    assert openai.sessions[0].closed and ended(root)["reason"] == "revoked", "before the removal returns"
    assert until(lambda: carried[0].closed)


def test_revoked_while_the_host_makes_its_offer_asks_openai_for_nothing(loop, lane, records, root, openai, carried):  # noqa: F811
    def prepare(carrier):
        carrier.before_offer = lambda: [records.revoke(guest.id) for guest in records.all()]

    openai.prepare = prepare
    *_, refusal = ring(loop, lane, records)
    assert refusal["code"] == "not_yours" and openai.sessions == []
    assert until(lambda: carried[0].closed)


def test_a_call_that_ended_while_openai_answered_never_gets_its_sound(loop, lane, records, root, openai, carried):  # noqa: F811
    openai.before_answer = lambda: [records.revoke(guest.id) for guest in records.all()]
    *_, refusal = ring(loop, lane, records)
    assert refusal["code"] == "not_yours" and carried[0].joined is None
    assert openai.sessions[0].closed and until(lambda: carried[0].closed)


def test_a_refused_call_takes_no_place_at_the_relay(loop, lane, records, openai, carried):  # noqa: F811
    openai.fail = "live_limit"
    *_, refusal = ring(loop, lane, records)
    assert refusal["code"] == "live_limit" and carried == []


def test_a_call_whose_sound_never_came_up_or_stopped_is_closed_at_openai(loop, lane, records, root, openai, carried):  # noqa: F811
    openai.prepare = lambda carrier: setattr(carrier, "fail", "live_failed")
    _, device, marker, refusal = ring(loop, lane, records)
    assert refusal["code"] == "live_failed" and until(lambda: carried[0].closed)
    assert openai.sessions[0].closed and {"type": "session.close"} in openai.sessions[0].sent
    openai.prepare = lambda carrier: None
    deliver(loop, lane, device, protocol.LIVE,
            {"req": "start-0002", "call": "call-0002", "bot": "laifu", "classic": marker, "audio": "host"})
    assert answer(lane, device, "start-0002")["ok"]
    carried[1].on_lost()
    assert until(lambda: ended(root, "call-0002")) and ended(root, "call-0002")["reason"] == "lost"
    assert openai.sessions[1].closed


def test_a_host_that_cannot_carry_sound_offers_none_and_makes_no_call(loop, lane, records, openai, carried):  # noqa: F811
    openai.can_carry = False
    _, device, _, refusal = ring(loop, lane, records)
    assert refusal["code"] == "unavailable" and openai.opened == [] and carried == []
    assert protocol.WATCH_LIVE not in answer(lane, device, f"roster-{CALL}")["data"]["features"]
    openai.can_carry = True
    deliver(loop, lane, device, protocol.BOTS, {"req": "roster-02"})
    assert protocol.WATCH_LIVE in answer(lane, device, "roster-02")["data"]["features"]
    openai.on = False
    deliver(loop, lane, device, protocol.BOTS, {"req": "roster-03"})
    assert protocol.WATCH_LIVE not in answer(lane, device, "roster-03")["data"]["features"], "the owner's switch is off"


def test_a_phones_call_carries_no_sound_here(loop, lane, records, openai, carried):  # noqa: F811
    *_, started = live_tests.begin(loop, lane, records)
    assert started["data"]["sdp"].startswith("v=0") and "audio" not in started["data"] and carried == []


@pytest.mark.parametrize("bad", [{"audio": "relay"}, {"audio": True}, {"audio": "host", "sdp": OFFER}, {}])
def test_a_start_names_one_way_for_its_sound(bad):
    body = {"req": "start-0001", "call": CALL, "bot": "laifu", "classic": "a" * 64}
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.LIVE, {**body, **bad})


# --- The sound, over a stand-in relay and helper --------------------------------------------


class Socket:
    slow = 0.0

    def __init__(self):
        self.incoming, self.sent, self.close_code = asyncio.Queue(), [], None
        self.loop = asyncio.get_running_loop()

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def send(self, message):
        await asyncio.sleep(self.slow)
        self.sent.append(message)

    async def close(self):
        self.incoming.put_nowait(None)

    def put(self, message):
        self.loop.call_soon_threadsafe(self.incoming.put_nowait, message)


class Helper:
    made: list = []
    slow = 0.0

    def __init__(self, session):
        self.session, self.writes, self.closed, self.reason = session, [], False, None
        self.loop = asyncio.get_running_loop()
        self.offer = self.loop.create_future()
        self.connected, self.ended, self.connects = asyncio.Event(), asyncio.Event(), True
        Helper.made.append(self)

    async def start(self, runtime, stun):
        self.offer.set_result("v=0\r\no=helper")

    async def write(self, kind, payload):
        self.writes.append((kind, payload))
        if kind == "A" and self.connects:
            self.connected.set()

    async def close(self):
        await asyncio.sleep(Helper.slow)
        self.closed = True

    def hears(self, kind, plain):
        asyncio.run_coroutine_threadsafe(self.session.forward(kind, plain), self.loop).result(5)


class TheWatch:
    """A guest's Watch on what its host told it."""

    def __init__(self, told):
        self.grant, self.sid = told["grant"], os.urandom(16)
        keys = audio.watch_audio_keys(base64.urlsafe_b64decode(told["key"] + "=="), self.sid)
        self.up, self.down, self.counter = keys[UP], keys[DOWN], 0

    def hello(self):
        return bytes([4]) + self.sid + bytes([1])

    def seal(self, kind, plain):
        self.counter += 1
        return audio.seal_watch_audio(self.up, UP, self.grant, self.sid, kind, self.counter - 1, plain)

    def start(self):
        return self.seal(3, json.dumps({"type": "start", "engine": "gpt_live"}).encode())

    def heard(self, socket):
        found = []
        for message in list(socket.sent):
            with contextlib.suppress(audio.WatchAudioError):
                kind, _, plain = audio.open_watch_audio(self.down, DOWN, self.grant, self.sid, message)
                found.append((kind, json.loads(plain) if kind == 3 else plain))
        return found


@pytest.fixture
def way(monkeypatch):
    """A carrier's surroundings: ``way.carrier()`` makes one."""
    state = types.SimpleNamespace(posts=[], closed=[], sockets=[], lost=threading.Event(), carriers=[], status=201,
                                  audio=True, presence=[], refuses=False, slow=0.0)
    Helper.made = []
    monkeypatch.setattr(audio, "_GptLiveHelper", Helper)
    monkeypatch.setattr(audio, "WATCH_AUDIO_CONNECT_TIMEOUT_S", 0.3)
    monkeypatch.setattr(watch, "_pairing", lambda bot: ("https://relay.example", "the-hosts-credential"))
    monkeypatch.setattr(watch, "_busy", {})
    monkeypatch.setattr(watch, "_no_audio", {})
    monkeypatch.setattr(watch, "LINK_S", 0.5)

    async def presence(profile, hold):
        state.presence.append(hold)

    monkeypatch.setattr(audio, "_watch_call_presence", presence)

    def relay(url, method, credential, payload, timeout):
        if method == "DELETE":
            time.sleep(state.slow)
            state.closed.append(url.rsplit("/", 1)[1])
            return 204, {}
        state.posts.append(payload)
        return state.status, {"grant_id": f"{len(state.posts):022d}", "expires_at": None, "audio": state.audio}

    async def connect(url, credential):
        if state.refuses:
            raise audio.WatchAudioRelayRefused(503)
        socket = Socket()
        state.sockets.append((url, socket))
        return socket

    def carrier():
        made = watch.Carrier("laifu", state.lost.set, relay=relay, connect=connect,
                             runtime=types.SimpleNamespace(python=lambda: ("python", {}, (), "")))
        state.carriers.append(made)
        return made

    state.carrier = carrier
    yield state
    for made in state.carriers:
        made.close()


@pytest.mark.parametrize("gone", [(watch.watch_audio, "_watch_audio_client_available"), (watch.pairing, "_e2e_crypto_available")])
def test_a_call_on_a_host_whose_packages_went_is_unavailable(way, monkeypatch, gone):
    monkeypatch.setattr(*gone, lambda: False)
    with pytest.raises(watch.CarryError) as refused:
        way.carrier()
    assert refused.value.code == "unavailable" and way.posts == [] and not watch._busy


def talking(way):
    carrier = way.carrier()
    assert carrier.offer() == "v=0\r\no=helper"
    device = TheWatch(carrier.audio)
    assert until(lambda: way.sockets)
    socket = way.sockets[-1][1]
    socket.put(device.hello())
    socket.put(device.start())
    assert until(lambda: carrier._bridge.session is not None)
    carrier.join("v=0\r\no=openai")
    assert until(lambda: any(kind == 3 and body["type"] == "started" for kind, body in device.heard(socket)))
    return carrier, device, socket


def test_sound_goes_both_ways_and_nothing_else_reaches_the_call(way):
    carrier, device, socket = talking(way)
    helper = Helper.made[0]
    socket.put(device.seal(1, b"\x01\x02"))
    assert until(lambda: ("P", b"\x01\x02") in helper.writes)
    socket.put(device.seal(2, b'{"type":"session.update"}'))
    socket.put(device.seal(1, b"\x03\x04"))
    assert until(lambda: ("P", b"\x03\x04") in helper.writes)
    assert [kind for kind, _ in helper.writes] == ["A", "P", "P"], "a guest's device sends the voice no events"
    helper.hears(1, b"\x05\x06")
    helper.hears(2, b'{"type":"session.delegation.created"}')
    assert until(lambda: {(1, b"\x05\x06"), (2, b'{"type":"session.delegation.created"}')}
                 <= {item for item in device.heard(socket) if item[0] != 3})
    # The relay is asked for sound alone, and told no key; the owner's presence is left alone.
    asked = way.posts[0]
    assert asked["audio"] is True and set(asked) == {"watch_key_sha256", "ttl_s", "max_calls", "audio"}
    assert carrier.audio["key"] not in json.dumps(asked) and carrier.audio["watch_key"] not in json.dumps(asked)
    assert "the-hosts-credential" not in json.dumps(carrier.audio)
    carrier.close()
    assert helper.closed and until(lambda: way.closed == [carrier.audio["grant"]]) and way.presence == []
    assert not way.lost.is_set() and watch._busy == {}


def test_a_watch_that_drops_and_comes_back_finds_the_same_call(way):
    carrier, _, socket = talking(way)
    socket.put(bytes([0, audio.WATCH_AUDIO_NOTICE_GONE]))
    assert until(lambda: carrier._away_since is not None)
    back = TheWatch(carrier.audio)
    socket.put(back.hello())
    socket.put(back.start())
    assert until(lambda: any(kind == 3 and body["type"] == "started" for kind, body in back.heard(socket)))
    socket.put(back.seal(1, b"\x09\x09"))
    assert until(lambda: ("P", b"\x09\x09") in Helper.made[0].writes)
    assert len(Helper.made) == 1 and not Helper.made[0].closed and len(way.posts) == 1


def test_a_watch_that_stays_away_ends_the_call(way, monkeypatch):
    monkeypatch.setattr(watch, "AWAY_S", 0.2)
    carrier, _, socket = talking(way)
    time.sleep(0.4)
    assert not way.lost.is_set(), "it's there"
    socket.put(bytes([0, audio.WATCH_AUDIO_NOTICE_GONE]))
    assert way.lost.wait(5)
    # Said first, so what's billed ends at once. The sound's own closing comes after, and is waited for here.
    assert carrier._done.wait(5) and Helper.made[0].closed


def test_the_helper_stopping_ends_the_call(way):
    talking(way)
    helper = Helper.made[0]
    helper.loop.call_soon_threadsafe(helper.ended.set)
    assert way.lost.wait(5) and until(lambda: way.closed)


def test_a_renewed_grant_moves_the_watch_and_keeps_the_call(way, monkeypatch):
    carrier, device, socket = talking(way)
    first = carrier.audio["grant"]
    monkeypatch.setattr(watch, "RENEW_S", 10 ** 6)
    monkeypatch.setattr(watch, "RENEW_RETRY_S", 10 ** 6)
    assert until(lambda: carrier.audio["grant"] != first)
    moved = [body for kind, body in device.heard(socket) if kind == 3 and body["type"] == "moved"]
    assert moved == [{"type": "moved", "audio": carrier.audio}]
    assert until(lambda: way.closed == [first])
    assert until(lambda: len(way.sockets) == 2)
    again, link = TheWatch(carrier.audio), way.sockets[1][1]
    link.put(again.hello())
    link.put(again.start())
    link.put(again.seal(1, b"\x07\x07"))
    assert until(lambda: ("P", b"\x07\x07") in Helper.made[0].writes)
    assert len(Helper.made) == 1 and not way.lost.is_set()


def test_one_at_a_time_and_the_next_waits_for_one_that_is_closing(way):
    first = way.carrier()
    first.offer()
    with pytest.raises(watch.CarryError) as busy:
        way.carrier()
    assert busy.value.code == "busy" and len(way.posts) == 1
    first.close(wait=False)
    assert way.carrier().offer()


@pytest.mark.parametrize("status,echo,code", [(503, True, "live_failed"), (201, False, "unavailable")])
def test_a_relay_that_wont_carry_it_leaves_nothing_open(way, status, echo, code):
    way.status, way.audio = status, echo
    carrier = way.carrier()
    with pytest.raises(watch.CarryError) as refused:
        carrier.offer()
    assert refused.value.code == code and until(lambda: watch._busy == {}) and Helper.made[0].closed
    assert until(lambda: len(way.closed) == (0 if status == 503 else 1)) and not way.lost.is_set()


def test_a_call_whose_sound_never_connects_is_refused(way):
    carrier = way.carrier()
    carrier.offer()
    Helper.made[0].connects = False
    with pytest.raises(watch.CarryError):
        carrier.join("v=0\r\no=openai")
    assert not way.lost.is_set(), "it's refused where it's started, not lost"


def test_a_relay_without_a_link_to_spare_is_known_before_openai_is_asked(way):
    way.refuses = True
    carrier = way.carrier()
    with pytest.raises(watch.CarryError) as refused:
        carrier.offer()
    assert refused.value.code == "live_failed" and not way.lost.is_set()
    assert until(lambda: watch._busy == {} and len(way.closed) == 1)


def test_a_join_stops_waiting_once_the_call_is_over(way, monkeypatch):
    monkeypatch.setattr(audio, "WATCH_AUDIO_CONNECT_TIMEOUT_S", 20)
    carrier = way.carrier()
    carrier.offer()
    Helper.made[0].connects = False
    over = threading.Event()
    threading.Timer(0.2, over.set).start()
    began = time.monotonic()
    with pytest.raises(watch.CarryError):
        carrier.join("v=0\r\no=openai", over)
    assert time.monotonic() - began < 3


def test_what_was_handed_over_while_the_watch_was_away_waits_for_it(way):
    carrier, _, socket = talking(way)
    socket.put(bytes([0, audio.WATCH_AUDIO_NOTICE_GONE]))
    assert until(lambda: carrier._away_since is not None)
    helper = Helper.made[0]
    for number in range(3):
        helper.hears(2, b'{"type":"session.delegation.created","n":%d}' % number)
    helper.hears(1, b"\x01\x01")
    back = TheWatch(carrier.audio)
    socket.put(back.hello())
    socket.put(back.start())
    assert until(lambda: len(back.heard(socket)) >= 4)
    helper.hears(2, b'{"type":"later"}')
    assert until(lambda: len(back.heard(socket)) >= 5)
    kinds = [body["type"] if kind == 3 else json.loads(body).get("n", "later") for kind, body in back.heard(socket)]
    assert kinds == ["started", 0, 1, 2, "later"], "in order, once, and no old sound"


def test_a_new_event_never_overtakes_the_last_one_that_waited(way):
    carrier, _, socket = talking(way)
    socket.put(bytes([0, audio.WATCH_AUDIO_NOTICE_GONE]))
    assert until(lambda: carrier._away_since is not None)
    helper = Helper.made[0]
    helper.hears(2, b'{"n":0}')
    assert until(lambda: len(carrier.held) == 1)
    seen, forward = [], carrier.forward

    async def watched(kind, plain):
        seen.append(len(carrier.held))
        await forward(kind, plain)

    socket.slow = 0.3
    back = TheWatch(carrier.audio)
    socket.put(back.hello())
    socket.put(back.start())
    assert until(lambda: len(back.heard(socket)) >= 1)  # "started" is out, the one that waited is on its way
    carrier.forward = watched
    helper.hears(2, b'{"n":1}')
    assert until(lambda: seen)
    assert seen == [1], "the older one still counts as waiting while it's being sent"
    assert until(lambda: len(back.heard(socket)) >= 3)
    assert [json.loads(body)["n"] for kind, body in back.heard(socket) if kind != 3] == [0, 1]
    assert until(lambda: not carrier.held)


def test_an_offer_is_waited_for_as_long_as_its_steps_may_take(way, monkeypatch):
    monkeypatch.setattr(audio, "WATCH_AUDIO_OFFER_TIMEOUT_S", 20.0)
    carrier = way.carrier()
    waits, wait = [], carrier._ready.wait
    monkeypatch.setattr(carrier._ready, "wait", lambda timeout: waits.append(timeout) or wait(timeout))
    monkeypatch.setattr(watch, "LINK_S", 10.0)
    carrier.offer()
    assert waits[0] > 20.0 + plugin_api.watch_tools.WATCH_RELAY_TIMEOUT_S + 10.0


@pytest.mark.parametrize("slow", ["relay", "helper"])
def test_slow_closing_never_holds_up_the_end_of_what_is_billed(way, monkeypatch, slow):
    monkeypatch.setattr(watch, "AWAY_S", 0.2)
    way.slow, helper_slow = (3.0, 0.0) if slow == "relay" else (0.0, 3.0)
    monkeypatch.setattr(Helper, "slow", helper_slow)
    _, _, socket = talking(way)
    began = time.monotonic()
    socket.put(bytes([0, audio.WATCH_AUDIO_NOTICE_GONE]))
    assert way.lost.wait(5) and time.monotonic() - began < 2.5
    if slow == "relay":
        assert until(lambda: watch._busy == {}, 1), "nor the next call"


def test_renewing_again_and_again_never_keeps_an_unheard_call(way, monkeypatch):
    carrier, _, socket = talking(way)
    monkeypatch.setattr(watch, "AWAY_S", 3.0)
    monkeypatch.setattr(watch, "RENEW_S", 10 ** 6)
    monkeypatch.setattr(watch, "RENEW_RETRY_S", 0.5)
    socket.put(bytes([0, audio.WATCH_AUDIO_NOTICE_GONE]))
    assert way.lost.wait(8), "each new link started the wait again"
    assert len(way.posts) > 2


def test_starting_slowly_isnt_the_watch_staying_away(way, monkeypatch):
    monkeypatch.setattr(watch, "AWAY_S", 0.2)
    carrier = way.carrier()
    carrier.offer()
    device = TheWatch(carrier.audio)
    socket = way.sockets[0][1]
    socket.put(device.hello())
    socket.put(device.start())
    assert until(lambda: carrier._bridge.session is not None)
    socket.put(bytes([0, audio.WATCH_AUDIO_NOTICE_GONE]))
    time.sleep(1.5)  # OpenAI takes its time
    carrier.join("v=0\r\no=openai")
    assert carrier.joined


def test_a_relay_without_watch_audio_isnt_offered_again(way, monkeypatch, tmp_path):
    monkeypatch.undo()
    monkeypatch.setattr(watch, "_no_audio", {"https://relay.example": time.monotonic() + 60})
    path = tmp_path / "conduit-push.json"
    path.write_text(json.dumps({"credential": "c", "gateway_id": "g", "relay_url": "https://relay.example"}))
    monkeypatch.setattr(plugin_api.core, "_pairing_state_path", lambda: path)
    monkeypatch.setattr(plugin_api.core, "_profile_scope", lambda bot: contextlib.nullcontext())
    assert watch._pairing("laifu") is None
    watch._no_audio.clear()
    assert watch._pairing("laifu") == ("https://relay.example", "c")


def test_a_watchs_offer_is_asked_for_within_the_limits_and_gives_its_place_back(monkeypatch, tmp_path):
    guest_live_api, gpt_live = plugin_api.guest_live, plugin_api.gpt_live
    monkeypatch.setattr(gpt_live, "_gpt_live_settings", lambda: {"conduit_api_billing": True, "api_key": "k",
                                                                 "conduit_api_daily_calls": 1})
    monkeypatch.setattr(plugin_api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    monkeypatch.setattr(gpt_live, "_gpt_live_api_daily", gpt_live._PersistentDailyLimiter(
        20, message="no more", path_fn=lambda: tmp_path / "daily.json"))
    posted, asked = [], []

    def post(url, headers, body):
        posted.append(body["transport"]["sdp"])
        return 201, live_tests.OPENED, ""

    host = guest_live_api.Provider(post=post, attach=lambda session, base_url, key: session)

    def fails():
        asked.append("fails")
        raise live_tests.lane_module.LiveError("busy")

    def offer():
        asked.append("made")
        return "v=0 host"

    with pytest.raises(live_tests.lane_module.LiveError):
        host.open("laifu", fails, "rules", "p", lambda *_: None)
    host.open("laifu", offer, "rules", "p", lambda *_: None)
    with pytest.raises(live_tests.lane_module.LiveError) as spent:
        host.open("laifu", offer, "rules", "p", lambda *_: None)
    assert spent.value.code == "live_limit" and asked == ["fails", "made"] and posted == ["v=0 host"]
