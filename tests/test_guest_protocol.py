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
