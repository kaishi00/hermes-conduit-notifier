"""The bodies a guest and an owner's guest lane exchange."""
import importlib.util
import os
import pathlib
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


identity_module = _load("conduit_push.room_identity", ROOT / "room_identity.py")
envelope = _load("conduit_push.room_envelope", ROOT / "room_envelope.py")
protocol = _load("conduit_push.guest_protocol", ROOT / "guest_protocol.py")


def test_a_send_round_trips():
    body = protocol.send_body("turn-0001", "sess_1:a.b", "Hello there")

    assert protocol.parse_send(body) == protocol.GuestSend("turn-0001", "sess_1:a.b", "Hello there")


def test_a_send_with_empty_or_too_long_text_is_malformed():
    for text in ("", "x" * 32_001):
        with pytest.raises(envelope.EnvelopeError) as raised:
            protocol.parse_send({"turn": "turn-0001", "chat": "chat1", "text": text})
        assert raised.value.code == "malformed"
    assert protocol.parse_send(protocol.send_body("turn-0001", "chat1", "x" * 32_000)).text == "x" * 32_000


def test_ids_outside_the_pattern_are_malformed():
    for bad in ("short", "a/b" * 4):
        with pytest.raises(envelope.EnvelopeError):
            protocol.parse_send({"turn": bad, "chat": "chat1", "text": "hi"})
        with pytest.raises(envelope.EnvelopeError):
            protocol.parse_send({"turn": "turn-0001", "chat": bad + "/", "text": "hi"})
        with pytest.raises(envelope.EnvelopeError):
            protocol.stream_body(bad, 0, [{"t": "delta", "text": "x"}])


def test_non_object_or_non_string_bodies_are_malformed():
    for body in (None, [], "text", {"turn": 5, "chat": "chat1", "text": "hi"},
                 {"turn": "turn-0001", "chat": "chat1", "text": 5}):
        with pytest.raises(envelope.EnvelopeError):
            protocol.parse_send(body)


def test_message_ids_fit_the_mailbox():
    assert envelope.MESSAGE_ID.match(protocol.message_id("a" * 64, 99999))
    assert protocol.message_id("turn-0001", 3) == "g.turn-0001.3"


def test_stream_done_and_failed_bodies_carry_the_turn_and_counter():
    stream = protocol.stream_body("turn-0001", 0, [{"t": "delta", "text": "Hi"},
                                                   {"t": "tool", "name": "search", "state": "started"}])
    assert stream["turn"] == "turn-0001" and stream["n"] == 0 and len(stream["items"]) == 2
    done = protocol.done_body("turn-0001", 1, "Hi", {"total_tokens": 4})
    assert (done["turn"], done["n"], done["text"], done["usage"]) == ("turn-0001", 1, "Hi", {"total_tokens": 4})
    failed = protocol.failed_body("turn-0001", 2, "stream_lost")
    assert (failed["turn"], failed["n"], failed["code"]) == ("turn-0001", 2, "stream_lost")


def test_a_tool_item_names_its_state():
    for state in ("started", "completed", "failed"):
        protocol.stream_body("turn-0001", 0, [{"t": "tool", "name": "search", "state": state}])
    for item in ({"t": "tool", "name": "search", "state": "running"},
                 {"t": "tool", "name": "", "state": "started"},
                 {"t": "delta"}, {"t": "other", "text": "x"}, "text"):
        with pytest.raises(envelope.EnvelopeError):
            protocol.stream_body("turn-0001", 0, [item])


def test_a_tool_item_with_an_unhashable_state_is_malformed():
    for state in (["started"], {"x": 1}, None, 3):
        with pytest.raises(envelope.EnvelopeError):
            protocol.item({"t": "tool", "name": "search", "state": state})


def test_counters_and_codes_are_checked():
    for n in (-1, True, "0", None):
        with pytest.raises(envelope.EnvelopeError):
            protocol.failed_body("turn-0001", n, "stream_lost")
    with pytest.raises(envelope.EnvelopeError):
        protocol.failed_body("turn-0001", 0, "")
    with pytest.raises(envelope.EnvelopeError):
        protocol.stream_body("turn-0001", 0, [])
    with pytest.raises(envelope.EnvelopeError):
        protocol.done_body("turn-0001", 0, "ok", "usage")


def test_a_sealed_send_opens_to_the_same_body(tmp_path):
    guest = identity_module.load_or_create(tmp_path / "guest")
    owner = identity_module.load_or_create(tmp_path / "owner")
    body = protocol.send_body("turn-0001", "chat1", "Zoo on the 22nd? \N{GIRAFFE FACE}")

    data = envelope.seal(guest, link="guest1", recipient_sign=owner.signing_public,
                         recipient_seal=owner.sealing_public, message_id=protocol.message_id("turn-0001", 0),
                         kind=protocol.SEND, body=body, at=1_761_460_000)
    opened = envelope.open_envelope(owner, data, guest.signing_public)

    assert opened.header.kind == "guest.send"
    assert protocol.parse_send(opened.body) == protocol.GuestSend(
        "turn-0001", "chat1", "Zoo on the 22nd? \N{GIRAFFE FACE}")


# Stage 2: v2 bodies.

def _sealed_size(tmp_path_factory, body, kind):
    guest = identity_module.load_or_create(tmp_path_factory.mktemp("g"))
    owner = identity_module.load_or_create(tmp_path_factory.mktemp("o"))
    return len(envelope.seal(owner, link="guest1", recipient_sign=guest.signing_public,
                             recipient_seal=guest.sealing_public, message_id=protocol.message_id("turn-0001", body["n"]),
                             kind=kind, body=body, at=1_761_460_000))


def _check_parts(tmp_path_factory, text, usage, first_n=3):
    parts = protocol.done_parts("turn-0001", first_n, text, usage)
    assert "".join(p["text"] for p in parts) == text
    assert [p["n"] for p in parts] == list(range(first_n, first_n + len(parts)))
    assert [p["part"] for p in parts] == list(range(len(parts)))
    assert all(p["parts"] == len(parts) for p in parts)
    assert [("usage" in p) for p in parts] == [False] * (len(parts) - 1) + [True]
    for part in parts:
        assert _sealed_size(tmp_path_factory, part, protocol.DONE) <= envelope.MAX_BYTES
    return parts


def test_done_parts_round_trip_a_long_text(tmp_path_factory):
    parts = _check_parts(tmp_path_factory, "é" * 200_000, {"total_tokens": 9})

    assert len(parts) >= 3
    assert parts[-1]["usage"] == {"total_tokens": 9}


def test_escape_heavy_done_parts_fit(tmp_path_factory):
    for text in ("\\" * 200_000, '"' * 200_000, "\x01" * 100_000, "\N{GIRAFFE FACE}" * 80_000):
        _check_parts(tmp_path_factory, text, {"total_tokens": 9})


def test_done_parts_split_the_same_whatever_n_they_start_at():
    usage = {"input_tokens": 3, "output_tokens": 2}
    budget = len(protocol.done_parts("turn-0001", 0, "x" * 400_000, usage)[0]["text"])
    for length in (budget - 1, budget, budget + 1, 2 * budget - 1, 2 * budget, 2 * budget + 1):
        text = "x" * length
        at_zero = [p["text"] for p in protocol.done_parts("turn-0001", 0, text, usage)]
        for first_n in (1, 5, 10, 12_345, 10**9):
            assert [p["text"] for p in protocol.done_parts("turn-0001", first_n, text, usage)] == at_zero, (
                length, first_n)


def test_a_short_done_is_one_part():
    assert protocol.done_parts("turn-0001", 5, "Hi", {"total_tokens": 4}) == [
        {"turn": "turn-0001", "n": 5, "part": 0, "parts": 1, "text": "Hi", "usage": {"total_tokens": 4}}]
    empty = protocol.done_parts("turn-0001", 0, "", {})
    assert len(empty) == 1 and empty[0]["text"] == "" and empty[0]["parts"] == 1


GOOD = {
    protocol.JOIN: {"req": "req-0001", "invite": "inv", "secret": "s" * 43, "device": {"name": "Pixel"},
                    "inbox": "i" * 43, "sign": "g" * 43, "seal": "l" * 43, "mailbox": "https://m.example",
                    "token": "tk"},
    protocol.BOTS: {"req": "req-0001"},
    protocol.CLASSIC: {"req": "req-0001", "turn": "turn-0001", "chat": "new", "bot": "rei", "text": "hi",
                       "classic": "a" * 64},
    protocol.LIVE: {"req": "req-0001", "call": "call-0001", "bot": "rei", "classic": "a" * 64, "sdp": "v=0\r\n"},
    protocol.LIVE_ON: {"req": "req-0001", "call": "call-0001"},
    protocol.LIVE_END: {"req": "req-0001", "call": "call-0001"},
    protocol.LIVE_TURN: {"req": "req-0001", "turn": "turn-0001", "chat": "new", "bot": "rei", "text": "hi",
                         "classic": "a" * 64, "call": "call-0001", "delegation": "item_1"},
    protocol.CHATS: {"req": "req-0001", "bot": "rei"},
    protocol.PAGE: {"req": "req-0001", "chat": "sess_1", "before": 20},
    protocol.SEND: {"req": "req-0001", "turn": "turn-0001", "chat": "new", "bot": "rei", "text": "hi",
                    "retry_of": "turn-0000"},
    protocol.STOP: {"req": "req-0001", "turn": "turn-0001"},
    protocol.ANSWER: {"req": "req-0001", "turn": "turn-0001", "prompt": "p1", "choice": "once"},
    protocol.SYNC: {"req": "req-0001", "turn": "turn-0001", "after": -1},
    protocol.LEAVE: {"req": "req-0001"},
    protocol.UPLOAD: {"req": "req-0012", "upload": "20261219-" + "a" * 32, "name": "p.jpg", "size": 3,
                      "sha256": "b" * 64, "i": 0, "of": 1, "data": "YWJj"},
    protocol.ATTACH: {"req": "req-0013", "upload": "20261219-" + "a" * 32},
    protocol.FILE: {"req": "req-0014", "file": "f." + "0" * 32, "from": 0},
    protocol.PUSH: {"req": "req-0015", "relay_url": "https://push.milim.dev", "code": "ABCDE",
                    "installation_id": "inst", "e2e": {"kid": "0" * 32, "secret": "A" * 43}},
    protocol.PHONE_ANSWER: {"req": "req-0017", "ask": "a" * 32, "code": "denied"},
    protocol.REMINDERS: {"req": "req-0016", "do": "pause", "id": "0" * 16, "zone": "Europe/Paris"},
    protocol.RING: {"req": "req-0018", "id": "0" * 16 + ".1798322400", "did": "answer"},
    protocol.WATCH: {"req": "req-0017", "do": "invite", "owner": "Eric"},
}


@pytest.mark.parametrize("kind", sorted(GOOD))
def test_every_request_kind_parses_and_refuses_junk(kind):
    body = dict(GOOD[kind])
    assert protocol.parse_request(kind, body) == body
    assert protocol.parse_request(kind, {**body, "extra": 1}) == body
    for bad in ({k: v for k, v in body.items() if k != "req"}, {**body, "req": "x"}, "text", None, [body]):
        with pytest.raises(envelope.EnvelopeError) as raised:
            protocol.parse_request(kind, bad)
        assert raised.value.code == "malformed"
    if "chat" in body:
        with pytest.raises(envelope.EnvelopeError):
            protocol.parse_request(kind, {**body, "chat": "a/b"})


def test_request_kinds_are_the_guest_ones():
    assert protocol.KINDS_FROM_GUEST == frozenset(GOOD)


@pytest.mark.parametrize("bad", [{"classic": None}, {"classic": "short"}, {"classic": "z" * 64},
                                 {"files": []}, {"voice": {}}, {"retry_of": "turn-0000"}, {"bot": None}])
def test_classic_requires_binding_and_final_text_only(bad):
    with pytest.raises(envelope.EnvelopeError):
        protocol.parse_request(protocol.CLASSIC, {**GOOD[protocol.CLASSIC], **bad})


def test_answer_choice_is_at_most_2000_chars():
    body = dict(GOOD[protocol.ANSWER])
    assert protocol.parse_request(protocol.ANSWER, {**body, "choice": "x" * 2000})["choice"] == "x" * 2000
    with pytest.raises(envelope.EnvelopeError):
        protocol.parse_request(protocol.ANSWER, {**body, "choice": "x" * 2001})
    assert protocol.parse_request(protocol.ANSWER, {**body, "choice": "once"})["choice"] == "once"


def test_reply_ids_fit_the_mailbox():
    for req in ("req-0001", "A" * 64, "a_b-c" * 4):
        assert envelope.MESSAGE_ID.match(protocol.reply_id(req))
        assert protocol.reply_id(req) == f"r.{req}"
        for made, prefix in ((protocol.accept_id(req), "a"), (protocol.welcome_id(req), "w"),
                             (protocol.revoked_reply_id(req), "v")):
            assert envelope.MESSAGE_ID.match(made)
            assert made == f"{prefix}.{req}"
    for helper in (protocol.accept_id, protocol.welcome_id, protocol.revoked_reply_id):
        with pytest.raises(envelope.EnvelopeError):
            helper("bad req")


def test_send_with_new_chat_needs_a_bot():
    body = {"req": "req-0001", "turn": "turn-0001", "chat": "new", "text": "hi"}
    with pytest.raises(envelope.EnvelopeError):
        protocol.parse_request(protocol.SEND, body)
    assert protocol.parse_request(protocol.SEND, {**body, "chat": "sess_1"})["chat"] == "sess_1"


def test_owner_bodies():
    assert protocol.reply_body("req-0001", {"a": 1}) == {"req": "req-0001", "ok": True, "data": {"a": 1}}
    assert protocol.reply_body("req-0001", code="not_yours") == {"req": "req-0001", "ok": False, "code": "not_yours"}
    assert protocol.failed_body("turn-0001", 2, "lost", [{"name": "t", "state": "unknown"}])["tools"] == [
        {"name": "t", "state": "unknown"}]
    assert "tools" not in protocol.failed_body("turn-0001", 2, "lost")
    with pytest.raises(envelope.EnvelopeError):
        protocol.failed_body("turn-0001", 2, "lost", [{"name": "t", "state": "started"}])
    assert protocol.revoked_body() == {}
    assert protocol.bot_body("rei", "Rei") == {"id": "rei", "name": "Rei"}
    assert protocol.prompt_body("turn-0001", 1, "p1", "approval", "Run it?", ["once", "always", "deny"])["kind"] == "approval"
    assert protocol.welcome_body("req-0001", "g", "o", "tk", [protocol.bot_body("rei", "Rei")])["token"] == "tk"


def test_bot_ids_start_with_a_letter_or_digit():
    for bad in ("..", "-x", ".hidden", "a/b", ""):
        with pytest.raises(envelope.EnvelopeError):
            protocol.bot_body(bad, "Bot")
    assert protocol.bot_body("rei-2.x_y", "Bot")["id"] == "rei-2.x_y"


def test_sync_needs_an_after_and_a_retry_names_another_turn():
    sync = dict(GOOD[protocol.SYNC])
    assert protocol.parse_request(protocol.SYNC, {**sync, "after": 7})["after"] == 7
    for bad in (-2, True, 1.5, "3", None):
        with pytest.raises(envelope.EnvelopeError):
            protocol.parse_request(protocol.SYNC, {**sync, "after": bad})
    with pytest.raises(envelope.EnvelopeError):
        protocol.parse_request(protocol.SYNC, {k: v for k, v in sync.items() if k != "after"})
    with pytest.raises(envelope.EnvelopeError):
        protocol.parse_request(protocol.SYNC, {**sync, "turn": "short"})
    retry = dict(GOOD[protocol.SEND])
    for bad in ("x", "a/b" * 4, 12):
        with pytest.raises(envelope.EnvelopeError):
            protocol.parse_request(protocol.SEND, {**retry, "retry_of": bad})
    with pytest.raises(envelope.EnvelopeError):
        protocol.parse_request(protocol.SEND, {**retry, "retry_of": retry["turn"]})
    assert "retry_of" not in protocol.parse_request(protocol.SEND, {**retry, "retry_of": None})


# --- Stage 3: files, cards and notifications --------------------------------

_UPLOAD = "20261219-" + "a" * 32


def _chunk(i=0, of=2, size=100_000, data=b"x" * 10):
    import base64
    return {"req": "req_00000101", "upload": _UPLOAD, "name": "photo.jpg", "size": size,
            "sha256": "b" * 64, "i": i, "of": of, "data": base64.b64encode(data).decode()}


def test_upload_chunk_round_trips():
    body = _chunk()
    assert protocol.parse_request(protocol.UPLOAD, body) == body


def test_upload_refuses_a_chunk_past_of():
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.UPLOAD, _chunk(i=2))
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.UPLOAD, _chunk(of=3))  # of is ceil(size / CHUNK_BYTES)


def test_upload_refuses_a_chunk_over_chunk_bytes():
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.UPLOAD, _chunk(data=b"x" * (protocol.CHUNK_BYTES + 1)))


def test_attach_names_an_upload():
    body = {"req": "req_00000102", "upload": _UPLOAD}
    assert protocol.parse_request(protocol.ATTACH, body) == body
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.ATTACH, {"req": "req_00000102", "upload": "../x"})


def test_send_with_files_and_no_text():
    body = {"req": "req_00000103", "turn": "turn_00000101", "chat": "c1", "text": "",
            "files": [{"upload": _UPLOAD, "name": "photo.jpg"}]}
    assert protocol.parse_request(protocol.SEND, body)["files"] == body["files"]
    sent = protocol.parse_send(protocol.send_body("turn_00000101", "c1", "", files=[(_UPLOAD, "photo.jpg")]))
    assert sent.files == ((_UPLOAD, "photo.jpg"),) and sent.text == ""


def test_send_with_a_voice_message():
    voice = {"upload": _UPLOAD, "name": "voice.m4a", "words": "see you at seven"}
    body = {"req": "req_00000104", "turn": "turn_00000102", "chat": "c1", "text": "", "voice": voice}
    assert protocol.parse_request(protocol.SEND, body)["voice"] == voice
    sent = protocol.parse_send(protocol.send_body("turn_00000102", "c1", "", voice=(_UPLOAD, "voice.m4a", None)))
    assert sent.voice == (_UPLOAD, "voice.m4a", None)


def test_send_refuses_eleven_files():
    files = [{"upload": _UPLOAD, "name": f"p{i}.jpg"} for i in range(11)]
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.SEND, {"req": "req_00000105", "turn": "turn_00000103", "chat": "c1",
                                               "text": "hi", "files": files})


def test_send_refuses_empty_text_without_files():
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.SEND, {"req": "req_00000106", "turn": "turn_00000104", "chat": "c1",
                                               "text": ""})
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.send_body("turn_00000104", "c1", "")


def test_file_request_needs_an_offer_id():
    good = {"req": "req_00000107", "file": "f." + "0" * 32, "from": 0}
    assert protocol.parse_request(protocol.FILE, good) == good
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.FILE, {**good, "file": "f.abc"})
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.FILE, {**good, "from": -1})


def _push(**over):
    body = {"req": "req_00000108", "relay_url": "https://push.milim.dev", "code": "ABCDE-FGHIJ",
            "installation_id": "inst_1", "e2e": {"kid": "0" * 32, "secret": "A" * 43}}
    body.update(over)
    return body


def test_push_request_checks_the_key():
    assert protocol.parse_request(protocol.PUSH, _push()) == _push()
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.PUSH, _push(e2e={"kid": "0" * 31, "secret": "A" * 43}))
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.parse_request(protocol.PUSH, _push(e2e={"kid": "0" * 32, "secret": "A" * 42}))


def test_done_carries_files_and_cards_on_its_last_part_only():
    files = [protocol.file_entry("f." + "1" * 32, "chart.png", 1234, "image/png", "image")]
    cards = {"cards": [{"kind": "stat", "title": "Steps", "value": "9,000"}], "markdown": "Steps: 9,000"}
    parts = protocol.done_parts("turn_00000105", 0, "x" * 400_000, {"turns": 1}, files=files, cards=cards)
    assert len(parts) == 3
    assert [("files" in p, "cards" in p) for p in parts] == [(False, False), (False, False), (True, True)]
    assert parts[-1]["files"] == files and parts[-1]["cards"]["markdown"] == "Steps: 9,000"
    assert all(protocol.encoded_len(p) <= protocol.DONE_PART_BYTES for p in parts)
    one = protocol.done_body("turn_00000105", 0, "ok", {}, files=files, cards=cards)
    assert one["files"] == files and one["cards"] == cards


def test_file_entry_checks_its_kind():
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.file_entry("f." + "1" * 32, "a.bin", 1, "application/octet-stream", "blob")


def test_chunk_id_is_c_dot_req_dot_i():
    assert protocol.chunk_id("req_00000109", 3) == "c.req_00000109.3"
    body = protocol.chunk_body("req_00000109", 3, b"abc")
    assert body == {"req": "req_00000109", "i": 3, "data": "YWJj"}


def test_bot_avatar_is_an_offer_and_revision():
    avatar = {"file": "f." + "2" * 32, "revision": "png:1:2"}
    assert protocol.bot_body("furina", "Furina", avatar)["avatar"] == avatar
    with pytest.raises(protocol.room_envelope.EnvelopeError):
        protocol.bot_body("furina", "Furina", "png:1:2")


def test_a_welcome_names_the_owners_features():
    body = protocol.welcome_body("req_00000110", "g_mei", "Eric", "tok", [])
    assert body["features"] == ["files", "push", "reminders", "watch", "phone"]


@pytest.mark.parametrize("kind, change", [
    (protocol.LIVE, {"sdp": "offer"}), (protocol.LIVE, {"sdp": "v=0" + "a" * protocol.MAX_SDP}),
    (protocol.LIVE, {"classic": "A" * 64}), (protocol.LIVE, {"call": "x"}), (protocol.LIVE, {"bot": ""}),
    (protocol.LIVE_ON, {"call": None}), (protocol.LIVE_TURN, {"delegation": "a b"}), (protocol.LIVE_TURN, {"call": None}),
    (protocol.LIVE_TURN, {"files": []}), (protocol.LIVE_TURN, {"retry_of": "turn-0000"}), (protocol.LIVE_TURN, {"voice": None})])
def test_live_call_bodies_are_held_to_their_shape(kind, change):
    with pytest.raises(envelope.EnvelopeError):
        protocol.parse_request(kind, {**GOOD[kind], **change})
