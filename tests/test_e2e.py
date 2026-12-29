import importlib.util
import json
import os
import pathlib
import re
import sys
import time
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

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


e2e = _load("conduit_push.e2e", ROOT / "e2e.py")
client = _load("conduit_push.client", ROOT / "client.py")
api = _load("conduit_plugin_api_e2e", ROOT / "dashboard" / "plugin_api.py")

KID = "0123456789abcdef0123456789abcdef"
SECRET = bytes(range(32))
INSTALLATION = "11111111-2222-3333-4444-555555555555"
GATEWAY = "gw-1"


def _keys():
    return e2e.derive_keys(KID, SECRET)


def _state(**extra):
    state = {
        "relay_url": "https://relay",
        "credential": "c",
        "installation_id": INSTALLATION,
        "gateway_id": GATEWAY,
        "e2e": {"kid": KID, "secret": e2e.b64u(SECRET)},
    }
    state.update(extra)
    return state


def _clarify_event(question="Deploy to prod?", questions=None):
    decision = {"kind": "clarify", "request_id": "conduit-push-abc123def456", "question": question, "choices": ["Yes", "No"]}
    if questions is not None:
        decision["questions"] = questions
    return {
        "event_id": "input:0123456789abcdef",
        "type": "input.needed",
        "plugin_version": "0.5.0",
        "plugin_capabilities": ["e2e-v1"],
        "session_id": "sess-1",
        "profile": "default",
        "body": question,
        "decision": decision,
    }


# --- Keys ------------------------------------------------------------------


def test_keys_are_separate_per_direction_and_purpose():
    keys = _keys()
    assert len({keys.push, keys.answer, keys.meta, SECRET}) == 4


def test_known_answer_vector_matches_the_app():
    # Conduit's E2ETests.swift checks the same derivation with CryptoKit.
    keys = _keys()
    assert keys.push.hex() == _hkdf_hex(b"conduit-e2e-v1 push gateway-to-device")
    assert e2e.thread_token(keys, "sess-1") == e2e.thread_token(e2e.derive_keys(KID, SECRET), "sess-1")


def _hkdf_hex(info):
    import hashlib
    import hmac

    prk = hmac.new(e2e.SALT, SECRET, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest().hex()


def test_malformed_keys_are_refused():
    with pytest.raises(e2e.E2EError):
        e2e.derive_keys("XYZ", SECRET)
    with pytest.raises(e2e.E2EError):
        e2e.derive_keys(KID, b"short")


# --- Push envelopes ----------------------------------------------------------


def test_sealed_event_hides_content_and_round_trips():
    keys = _keys()
    event = _clarify_event()
    sealed = e2e.seal_event(event, keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    wire = json.dumps(sealed)
    # "Yes" in its quotes: three letters alone turn up in the ciphertext by chance now and then.
    for secret_text in ("Deploy to prod?", "sess-1", "default", '"Yes"'):
        assert secret_text not in wire
    assert sealed["type"] == "input.needed"
    assert sealed["event_id"] == sealed["e2e"]["msg"]
    assert sealed["event_id"] != event["event_id"]
    assert sealed["clarify"] == {"request_id": "conduit-push-abc123def456", "qids": [], "card": True}
    assert sealed["plugin_version"] == "0.5.0"
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["body"] == "Deploy to prod?"
    assert inner["decision"]["choices"] == ["Yes", "No"]
    assert inner["session_id"] == "sess-1"


def test_a_sealed_call_request_carries_its_call_inside():
    keys = _keys()
    event = {
        "event_id": "call:0123456789abcdef01234567",
        "type": "call.requested",
        "session_id": "rt-1",
        "title": "Hermes wants to talk",
        "body": "Check the server finished.",
        "call": {"id": "0123456789abcdef01234567", "kind": "done", "title": "Check the server", "session_ids": ["rt-1", "st-1"]},
    }
    sealed = e2e.seal_event(event, keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    assert "Check the server" not in json.dumps(sealed)
    assert "call" not in sealed
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["call"]["title"] == "Check the server"
    assert inner["call"]["session_ids"] == ["rt-1", "st-1"]


def test_a_test_call_keeps_ring_watch_false_outside_the_envelope():
    keys = _keys()
    event = {"event_id": "call:0123456789abcdef01234567", "type": "call.requested", "ring_watch": False,
             "call": {"id": "0123456789abcdef01234567", "kind": "done", "session_ids": ["conduit-test-call"]}}
    sealed = e2e.seal_event(event, keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    assert sealed["ring_watch"] is False
    assert e2e.content_free(event, keys)["ring_watch"] is False
    assert "ring_watch" not in e2e.content_free({**event, "ring_watch": True}, keys)
    assert "ring_watch" not in e2e.content_free({**event, "type": "response.ready"}, keys)


def test_a_redacted_sealed_test_call_still_keeps_ring_watch_false():
    events = sys.modules["conduit_push.events"]
    keys = _keys()
    event = {"event_id": "call:0123456789abcdef01234567", "type": "call.requested", "ring_watch": False,
             "title": "Hermes wants to talk", "body": "This is a test call.",
             "call": {"id": "0123456789abcdef01234567", "kind": "done", "session_ids": ["conduit-test-call"]}}
    redacted = events.redact_event(event)
    assert redacted["ring_watch"] is False
    assert "ring_watch" not in events.redact_event({**event, "ring_watch": True})
    sealed = e2e.seal_event(redacted, keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    assert sealed["ring_watch"] is False


ROOM = {"link": "Lk3x9QwZ2b1c", "id": "conduit-0123abcd", "name": "Zoo trip", "from": "Furina"}


def _invite(**changes):
    return {"event_id": "room-invite:0123456789abcdef0123456789abcdef", "type": "room.invite",
            "title": "Furina invited you to Zoo trip", "body": "Choose which of your agents join, or decline.",
            "title_label": "room.invite", "room": dict(ROOM), **changes}


def test_a_sealed_room_invite_carries_its_room_inside():
    keys = _keys()
    sealed = e2e.seal_event(_invite(), keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    wire = json.dumps(sealed)
    for shown in ROOM.values():
        assert shown not in wire, shown
    assert "room" not in sealed
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["room"] == ROOM


def test_a_room_invite_too_big_to_seal_whole_keeps_only_its_rooms_ids():
    keys = _keys()
    event = _invite(title=os.urandom(3000).hex(), room={**ROOM, "name": os.urandom(60).hex()})
    sealed = e2e.seal_event(event, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert len(sealed["e2e"]["ct"]) <= e2e.MAX_CT_CHARS
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner == {"room": {"link": ROOM["link"], "id": ROOM["id"]}}


def test_a_content_free_room_invite_carries_only_its_rooms_ids():
    outgoing = e2e.content_free(_invite())
    assert outgoing["room"] == {"link": ROOM["link"], "id": ROOM["id"]}
    assert "title" not in outgoing and "body" not in outgoing
    assert "room" not in e2e.content_free(_invite(room={**ROOM, "link": "bad link"}))
    assert "room" not in e2e.content_free({**_invite(), "type": "input.needed"})


def _room_reply(**changes):
    # hermes-conduit#2064: a reply in a room this Hermes hosts opens the room.
    return {"event_id": "response:0123456789abcdef0123456789abcdef", "type": "response.ready", "session_id": "s",
            "title": "Zoo trip", "body": "Lions at 3.", "title_label": "response.ready", "room": {"id": "conduit-1"},
            **changes}


def test_a_sealed_room_reply_carries_its_rooms_id_inside():
    keys = _keys()
    sealed = e2e.seal_event(_room_reply(), keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    assert "conduit-1" not in json.dumps(sealed) and "room" not in sealed
    assert e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)["room"] == {"id": "conduit-1"}


def test_a_room_reply_too_big_to_seal_whole_or_unsealable_keeps_its_rooms_id():
    keys = _keys()
    for kind in ("response.ready", "turn.failed"):
        sealed = e2e.seal_event(_room_reply(type=kind, title=os.urandom(3000).hex()), keys,
                                installation_id=INSTALLATION, gateway_id=GATEWAY)
        inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
        assert inner == {"session_id": "s", "room": {"id": "conduit-1"}}, kind
        assert e2e.content_free(_room_reply(type=kind))["room"] == {"id": "conduit-1"}, kind
    assert "room" not in e2e.content_free(_room_reply(room={"id": "bad/id"}))


def test_the_short_preview_is_the_body_every_push_had():
    # A deliberate copy (e2e can't import events): held equal here.
    from events import BODY_MAX  # noqa: PLC0415
    assert e2e.SHORT_BODY == BODY_MAX


def test_a_long_reply_that_does_not_fit_keeps_the_short_preview():
    # hermes-conduit issue 3607: a reply's push says up to 1000 characters;
    # one that won't seal whole goes with the 500 every push had, not the
    # generic banner.
    keys = _keys()
    body = os.urandom(3000).hex()
    sealed = e2e.seal_event(_room_reply(body=body), keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["body"] == body[:e2e.SHORT_BODY]
    assert inner["title"] == "Zoo trip" and inner["room"] == {"id": "conduit-1"}


@pytest.mark.parametrize("tamper", [
    lambda s: s.__setitem__("type", "approval.needed"),
    lambda s: s["e2e"].__setitem__("tok", "0" * 16),
    lambda s: s["e2e"].__setitem__("iat", s["e2e"]["iat"] + 1),
    lambda s: s["e2e"].__setitem__("msg", "input:" + "0" * 32),
    lambda s: s["e2e"].__setitem__("req", "conduit-push-000000000000"),
])
def test_relay_visible_fields_are_bound_to_the_ciphertext(tamper):
    keys = _keys()
    sealed = e2e.seal_event(_clarify_event(), keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    tamper(sealed)
    with pytest.raises(e2e.E2EError):
        e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)


def test_an_envelope_cannot_move_to_another_pairing():
    keys = _keys()
    sealed = e2e.seal_event(_clarify_event(), keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    with pytest.raises(e2e.E2EError):
        e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id="gw-2")


def test_an_oversized_card_is_dropped_and_marked_undeliverable():
    keys = _keys()
    questions = [
        {"qid": f"q{i}", "question": os.urandom(200).hex(), "choices": [os.urandom(30).hex() for _ in range(8)], "multi_select": False}
        for i in range(8)
    ]
    sealed = e2e.seal_event(_clarify_event(questions=questions), keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert len(sealed["e2e"]["ct"]) <= e2e.MAX_CT_CHARS
    assert sealed["clarify"]["card"] is False
    assert sealed["clarify"]["qids"] == [f"q{i}" for i in range(8)]
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert "decision" not in inner
    assert inner["session_id"] == "sess-1"


def test_compressible_content_is_compressed():
    keys = _keys()
    event = _clarify_event(question="all work and no play " * 20)
    sealed = e2e.seal_event(event, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert sealed["e2e"]["z"] == 1
    assert e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)["body"] == event["body"]


# --- Client egress -----------------------------------------------------------


def _capture(monkeypatch, state):
    sent = []
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append(kwargs["payload"]) or {})
    monkeypatch.setattr(client, "load_state", lambda: state)
    return sent


def test_unprovisioned_pairings_keep_plaintext(monkeypatch):
    state = _state()
    del state["e2e"]
    sent = _capture(monkeypatch, state)
    client.send_now(_clarify_event())
    assert sent[0]["body"] == "Deploy to prod?"
    assert "e2e" not in sent[0]


def test_provisioned_pairings_always_encrypt(monkeypatch):
    sent = _capture(monkeypatch, _state())
    client.send_now(_clarify_event())
    assert "Deploy to prod?" not in json.dumps(sent[0])
    assert "e2e" in sent[0]


def test_redaction_still_applies_before_encryption(monkeypatch):
    sent = _capture(monkeypatch, _state(redact_content=True, redact_key="k"))
    client.send_now(_clarify_event())
    inner = e2e.open_event(sent[0], _keys(), installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert "body" not in inner
    assert inner["decision"]["question"] != "Deploy to prod?"


def test_a_broken_key_never_falls_back_to_plaintext(monkeypatch, tmp_path):
    sent = _capture(monkeypatch, _state(e2e={"kid": KID, "secret": "not-base64!"}))
    saved = []
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")
    monkeypatch.setattr(client, "_write_state", lambda value, path: saved.append(value))
    client.send_now(_clarify_event())
    assert len(saved) == 1  # the local re-keying key, minted once
    assert set(sent[0]) == {"event_id", "type", "plugin_version", "plugin_capabilities"}
    assert "Deploy" not in json.dumps(sent[0])


def test_missing_crypto_never_falls_back_to_plaintext(monkeypatch, tmp_path):
    state = _state()
    sent = _capture(monkeypatch, state)
    saved = []
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")
    monkeypatch.setattr(client, "_write_state", lambda value, path: saved.append(value))

    def unavailable(*args, **kwargs):
        raise e2e.E2EError("the cryptography package is not available")

    monkeypatch.setattr(e2e, "keys_from_state", unavailable)
    event = _clarify_event()
    client.send_now(event)
    assert set(sent[0]) == {"event_id", "type", "plugin_version", "plugin_capabilities"}
    # The plain digest never reaches the relay: re-keyed with the local key.
    assert sent[0]["event_id"] != event["event_id"]
    assert sent[0]["event_id"].startswith("input:")
    assert state["redact_key"] and saved == [state]


@pytest.mark.parametrize("record", [{}, [], ""])
def test_an_empty_key_record_fails_closed(monkeypatch, record):
    sent = _capture(monkeypatch, _state(e2e=record, redact_key="k"))
    client.send_now(_clarify_event())
    assert set(sent[0]) == {"event_id", "type", "plugin_version", "plugin_capabilities"}
    assert "Deploy" not in json.dumps(sent[0])
    status = {"status": "answered", "answer": "Yes"}
    assert client.opened_answers(status, _state(e2e=record), "conduit-push-abc123def456") == {"status": "rejected"}


def test_a_stale_state_write_keeps_the_provisioned_key(monkeypatch, tmp_path):
    path = tmp_path / "conduit-push.json"
    monkeypatch.setattr(client, "state_path", lambda: path)
    stale = _state()
    del stale["e2e"]
    path.write_text(json.dumps(_state()))
    # A hook that loaded the state before the key arrived writes it back.
    client.save_state(dict(stale, redact_content=True))
    stored = json.loads(path.read_text())
    assert stored["e2e"] == _state()["e2e"] and stored["redact_content"] is True
    # A new pairing doesn't inherit the old pairing's key.
    client.save_state(dict(stale, installation_id="other"))
    assert "e2e" not in json.loads(path.read_text())


def test_ciphertext_cap_matches_the_relay():
    # The relay refuses anything larger: relay/src/server.mjs E2E_MAX_CT_CHARS
    # for notifications, relay/src/live-activities.mjs MAX_SEALED_CT_CHARS for
    # a start's sealed card details. The whole number, so 26_000 isn't 2600.
    for name, constant in (("server.mjs", "E2E_MAX_CT_CHARS"), ("live-activities.mjs", "MAX_SEALED_CT_CHARS")):
        source = (ROOT / "relay" / "src" / name).read_text()
        found = re.search(rf"\b{constant} = ([0-9_]+);", source)
        assert found, f"{constant} in {name}"
        assert int(found.group(1).replace("_", "")) == e2e.MAX_CT_CHARS, f"{constant} in {name}"


def test_client_and_dashboard_agree_on_the_kid_shape():
    assert api.pairing._E2E_KID.pattern == e2e.KID_PATTERN.pattern


def test_a_stale_write_never_replaces_a_newer_key(monkeypatch, tmp_path):
    path = tmp_path / "conduit-push.json"
    monkeypatch.setattr(client, "state_path", lambda: path)
    newer = _state(e2e={"kid": "b" * 32, "secret": e2e.b64u(SECRET), "created_at": "2026-10-06T21:00:00Z"})
    path.write_text(json.dumps(newer))
    stale = _state(e2e={"kid": KID, "secret": e2e.b64u(SECRET), "created_at": "2026-10-06T20:00:00Z"})
    client.save_state(dict(stale, redact_content=True))
    stored = json.loads(path.read_text())
    assert stored["e2e"]["kid"] == "b" * 32 and stored["redact_content"] is True


def test_client_and_dashboard_lock_the_same_file(tmp_path):
    path = tmp_path / "conduit-push.json"
    assert client.state_lock_path(path) == api.pairing._pairing_state_lock_path(path)


def test_an_answer_that_is_not_text_is_an_e2e_error():
    keys = _keys()
    aad = e2e.answer_aad(kid=KID, installation_id=INSTALLATION, gateway_id=GATEWAY,
                         request_id="conduit-push-abc123def456", question_id="")
    nonce = bytes(12)
    sealed = e2e._aead(keys.answer).encrypt(nonce, b"\xff\xfe", aad)
    answer = f"e2e1.{KID}.{e2e.b64u(nonce)}.{e2e.b64u(sealed)}"
    with pytest.raises(e2e.E2EError):
        e2e.open_answer(answer, keys, installation_id=INSTALLATION, gateway_id=GATEWAY,
                        request_id="conduit-push-abc123def456", question_id="")


@pytest.mark.parametrize("data,z", [(b"\xff\xfe", 0), (b"[1]", 0), (b"\x00\x01garbage", 1)])
def test_unpack_reports_bad_payloads_as_e2e_errors(data, z):
    with pytest.raises(e2e.E2EError):
        e2e.unpack(data, z)


def test_unpack_rejects_a_truncated_deflate_stream():
    import zlib

    compressor = zlib.compressobj(wbits=-15)
    packed = compressor.compress(json.dumps({"title": "x" * 200}).encode()) + compressor.flush()
    with pytest.raises(e2e.E2EError):
        e2e.unpack(packed[: len(packed) // 2], 1)


def test_plugin_hello_stays_plain(monkeypatch):
    sent = _capture(monkeypatch, _state())
    hello = {"event_id": "plugin.hello:0.5.0", "type": "plugin.hello", "plugin_version": "0.5.0"}
    client.send_now(hello)
    assert sent[0] == hello


# --- Clarify answers ---------------------------------------------------------


def _answer(text, question_id="", request_id="conduit-push-abc123def456", keys=None):
    return e2e.seal_answer(text, keys or _keys(), installation_id=INSTALLATION, gateway_id=GATEWAY,
                           request_id=request_id, question_id=question_id)


def test_sealed_answers_open_for_their_request():
    status = {"status": "answered", "answer": _answer("Yes")}
    assert client.opened_answers(status, _state(), "conduit-push-abc123def456") == {"status": "answered", "answer": "Yes"}


def test_sealed_batch_answers_open_per_question():
    status = {"status": "answered", "answers": {"q0": _answer("Red", "q0"), "q1": _answer("Blue", "q1")}, "remaining": []}
    opened = client.opened_answers(status, _state(), "conduit-push-abc123def456")
    assert opened["answers"] == {"q0": "Red", "q1": "Blue"}


def test_a_rejected_batch_poll_keeps_the_answers_the_phone_sealed():
    # hermes-conduit#2683: one unsealed answer refuses the poll, not the
    # batch's sealed ones, which the clarify loop hands to Hermes.
    status = {"status": "pending", "answers": {"q0": _answer("Red", "q0"), "q1": "Blue"}, "remaining": ["q2"]}
    assert client.opened_answers(status, _state(), "conduit-push-abc123def456") == {
        "status": "rejected", "answers": {"q0": "Red"}}


@pytest.mark.parametrize("status", [
    {"status": "answered", "answer": "sealed?"},
    {"status": "pending", "answers": {"q0": "sealed?"}, "remaining": []},
], ids=["single", "batch"])
def test_an_unreadable_key_refuses_the_answer(status):
    # hermes-conduit#2692: a key read that raises fails closed, a refused
    # poll, rather than an error the clarify loop would keep polling past.
    broken = _state(e2e={"kid": KID, "secret": "!!!"})
    assert client.opened_answers(status, broken, "conduit-push-abc123def456") == {"status": "rejected"}


def test_a_batch_answer_moved_to_another_question_is_refused_on_the_retry():
    # hermes-conduit#2692: the per-question retry binds each answer to its
    # own question too, so q1's answer under q0 stays out.
    status = {"status": "pending", "answers": {"q0": _answer("Blue", "q1"), "q1": "Red"}, "remaining": []}
    assert client.opened_answers(status, _state(), "conduit-push-abc123def456") == {"status": "rejected"}


# A sealed answer is random each time it's made, so the ids are fixed:
# pytest-xdist's workers must collect the same test ids.
@pytest.mark.parametrize("answer", [
    "Yes",  # plaintext from a relay or an old client
    _answer("Yes", request_id="conduit-push-000000000000"),  # replayed from another request
    _answer("Yes", question_id="q1"),  # moved to another question
    _answer("Yes", keys=e2e.derive_keys("f" * 32, bytes(32))),  # another key
], ids=["plaintext", "other-request", "other-question", "other-key"])
def test_answers_not_sealed_for_this_request_are_rejected(answer):
    status = {"status": "answered", "answer": answer}
    assert client.opened_answers(status, _state(), "conduit-push-abc123def456") == {"status": "rejected"}


def test_answers_pass_through_for_unprovisioned_pairings():
    state = _state()
    del state["e2e"]
    status = {"status": "answered", "answer": "Yes"}
    assert client.opened_answers(status, state, "conduit-push-abc123def456") == status


def test_pending_polls_are_untouched():
    status = {"status": "pending", "remaining": ["q0"]}
    assert client.opened_answers(status, _state(), "conduit-push-abc123def456") == status


# --- Dashboard provisioning ----------------------------------------------------


@pytest.fixture()
def state_file(tmp_path, monkeypatch):
    path = tmp_path / "conduit-push.json"
    path.write_text(json.dumps({"credential": "c", "installation_id": INSTALLATION, "gateway_id": GATEWAY, "relay_url": "https://relay"}))
    monkeypatch.setattr(api.core, "_pairing_state_path", lambda: path)
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: __import__("contextlib").nullcontext())
    api.pairing._e2e_limiter._mints.clear()
    return path


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _body(**extra):
    body = {"installation_id": INSTALLATION, "gateway_id": GATEWAY, "kid": KID, "secret": e2e.b64u(SECRET)}
    body.update(extra)
    return body


def test_status_reports_the_pairing_without_a_key(state_file):
    response = _http().get(f"{BASE}/e2e")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "paired": True, "installation_id": INSTALLATION, "gateway_id": GATEWAY, "e2e": None, "previous_kid": None, "rotate": False, "rotate_without_overlap": False, "rotate_suites": [], "crypto": True, "relay_rejected": False, "relay_blocked": False, "main": True, "devices": [{"installation_id": INSTALLATION, "gateway_id": GATEWAY, "device_name": None, "paired_at": None, "main": True, "relay_rejected": False}]}


def test_provisioning_stores_the_key_owner_only_and_never_returns_it(state_file):
    response = _http().post(f"{BASE}/e2e", json=_body())
    assert response.status_code == 200
    assert response.json() == {"ok": True, "kid": KID}
    stored = json.loads(state_file.read_text())
    assert stored["e2e"]["kid"] == KID
    assert stored["e2e"]["secret"] == e2e.b64u(SECRET)
    assert stored["credential"] == "c"
    assert oct(state_file.stat().st_mode & 0o777) == "0o600"
    status = _http().get(f"{BASE}/e2e").json()
    assert status["e2e"] == {"kid": KID, "created_at": stored["e2e"]["created_at"], "suite": "handover"}
    assert status["rotate"] is False and status["previous_kid"] is None
    assert e2e.b64u(SECRET) not in json.dumps(status)


def test_status_reports_an_unusable_key_as_none(state_file):
    state = json.loads(state_file.read_text())
    state["e2e"] = {"kid": KID, "secret": "broken"}
    state_file.write_text(json.dumps(state))
    assert _http().get(f"{BASE}/e2e").json()["e2e"] is None


@pytest.mark.parametrize("extra,code", [
    ({"installation_id": "other"}, 409),
    ({"gateway_id": "gw-2"}, 409),
    ({"kid": "ABC"}, 400),
    ({"secret": e2e.b64u(bytes(16))}, 400),
    ({"secret": None}, 400),
])
def test_provisioning_refuses_other_pairings_and_bad_keys(state_file, extra, code):
    response = _http().post(f"{BASE}/e2e", json=_body(**extra))
    assert response.status_code == code
    assert "e2e" not in json.loads(state_file.read_text())


def test_provisioning_needs_a_pairing(state_file):
    state_file.unlink()
    assert _http().post(f"{BASE}/e2e", json=_body()).status_code == 409
    assert _http().get(f"{BASE}/e2e").json() == {"ok": True, "paired": False, "crypto": True}


def test_provisioning_is_rate_limited(state_file):
    http = _http()
    codes = [http.post(f"{BASE}/e2e", json=_body()).status_code for _ in range(api.pairing.E2E_LIMIT + 1)]
    assert codes[-1] == 429


@pytest.mark.parametrize("outgoing", [{}, {"e2e": None}, {"e2e": "x"}, {"e2e": []},
    {"e2e": {"msg": "m", "iat": 1, "tok": "t", "z": 0, "n": "not base64!", "ct": "AA"}}, {"e2e": {"msg": "m"}}, {"e2e": {"msg": "m", "iat": "x", "tok": "t", "z": 0, "n": "AA", "ct": "AA"}}])
def test_open_event_reports_malformed_envelopes_as_e2e_errors(outgoing):
    with pytest.raises(e2e.E2EError):
        e2e.open_event(outgoing, _keys(), installation_id=INSTALLATION, gateway_id=GATEWAY)


def test_the_title_label_and_chat_title_ride_inside_the_envelope():
    keys = _keys()
    event = {
        "event_id": "approval:1",
        "type": "approval.needed",
        "session_id": "sess-1",
        "title": "Approval needed · Quarterly numbers",
        "title_label": "approval.needed",
        "session_title": "Quarterly numbers",
        "headline": "Numbers are in",
    }
    sealed = e2e.seal_event(event, keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    assert "Quarterly numbers" not in json.dumps(sealed) and "Numbers are in" not in json.dumps(sealed)
    assert "title_label" not in sealed and "session_title" not in sealed
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["title_label"] == "approval.needed"
    assert inner["session_title"] == "Quarterly numbers"
    assert inner["headline"] == "Numbers are in"



def test_a_pulse_replys_level_rides_beside_the_envelope_and_private_only_inside(monkeypatch):
    keys = _keys()
    event = {"event_id": "response:1", "type": "response.ready", "session_id": "sess-1", "title": "Pulse",
             "body": "Pulse has something for you.", "title_label": "pulse.followup", "level": "time-sensitive",
             "private": True, "pulse_due": 2}
    sealed = e2e.seal_event(event, keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    assert sealed["level"] == "time-sensitive" and "private" not in sealed and "pulse_due" not in sealed
    opened = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert opened["private"] is True and opened["pulse_due"] == 2
    for other in ({**event, "level": "critical"}, {**event, "type": "turn.failed"}):
        assert "level" not in e2e.seal_event(other, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    stripped = e2e.content_free(event, keys)
    assert stripped["level"] == "time-sensitive" and "private" not in stripped
    # Not provisioned yet: plaintext, whose body is already the private copy,
    # never says `private`.
    state = _state()
    del state["e2e"]
    sent = _capture(monkeypatch, state)
    client.send_now(event)
    assert (sent[0]["level"], sent[0]["body"]) == ("time-sensitive", "Pulse has something for you.")
    assert "private" not in sent[0] and "pulse_due" not in sent[0]

# --- Key rotation --------------------------------------------------------------

NEW_KID = "fedcba9876543210fedcba9876543210"
NEW_SECRET = bytes(range(32, 64))
ROTATION_VECTOR = "3e1d41576dbc23aae71465d40df6185ddc2dedef720e3f6da49a767b2f89b1fd"
THIRD_KID = "00112233445566778899aabbccddeeff"
THIRD_SECRET = bytes(range(64, 96))


def _new_keys():
    return e2e.derive_keys(NEW_KID, NEW_SECRET)


@pytest.fixture()
def client_state(state_file, monkeypatch):
    """client reads and writes state_file. load_state is patched too: other
    test modules replace it on the shared module."""
    monkeypatch.setattr(client, "state_path", lambda: state_file)
    monkeypatch.setattr(client, "load_state", lambda: json.loads(state_file.read_text()) if state_file.exists() else None)
    return state_file


def test_rotation_constants_match_the_dashboard():
    assert api.pairing.E2E_KEY_MAX_AGE_S == e2e.KEY_MAX_AGE_S
    assert api.pairing.E2E_PREVIOUS_KEY_GRACE_S == e2e.PREVIOUS_KEY_GRACE_S
    assert api.pairing._E2E_TIME_FORMAT == e2e.KEY_TIME_FORMAT


def test_a_new_key_keeps_the_old_one_for_answers(state_file):
    http = _http()
    assert http.post(f"{BASE}/e2e", json=_body()).status_code == 200
    assert http.post(f"{BASE}/e2e", json=_body(kid=NEW_KID, secret=e2e.b64u(NEW_SECRET))).status_code == 200
    stored = json.loads(state_file.read_text())
    assert stored["e2e"]["kid"] == NEW_KID
    assert stored["e2e_previous"]["kid"] == KID and stored["e2e_previous"]["retired_at"]
    status = http.get(f"{BASE}/e2e").json()
    assert status["e2e"]["kid"] == NEW_KID and status["previous_kid"] == KID
    assert e2e.b64u(SECRET) not in json.dumps(status)
    # Pushes use the new key; answers open with either.
    assert client.build_outgoing(_clarify_event(), stored)["e2e"]["kid"] == NEW_KID
    old = {"status": "answered", "answer": _answer("Yes")}
    new = {"status": "answered", "answer": _answer("No", keys=_new_keys())}
    assert client.opened_answers(old, stored, "conduit-push-abc123def456")["answer"] == "Yes"
    assert client.opened_answers(new, stored, "conduit-push-abc123def456")["answer"] == "No"


def test_resending_the_same_key_is_not_a_rotation(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    http.post(f"{BASE}/e2e", json=_body())
    assert "e2e_previous" not in json.loads(state_file.read_text())


def test_the_previous_key_stops_opening_answers_after_the_grace_period():
    retired = e2e.key_time("2026-10-01T00:00:00Z")
    state = _state(e2e={"kid": NEW_KID, "secret": e2e.b64u(NEW_SECRET), "created_at": "2026-10-01T00:00:00Z"},
                   e2e_previous={"kid": KID, "secret": e2e.b64u(SECRET), "retired_at": "2026-10-01T00:00:00Z"})
    assert [k.kid for k in e2e.answer_keys(state, now=retired + e2e.PREVIOUS_KEY_GRACE_S - 1)] == [NEW_KID, KID]
    assert [k.kid for k in e2e.answer_keys(state, now=retired + e2e.PREVIOUS_KEY_GRACE_S)] == [NEW_KID]
    expired = dict(state, e2e_previous=dict(state["e2e_previous"], retired_at="2020-01-01T00:00:00Z"))
    status = {"status": "answered", "answer": _answer("Yes")}
    assert client.opened_answers(status, expired, "conduit-push-abc123def456") == {"status": "rejected"}


def test_an_answer_with_a_forged_kid_is_still_rejected():
    state = _state(e2e_previous={"kid": NEW_KID, "secret": e2e.b64u(NEW_SECRET),
                                 "retired_at": time.strftime(e2e.KEY_TIME_FORMAT, time.gmtime())})
    forged = _answer("Yes", keys=e2e.derive_keys(NEW_KID, bytes(32)))
    assert client.opened_answers({"status": "answered", "answer": forged}, state,
                                 "conduit-push-abc123def456") == {"status": "rejected"}


def test_status_asks_for_a_rotation_when_the_key_is_old(state_file):
    state = json.loads(state_file.read_text())
    state["e2e"] = {"kid": KID, "secret": e2e.b64u(SECRET), "created_at": "2020-01-01T00:00:00Z"}
    state_file.write_text(json.dumps(state))
    assert _http().get(f"{BASE}/e2e").json()["rotate"] is True
    fresh = time.strftime(e2e.KEY_TIME_FORMAT, time.gmtime())
    assert e2e.rotation_due(dict(state, e2e=dict(state["e2e"], created_at=fresh))) is False
    assert e2e.rotation_due(dict(state, e2e=dict(state["e2e"], created_at="2020-01-01T00:00:00Z"))) is True


def test_a_host_request_asks_for_a_rotation_until_the_new_key_arrives(state_file, client_state):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    assert http.get(f"{BASE}/e2e").json()["rotate"] is False
    assert client.request_key_rotation() is True
    assert http.get(f"{BASE}/e2e").json()["rotate"] is True
    assert client.e2e_status(client.load_state())["rotate_requested"] is True
    http.post(f"{BASE}/e2e", json=_body(kid=NEW_KID, secret=e2e.b64u(NEW_SECRET)))
    stored = json.loads(state_file.read_text())
    assert "rotate_requested_at" not in stored and stored["e2e_previous"]["kid"] == KID
    assert http.get(f"{BASE}/e2e").json()["rotate"] is False


def test_a_rotation_without_overlap_drops_the_old_key(state_file, client_state):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    http.post(f"{BASE}/e2e", json=_body(kid=NEW_KID, secret=e2e.b64u(NEW_SECRET)))
    assert client.request_key_rotation(without_overlap=True) is True
    assert "e2e_previous" not in json.loads(state_file.read_text())
    assert http.get(f"{BASE}/e2e").json()["rotate_without_overlap"] is True
    assert client.e2e_status(client.load_state())["rotate_without_overlap"] is True
    http.post(f"{BASE}/e2e", json=_body(kid=THIRD_KID, secret=e2e.b64u(THIRD_SECRET)))
    stored = json.loads(state_file.read_text())
    assert stored["e2e"]["kid"] == THIRD_KID and "e2e_previous" not in stored
    assert "rotate_without_overlap" not in stored
    assert http.get(f"{BASE}/e2e").json()["rotate_without_overlap"] is False


def test_a_rotation_cannot_bring_back_the_key_it_replaced(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    http.post(f"{BASE}/e2e", json=_body(kid=NEW_KID, secret=e2e.b64u(NEW_SECRET)))
    # A delayed retry of the old key's handover.
    assert http.post(f"{BASE}/e2e", json=_body()).status_code == 409
    stored = json.loads(state_file.read_text())
    assert stored["e2e"]["kid"] == NEW_KID and stored["e2e_previous"]["kid"] == KID


def test_status_deletes_a_replaced_key_after_its_overlap(state_file):
    state = json.loads(state_file.read_text())
    state["e2e"] = {"kid": NEW_KID, "secret": e2e.b64u(NEW_SECRET), "created_at": "2026-10-01T00:00:00Z"}
    state["e2e_previous"] = {"kid": KID, "secret": e2e.b64u(SECRET), "retired_at": "2020-01-01T00:00:00Z"}
    state_file.write_text(json.dumps(state))
    assert _http().get(f"{BASE}/e2e").json()["previous_kid"] is None
    assert "e2e_previous" not in json.loads(state_file.read_text())


def test_a_rotation_needs_a_key(state_file, client_state):
    assert client.request_key_rotation() is False


def test_a_stale_write_keeps_the_rotation_that_happened_meanwhile(monkeypatch, tmp_path):
    path = tmp_path / "conduit-push.json"
    monkeypatch.setattr(client, "state_path", lambda: path)
    previous = {"kid": KID, "secret": e2e.b64u(SECRET), "retired_at": "2026-10-06T21:00:00Z"}
    path.write_text(json.dumps(_state(e2e={"kid": NEW_KID, "secret": e2e.b64u(NEW_SECRET),
                                           "created_at": "2026-10-06T21:00:00Z"}, e2e_previous=previous)))
    stale = _state(e2e={"kid": KID, "secret": e2e.b64u(SECRET), "created_at": "2026-10-06T20:00:00Z"},
                   rotate_requested_at="2026-10-06T19:00:00Z")
    client.save_state(stale)
    stored = json.loads(path.read_text())
    assert stored["e2e"]["kid"] == NEW_KID and stored["e2e_previous"] == previous
    assert "rotate_requested_at" not in stored


def test_a_stale_write_from_the_same_second_keeps_the_stored_key(monkeypatch, tmp_path):
    path = tmp_path / "conduit-push.json"
    monkeypatch.setattr(client, "state_path", lambda: path)
    same_second = "2026-10-06T21:00:00Z"
    path.write_text(json.dumps(_state(e2e={"kid": NEW_KID, "secret": e2e.b64u(NEW_SECRET), "created_at": same_second})))
    client.save_state(_state(e2e={"kid": KID, "secret": e2e.b64u(SECRET), "created_at": same_second}))
    assert json.loads(path.read_text())["e2e"]["kid"] == NEW_KID
    # The same key written back keeps the caller's own fields.
    client.save_state(_state(e2e={"kid": NEW_KID, "secret": e2e.b64u(NEW_SECRET), "created_at": same_second},
                             rotate_requested_at=same_second))
    assert json.loads(path.read_text())["rotate_requested_at"] == same_second


def test_a_plain_rotation_after_one_without_overlap_keeps_the_overlap(state_file, client_state):
    _http().post(f"{BASE}/e2e", json=_body())
    assert client.request_key_rotation(without_overlap=True) is True
    assert client.request_key_rotation() is True
    assert "rotate_without_overlap" not in json.loads(state_file.read_text())


def test_the_same_key_id_with_another_secret_is_refused(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    assert http.post(f"{BASE}/e2e", json=_body(secret=e2e.b64u(NEW_SECRET))).status_code == 409
    stored = json.loads(state_file.read_text())
    assert stored["e2e"]["secret"] == e2e.b64u(SECRET) and "e2e_previous" not in stored


# --- Inline rotation -------------------------------------------------------------


def _rotate(http, suite, keys=None, kid_new=NEW_KID):
    keys = keys or _keys()
    request, pending = e2e.start_rotation(keys, installation_id=INSTALLATION, gateway_id=GATEWAY, suite=suite,
                                          kid_new=kid_new)
    return request, pending, http.post(f"{BASE}/e2e/rotate", json=request)


_PQ = pytest.param(e2e.SUITE_PQ, marks=pytest.mark.skipif(
    e2e.SUITE_PQ not in e2e.rotate_suites(), reason="this cryptography build has no ML-KEM"))


def test_a_host_without_ml_kem_offers_x25519_only(state_file, monkeypatch):
    monkeypatch.setattr(api.pairing, "_e2e_suites_value", None)
    monkeypatch.setattr(e2e, "rotate_suites", lambda: [e2e.SUITE_CLASSICAL])
    monkeypatch.setattr(api.pairing, "_e2e_module", lambda: e2e)
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    assert http.get(f"{BASE}/e2e").json()["rotate_suites"] == [e2e.SUITE_CLASSICAL]
    assert _rotate(http, e2e.SUITE_PQ)[2].status_code == 400
    assert _rotate(http, e2e.SUITE_CLASSICAL)[2].status_code == 200


@pytest.mark.parametrize("suite", [_PQ, e2e.SUITE_CLASSICAL])
def test_an_inline_rotation_derives_the_same_secret_on_both_sides(state_file, suite):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    assert suite in http.get(f"{BASE}/e2e").json()["rotate_suites"]
    request, pending, response = _rotate(http, suite)
    assert response.status_code == 200, response.text
    reply = response.json()["rotation"]
    secret = e2e.finish_rotation(reply, _keys(), SECRET, pending, installation_id=INSTALLATION, gateway_id=GATEWAY)
    stored = json.loads(state_file.read_text())
    assert stored["e2e"]["kid"] == NEW_KID and stored["e2e"]["suite"] == suite
    assert e2e.unb64u(stored["e2e"]["secret"]) == secret
    assert stored["e2e_previous"]["kid"] == KID
    # The new secret never crossed the wire.
    assert stored["e2e"]["secret"] not in json.dumps(request) + response.text
    status = http.get(f"{BASE}/e2e").json()
    assert status["e2e"]["suite"] == suite and status["previous_kid"] == KID and status["rotate"] is False
    # Pushes use the new key; answers sealed with the old one still open.
    assert client.build_outgoing(_clarify_event(), stored)["e2e"]["kid"] == NEW_KID
    old = {"status": "answered", "answer": _answer("Yes")}
    assert client.opened_answers(old, stored, "conduit-push-abc123def456")["answer"] == "Yes"


def test_a_retried_rotation_gets_the_same_reply(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    request, pending, first = _rotate(http, e2e.SUITE_CLASSICAL)
    again = http.post(f"{BASE}/e2e/rotate", json=request)
    assert again.status_code == 200 and again.json() == first.json()
    secret = e2e.finish_rotation(again.json()["rotation"], _keys(), SECRET, pending,
                                 installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert e2e.unb64u(json.loads(state_file.read_text())["e2e"]["secret"]) == secret


NEWER_KID = "00112233445566778899aabbccddeeff"


def test_a_new_attempt_after_a_lost_reply_rotates_from_the_key_the_phone_holds(state_file):
    """The reply to a rotation is lost and the phone restarts: it still holds
    only the old key and starts over with a new kid_new and fresh shares.
    The host must not answer with the stored reply (made for the other
    request, the phone can never open it) but rotate again from the old key."""
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    first_request, _, first = _rotate(http, e2e.SUITE_CLASSICAL)
    assert first.status_code == 200
    request, pending, response = _rotate(http, e2e.SUITE_CLASSICAL, kid_new=NEWER_KID)
    assert response.status_code == 200, response.text
    reply = response.json()["rotation"]
    assert reply != first.json()["rotation"] and reply["kid_new"] == NEWER_KID
    secret = e2e.finish_rotation(reply, _keys(), SECRET, pending, installation_id=INSTALLATION, gateway_id=GATEWAY)
    stored = json.loads(state_file.read_text())
    assert stored["e2e"]["kid"] == NEWER_KID and e2e.unb64u(stored["e2e"]["secret"]) == secret
    # The key the phone never got is gone; the one it holds still opens answers.
    assert stored["e2e_previous"]["kid"] == KID and NEW_KID not in json.dumps(stored)
    # A resend of this attempt gets the same reply.
    again = http.post(f"{BASE}/e2e/rotate", json=request)
    assert again.status_code == 200 and again.json() == response.json()
    # The first attempt, arriving late, must not undo the key the phone took.
    late = http.post(f"{BASE}/e2e/rotate", json=first_request)
    assert late.status_code == 409 and "already answered" in late.json()["detail"]
    assert json.loads(state_file.read_text())["e2e"]["kid"] == NEWER_KID


def test_starting_over_keeps_the_old_keys_retirement_time(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    _rotate(http, e2e.SUITE_CLASSICAL)
    state = json.loads(state_file.read_text())
    # A day ago, so the old key is still in its grace period whatever the date.
    retired = time.strftime(e2e.KEY_TIME_FORMAT, time.gmtime(time.time() - 24 * 3600))
    state["e2e_previous"]["retired_at"] = retired
    state_file.write_text(json.dumps(state))
    assert _rotate(http, e2e.SUITE_CLASSICAL, kid_new=NEWER_KID)[2].status_code == 200
    assert json.loads(state_file.read_text())["e2e_previous"]["retired_at"] == retired


def test_starting_over_cannot_reuse_the_key_id_it_replaces(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    _rotate(http, e2e.SUITE_CLASSICAL)
    # Same kid_new, fresh shares: one key id would name two secrets.
    response = _rotate(http, e2e.SUITE_CLASSICAL)[2]
    assert response.status_code == 409
    assert json.loads(state_file.read_text())["e2e"]["kid"] == NEW_KID


def test_a_rotation_cannot_reuse_the_retired_keys_id(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    _rotate(http, e2e.SUITE_CLASSICAL)
    keys = e2e.derive_keys(NEW_KID, e2e.unb64u(json.loads(state_file.read_text())["e2e"]["secret"]))
    # start_rotation only refuses the current kid; the host also guards the
    # retired one, whose answers may still be in flight.
    assert _rotate(http, e2e.SUITE_CLASSICAL, keys=keys, kid_new=KID)[2].status_code == 409
    assert json.loads(state_file.read_text())["e2e"]["kid"] == NEW_KID


def test_a_hand_edited_request_digest_is_not_a_server_error(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    request, _, _ = _rotate(http, e2e.SUITE_CLASSICAL)
    state = json.loads(state_file.read_text())
    state["e2e_previous"]["rotate_request"] = "é"
    state_file.write_text(json.dumps(state))
    assert http.post(f"{BASE}/e2e/rotate", json=request).status_code == 409


def test_a_request_sealed_with_an_expired_replaced_key_is_refused(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    _rotate(http, e2e.SUITE_CLASSICAL)
    state = json.loads(state_file.read_text())
    state["e2e_previous"]["retired_at"] = "2020-01-01T00:00:00Z"
    state_file.write_text(json.dumps(state))
    response = _rotate(http, e2e.SUITE_CLASSICAL, kid_new=NEWER_KID)[2]
    assert response.status_code == 409
    assert json.loads(state_file.read_text())["e2e"]["kid"] == NEW_KID


def test_a_request_sealed_with_a_key_replaced_by_a_handover_is_refused(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    http.post(f"{BASE}/e2e", json=_body(kid=NEW_KID, secret=e2e.b64u(NEW_SECRET)))
    response = _rotate(http, e2e.SUITE_CLASSICAL, kid_new=NEWER_KID)[2]
    assert response.status_code == 409
    assert json.loads(state_file.read_text())["e2e"]["kid"] == NEW_KID


def test_a_tampered_rotation_reply_is_refused(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    _, pending, response = _rotate(http, e2e.SUITE_CLASSICAL)
    reply = response.json()["rotation"]
    ct = reply["sealed"]["ct"]
    reply["sealed"]["ct"] = ct[:-2] + ("AA" if not ct.endswith("AA") else "BB")
    with pytest.raises(e2e.E2EError):
        e2e.finish_rotation(reply, _keys(), SECRET, pending, installation_id=INSTALLATION, gateway_id=GATEWAY)


@pytest.mark.parametrize("suite, kid_new", [("rsa", NEW_KID), (e2e.SUITE_CLASSICAL, KID), (e2e.SUITE_CLASSICAL, "x")])
def test_the_device_side_refuses_a_malformed_rotation(suite, kid_new):
    with pytest.raises(e2e.E2EError):
        e2e.start_rotation(_keys(), installation_id=INSTALLATION, gateway_id=GATEWAY, suite=suite, kid_new=kid_new)


@pytest.mark.parametrize("change", ["other_key", "other_pairing", "tampered", "same_kid", "unknown_suite"])
def test_rotation_requests_not_sealed_by_the_paired_phone_are_refused(state_file, change):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    keys = e2e.derive_keys(KID, NEW_SECRET) if change == "other_key" else _keys()
    request, _ = e2e.start_rotation(keys, installation_id=INSTALLATION, gateway_id=GATEWAY,
                                    suite=e2e.SUITE_CLASSICAL, kid_new=NEW_KID)
    if change == "same_kid":
        # A phone can't build this through start_rotation (it refuses), so
        # seal it by hand: the host must refuse it on its own.
        inner = {"kid_new": KID, "suite": e2e.SUITE_CLASSICAL, "xpub": e2e.b64u(bytes([9]) * 32)}
        request["sealed"] = e2e._seal_json(keys.answer, inner, e2e.rotate_request_aad(
            kid=KID, installation_id=INSTALLATION, gateway_id=GATEWAY, suite=e2e.SUITE_CLASSICAL))
    if change == "other_pairing":
        request["gateway_id"] = "gw-2"
    if change == "tampered":
        request["sealed"]["ct"] = request["sealed"]["ct"][:-2] + ("AA" if not request["sealed"]["ct"].endswith("AA") else "BB")
    if change == "unknown_suite":
        request["suite"] = "rsa"
    response = http.post(f"{BASE}/e2e/rotate", json=request)
    assert response.status_code in (400, 409)
    stored = json.loads(state_file.read_text())
    assert stored["e2e"]["kid"] == KID and "e2e_previous" not in stored


def test_a_suite_downgrade_in_transit_is_refused(state_file):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    request, _ = e2e.start_rotation(_keys(), installation_id=INSTALLATION, gateway_id=GATEWAY,
                                    suite=e2e.SUITE_PQ, kid_new=NEW_KID)
    request["suite"] = e2e.SUITE_CLASSICAL
    assert http.post(f"{BASE}/e2e/rotate", json=request).status_code == 409


def test_rotation_needs_a_key(state_file):
    request, _ = e2e.start_rotation(_keys(), installation_id=INSTALLATION, gateway_id=GATEWAY,
                                    suite=e2e.SUITE_CLASSICAL, kid_new=NEW_KID)
    assert _http().post(f"{BASE}/e2e/rotate", json=request).status_code == 409


def test_an_inline_rotation_after_a_host_request_skips_the_overlap_when_asked(state_file, client_state):
    http = _http()
    http.post(f"{BASE}/e2e", json=_body())
    assert client.request_key_rotation(without_overlap=True) is True
    assert http.get(f"{BASE}/e2e").json()["rotate"] is True
    _, _, response = _rotate(http, e2e.SUITE_CLASSICAL)
    assert response.status_code == 200
    stored = json.loads(state_file.read_text())
    assert "e2e_previous" not in stored and "rotate_requested_at" not in stored
    assert http.get(f"{BASE}/e2e").json()["rotate"] is False


def test_the_rotation_request_fits_the_route(state_file):
    request, _ = e2e.start_rotation(_keys(), installation_id=INSTALLATION, gateway_id=GATEWAY,
                                    suite=e2e.SUITE_PQ, kid_new=NEW_KID)
    assert len(json.dumps(request).encode()) < api.pairing.E2E_MAX_BODY_BYTES


def test_rotation_derivation_vector():
    # Shared with ConduitTests/NotificationE2ETests.swift: the phone derives
    # the same secret from the same exchange.
    info = e2e.rotation_info(kid=KID, kid_new=NEW_KID, installation_id=INSTALLATION, gateway_id=GATEWAY,
                             suite=e2e.SUITE_PQ, ek=bytes(range(16)), xpub=bytes(32), host_xpub=bytes([1]) * 32,
                             ct=bytes(range(8)))
    secret = e2e.rotated_secret(ss_pq=bytes([2]) * 32, ss_x=bytes([3]) * 32, old_secret=SECRET, info=info)
    assert secret.hex() == ROTATION_VECTOR


def test_classical_rotation_vector():
    """tests/rotation_classical_vector.json is a real classical (X25519-only)
    rotation: the request a phone with that fixed private key sends and the
    reply answer_rotation gave it. ConduitTests/NotificationE2ETests.swift
    opens the same reply on iOS 17 to 25 and must reach the same secret."""
    from cryptography.hazmat.primitives.asymmetric import x25519

    vector = json.loads((ROOT / "tests" / "rotation_classical_vector.json").read_text(encoding="utf-8"))
    keys = e2e.derive_keys(vector["kid"], e2e.unb64u(vector["secret"]))
    old_secret = e2e.unb64u(vector["secret"])
    ids = {"installation_id": vector["installation_id"], "gateway_id": vector["gateway_id"]}
    # The host still opens the recorded request.
    assert e2e.answer_rotation(vector["request"], keys, old_secret, **ids).kid_new == vector["kid_new"]
    x_priv = x25519.X25519PrivateKey.from_private_bytes(e2e.unb64u(vector["device_x25519_private"]))
    inner = {"kid_new": vector["kid_new"], "suite": e2e.SUITE_CLASSICAL,
             "xpub": e2e.b64u(x_priv.public_key().public_bytes_raw())}
    secret = e2e.finish_rotation(vector["reply"], keys, old_secret, (x_priv, None, inner), **ids)
    assert e2e.b64u(secret) == vector["new_secret"]


def test_status_still_answers_when_pruning_cannot_write(state_file, monkeypatch):
    state = json.loads(state_file.read_text())
    state["e2e"] = {"kid": NEW_KID, "secret": e2e.b64u(NEW_SECRET), "created_at": "2026-10-01T00:00:00Z"}
    state["e2e_previous"] = {"kid": KID, "secret": e2e.b64u(SECRET), "retired_at": "2020-01-01T00:00:00Z"}
    state_file.write_text(json.dumps(state))

    def read_only(*_args, **_kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(api.pairing, "_save_pairing_state", read_only)
    response = _http().get(f"{BASE}/e2e")
    assert response.status_code == 200 and response.json()["previous_kid"] is None


def test_a_pairing_that_never_rotates_keeps_working(state_file):
    """A key from before 0.71 (no created_at), with a phone that never
    rotates it: pushes stay sealed with it and its answers open, however
    long it's kept. Rotation is only ever asked for, never forced."""
    state = json.loads(state_file.read_text())
    state["e2e"] = {"kid": KID, "secret": e2e.b64u(SECRET)}
    state_file.write_text(json.dumps(state))
    status = _http().get(f"{BASE}/e2e").json()
    assert status["e2e"]["kid"] == KID and status["rotate"] is True
    stored = json.loads(state_file.read_text())
    assert stored["e2e"] == {"kid": KID, "secret": e2e.b64u(SECRET)}
    assert client.build_outgoing(_clarify_event(), stored)["e2e"]["kid"] == KID
    answered = {"status": "answered", "answer": _answer("Yes")}
    assert client.opened_answers(answered, stored, "conduit-push-abc123def456")["answer"] == "Yes"


def test_a_slot_threads_a_sealed_push_by_the_slot_and_never_shows_it():
    # #1579: two runs of one job (two chats) share the phone's slot; the
    # relay sees only the keyed token.
    keys = _keys()
    base = {"type": "response.ready", "plugin_version": "0.5.0", "profile": "default", "body": "News."}
    runs = [e2e.seal_event({**base, "event_id": f"response:{n}", "session_id": f"cron_daily_2026103{n}_120000",
                            "slot": "abcdef0123456789"}, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
            for n in (0, 1)]
    chat = e2e.seal_event({**base, "event_id": "response:2", "session_id": "cron_daily_20261030_120000"}, keys,
                          installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert runs[0]["e2e"]["tok"] == runs[1]["e2e"]["tok"] == e2e.thread_token(keys, "slot:abcdef0123456789")
    assert chat["e2e"]["tok"] != runs[0]["e2e"]["tok"]
    assert "slot" not in runs[0] and "slot" not in e2e.open_event(runs[0], keys, installation_id=INSTALLATION, gateway_id=GATEWAY)


def test_a_compressed_chats_sealed_pushes_thread_by_its_first_session():
    # hermes-conduit#3607: after a compression the chat's pushes keep its token.
    keys = _keys()
    base = {"type": "response.ready", "plugin_version": "0.5.0", "profile": "default", "body": "News."}
    before = e2e.seal_event({**base, "event_id": "response:1", "session_id": "s0"}, keys,
                            installation_id=INSTALLATION, gateway_id=GATEWAY)
    after = e2e.seal_event({**base, "event_id": "response:2", "session_id": "s1", "chat": "s0"}, keys,
                           installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert before["e2e"]["tok"] == after["e2e"]["tok"]
    assert "chat" not in after


def test_redaction_keys_a_slot_so_a_guessed_key_cant_be_checked(monkeypatch):
    # #1579: under `redact on` the relay gets the slot keyed with the local
    # secret, still the same for every push in it.
    state = _state(redact_content=True, redact_key="k")
    del state["e2e"]
    sent = _capture(monkeypatch, state)
    slot = sys.modules["conduit_push.events"].slot_token("key:default:report")
    for n in (1, 2):
        client.send_now({"event_id": f"response:{n}", "type": "response.ready", "session_id": f"s{n}", "slot": slot})
    assert sent[0]["slot"] == sent[1]["slot"] != slot
    assert len(sent[0]["slot"]) == 16


def test_a_plaintext_slot_is_keyed_even_without_redaction(monkeypatch):
    state = _state(redact_key="k")
    del state["e2e"]
    sent = _capture(monkeypatch, state)
    slot = sys.modules["conduit_push.events"].slot_token("key:default:report")
    client.send_now({"event_id": "response:3", "type": "response.ready", "session_id": "s", "slot": slot, "body": "Hi"})
    assert sent[0]["slot"] != slot and len(sent[0]["slot"]) == 16
    assert sent[0]["body"] == "Hi"


def test_a_slot_that_cant_be_keyed_still_lets_the_push_go(monkeypatch):
    state = _state()
    del state["e2e"]
    sent = _capture(monkeypatch, state)

    def unwritable(_state):
        raise OSError("read-only profile")
    monkeypatch.setattr(client, "_redact_key", unwritable)
    slot = sys.modules["conduit_push.events"].slot_token("cron:default:daily")
    client.send_now({"event_id": "response:4", "type": "response.ready", "session_id": "s", "slot": slot, "body": "Hi"})
    assert sent[0]["body"] == "Hi" and "slot" not in sent[0]


# --- A host whose clock runs ahead (#524) -------------------------------------


@pytest.fixture
def relay_clock():
    client._relay_clock_ahead.clear()
    client._relay_clock_warned.clear()
    yield
    client._relay_clock_ahead.clear()
    client._relay_clock_warned.clear()


def _http_date(epoch):
    from email.utils import formatdate

    return formatdate(epoch, usegmt=True)


def test_a_host_ahead_of_the_relay_seals_by_the_relays_clock(relay_clock, caplog):
    state = _state()
    now = 1_800_000_000.0
    assert client.sealing_time(state, now=now) == now
    # 90 minutes ahead: past the phone's hour, inside the old relay's two.
    with caplog.at_level("WARNING", logger="hermes.plugins.conduit_push"):
        client._note_relay_clock("https://relay/v1/events", {"Date": _http_date(now - 90 * 60)}, now=now)
        client._note_relay_clock("https://relay/v1/events", {"Date": _http_date(now - 90 * 60)}, now=now)
    assert client.sealing_time(state, now=now) == now - 90 * 60
    assert [record.getMessage() for record in caplog.records if "90 minutes ahead" in record.getMessage()] != []
    assert sum("ahead of the Conduit relay" in record.getMessage() for record in caplog.records) == 1
    # Another relay's clock says nothing about this one.
    assert client.sealing_time(_state(relay_url="https://other"), now=now) == now


@pytest.mark.parametrize("ahead", [-3 * 60 * 60, -30, 0, 30])
def test_a_host_on_time_or_behind_keeps_its_own_clock(relay_clock, ahead):
    # Only ever earlier: a later iat would let an envelope open for longer.
    now = 1_800_000_000.0
    client._note_relay_clock("https://relay/v1/events", {"Date": _http_date(now - ahead)}, now=now)
    assert client.sealing_time(_state(), now=now) == now


def test_a_host_behind_the_relay_says_so_once(relay_clock, caplog):
    now = 1_800_000_000.0
    with caplog.at_level("WARNING", logger="hermes.plugins.conduit_push"):
        for _ in range(2):
            client._note_relay_clock("https://relay/v1/events", {"Date": _http_date(now + 20 * 60)}, now=now)
    assert sum("20 minutes behind the Conduit relay" in record.getMessage() for record in caplog.records) == 1


@pytest.mark.parametrize("headers", [
    None, {}, {"Date": "not a date"}, {"Date": ""},
    # Zone unknown: it would be read in this host's zone.
    {"Date": "Thu, 15 Jan 2027 08:00:00 -0000"},
    # A day or more off is a wrong header, not a clock that drifted.
    {"Date": _http_date(time.time() - 3 * 24 * 60 * 60)},
    {"Date": _http_date(time.time() + 3 * 24 * 60 * 60)},
])
def test_an_answer_without_a_usable_date_changes_nothing(relay_clock, headers):
    client._note_relay_clock("https://relay/v1/events", headers)
    assert client._relay_clock_ahead == {}


def test_a_refusal_for_a_clock_ahead_is_sealed_again_by_the_relays_clock(relay_clock, monkeypatch):
    ahead = 90 * 60
    sent = []

    def relay(url, **kwargs):
        sent.append(kwargs["payload"])
        iat = kwargs["payload"]["e2e"]["iat"]
        if iat > time.time() - ahead + 60 * 60:
            client._note_relay_clock(url, {"Date": _http_date(time.time() - ahead)})
            raise client.RelayRejected(400, "e2e_clock_ahead")
        return {}

    monkeypatch.setattr(client, "request_json", relay)
    monkeypatch.setattr(client, "load_state", lambda: _state())
    client.send_now(_clarify_event())
    assert len(sent) == 2
    assert abs(sent[1]["e2e"]["iat"] - (time.time() - ahead)) <= 5
    inner = e2e.open_event(sent[1], _keys(), installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["body"] == "Deploy to prod?"


def test_a_clock_refusal_is_sealed_again_after_the_hosts_clock_was_set_right(relay_clock, monkeypatch):
    # Sealed while an hour and a half fast; by the refusal the clock is right.
    sent = []

    def relay(url, **kwargs):
        sent.append(kwargs["payload"])
        if len(sent) == 1:
            client._note_relay_clock(url, {"Date": _http_date(time.time())})
            raise client.RelayRejected(400, "e2e_clock_ahead")
        return {}

    monkeypatch.setattr(client, "request_json", relay)
    monkeypatch.setattr(client, "load_state", lambda: _state())
    client.send_now(_clarify_event())
    assert len(sent) == 2
    assert abs(sent[1]["e2e"]["iat"] - time.time()) <= 5


def test_a_clock_refusal_without_a_date_is_not_retried(relay_clock, monkeypatch):
    sent = []

    def relay(url, **kwargs):
        sent.append(kwargs["payload"])
        raise client.RelayRejected(400, "e2e_clock_ahead")

    monkeypatch.setattr(client, "request_json", relay)
    monkeypatch.setattr(client, "load_state", lambda: _state())
    with pytest.raises(client.RelayRejected):
        client.send_now(_clarify_event())
    assert len(sent) == 1
    assert client.push_failure_reason(client.RelayRejected(400, "e2e_clock_ahead")).startswith("This host's clock")


def test_the_corrupt_probe_is_sealed_again_too(relay_clock, monkeypatch):
    ahead = 90 * 60
    sent = []

    def relay(url, **kwargs):
        sent.append(kwargs["payload"])
        if len(sent) == 1:
            client._note_relay_clock(url, {"Date": _http_date(time.time() - ahead)})
            raise client.RelayRejected(400, "e2e_clock_ahead")
        return {}

    monkeypatch.setattr(client, "request_json", relay)
    monkeypatch.setattr(client, "load_state", lambda: _state())
    client.post_event(lambda paired: client.build_outgoing(_clarify_event(), paired))
    assert len(sent) == 2
    assert abs(sent[1]["e2e"]["iat"] - (time.time() - ahead)) <= 5


def test_the_relays_date_is_read_from_its_answers_and_refusals(relay_clock, monkeypatch):
    import email.message
    import io
    import urllib.error

    now = time.time()
    headers = email.message.Message()
    headers["Date"] = _http_date(now - 2 * 60 * 60)

    class Response(io.BytesIO):
        status = 200

        def __init__(self):
            super().__init__(b"{}")
            self.headers = headers

    class Opener:
        def __init__(self, refuse):
            self.refuse = refuse

        def open(self, request, timeout):
            if self.refuse:
                raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", headers,
                                             io.BytesIO(b'{"error":"e2e_clock_ahead"}'))
            return Response()

    monkeypatch.setattr(client, "_opener", Opener(False))
    client.request_json("https://relay/v1/meta", method="GET")
    assert abs(client._relay_clock_ahead["https://relay"] - 2 * 60 * 60) <= 5
    client._relay_clock_ahead.clear()
    monkeypatch.setattr(client, "_opener", Opener(True))
    with pytest.raises(client.RelayRejected) as refused:
        client.request_json("https://relay/v1/events", method="POST", payload={})
    assert refused.value.detail == "e2e_clock_ahead"
    assert abs(client._relay_clock_ahead["https://relay"] - 2 * 60 * 60) <= 5

    # A bare refusal is something in front of the relay: its Date isn't the relay's.
    client._relay_clock_ahead.clear()

    class Edge:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", headers, io.BytesIO(b""))

    monkeypatch.setattr(client, "_opener", Edge())
    with pytest.raises(client.RelayRejected):
        client.request_json("https://relay/v1/events", method="POST", payload={})
    assert client._relay_clock_ahead == {}


# --- An approval's command (hermes-conduit issue 3548) -------------------------


def _approval_event(command="rm -rf build", description="Clear the build cache"):
    events = _load("conduit_push.events", ROOT / "events.py")
    return {
        "event_id": "approval:0123456789abcdef",
        "type": "approval.needed",
        "plugin_version": "0.5.0",
        "plugin_capabilities": ["e2e-v1", "approval-push-answers"],
        "session_id": "sess-1",
        "profile": "default",
        "body": description,
        "decision": events.sanitize_decision(events.approval_decision(
            session_key="sess-1", description=description, command=command)),
    }


def test_an_approvals_command_travels_sealed_with_its_sha():
    import hashlib

    keys = _keys()
    sealed = client.build_outgoing(_approval_event(), _state())
    assert "rm -rf build" not in json.dumps(sealed)
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["decision"]["command"] == "rm -rf build"
    assert inner["decision"]["command_sha"] == hashlib.sha256(b"rm -rf build").hexdigest()


def test_a_plaintext_pairing_never_sends_an_approvals_command():
    state = _state()
    state.pop("e2e")
    outgoing = client.build_outgoing(_approval_event(), state)
    assert outgoing["decision"]["session_key"] == "sess-1"
    assert "command" not in outgoing["decision"] and "command_sha" not in outgoing["decision"]
    assert "rm -rf build" not in json.dumps(outgoing)


def test_redacting_drops_an_approvals_command_on_a_sealed_pairing_too():
    keys = _keys()
    sealed = client.build_outgoing(_approval_event(), _state(redact_content=True, redact_key="k" * 64))
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert "command" not in inner["decision"] and "command_sha" not in inner["decision"]


def test_a_command_too_big_for_the_push_leaves_the_card_without_it(monkeypatch):
    keys = _keys()
    event = _approval_event(command=os.urandom(300).hex())
    without = {**event, "decision": {key: value for key, value in event["decision"].items()
                                     if key not in ("command", "command_sha")}}

    def size(sealing):
        return len(e2e.seal_event(sealing, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)["e2e"]["ct"])

    # Room for the card, but not for the command beside it.
    monkeypatch.setattr(e2e, "MAX_CT_CHARS", (size(without) + size(event)) // 2)
    sealed = e2e.seal_event(event, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["decision"]["session_key"] == "sess-1" and inner["decision"]["choices"] == ["once", "deny"]
    assert "command" not in inner["decision"] and "command_sha" not in inner["decision"]


def _confirm_event(text="Tool: github.merge\nRepo: conduit"):
    return {
        "event_id": "present:prompt-0001", "type": "phone.changes", "plugin_version": "9.9.9",
        "plugin_capabilities": ["e2e-v1"], "profile": "coder", "mode": "alert",
        "title": "Allow github.merge?", "body": "Tool: github.merge",
        "confirm": {"id": "prompt-0001", "title": "Allow github.merge?", "text": text},
    }


def _opened(outgoing):
    return e2e.open_event(outgoing, _keys(), installation_id=INSTALLATION, gateway_id=GATEWAY)


def test_a_confirm_prompt_travels_only_sealed():
    # hermes-conduit issue 5409.
    sealed = client.build_outgoing(_confirm_event(), _state())
    assert "prompt-0001" not in json.dumps(sealed) and "conduit" not in json.dumps(sealed["type"])
    assert _opened(sealed)["confirm"] == _confirm_event()["confirm"]
    plain = _state()
    plain.pop("e2e")
    assert "confirm" not in client.build_outgoing(_confirm_event(), plain)
    redacted = client.build_outgoing(_confirm_event(), _state(redact_content=True, redact_key="k" * 64))
    assert _opened(redacted)["confirm"] == {"id": "prompt-0001"}


def test_a_confirm_prompt_too_big_for_the_push_keeps_its_id(monkeypatch):
    event = _confirm_event(os.urandom(300).hex())
    bare = {**event, "confirm": {"id": "prompt-0001"}}

    def size(sealing):
        return len(e2e.seal_event(sealing, _keys(), installation_id=INSTALLATION, gateway_id=GATEWAY)["e2e"]["ct"])

    monkeypatch.setattr(e2e, "MAX_CT_CHARS", (size(bare) + size(event)) // 2)
    inner = _opened(e2e.seal_event(event, _keys(), installation_id=INSTALLATION, gateway_id=GATEWAY))
    assert inner["confirm"] == {"id": "prompt-0001"} and inner["body"] == "Tool: github.merge"


FEED = {"id": "f_0123456789ab", "report": "r_0123456789abcdef", "name": "Backups", "severity": "critical"}


def _feed_report(**changes):
    return {"event_id": "feed-report:0123456789abcdef0123456789abcdef", "type": "feed.report", "profile": "work",
            "title": "Backups", "body": "Backup failed on nas", "title_label": "feed.report", "level": "active",
            "feed": dict(FEED), **changes}


def test_a_sealed_feed_report_carries_its_feed_inside_and_threads_by_the_feed():
    keys = _keys()
    sealed = e2e.seal_event(_feed_report(), keys, installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    wire = json.dumps(sealed)
    # The body by a phrase: a short word can turn up by chance in the sealed base64.
    for shown in ("Backups", "failed on nas", FEED["id"], FEED["report"]):
        assert shown not in wire, shown
    assert sealed["level"] == "active", "the level routes beside the envelope"
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner["feed"] == FEED and inner["title"] == "Backups"
    other = e2e.seal_event(_feed_report(event_id="feed-report:fedcba9876543210fedcba9876543210",
                                        feed={**FEED, "report": "r_fedcba9876543210"}), keys,
                           installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    assert other["e2e"]["tok"] == sealed["e2e"]["tok"], "one thread per feed"
    elsewhere = e2e.seal_event(_feed_report(feed={**FEED, "id": "f_ba9876543210"}), keys,
                               installation_id=INSTALLATION, gateway_id=GATEWAY, now=1_760_000_000)
    assert elsewhere["e2e"]["tok"] != sealed["e2e"]["tok"]


def test_a_feed_report_too_big_to_seal_whole_keeps_its_ids():
    keys = _keys()
    sealed = e2e.seal_event(_feed_report(title=os.urandom(3000).hex()), keys, installation_id=INSTALLATION,
                            gateway_id=GATEWAY)
    inner = e2e.open_event(sealed, keys, installation_id=INSTALLATION, gateway_id=GATEWAY)
    assert inner == {"profile": "work", "feed": {"id": FEED["id"], "report": FEED["report"]}}


def test_a_content_free_feed_report_carries_only_its_ids():
    outgoing = e2e.content_free(_feed_report())
    assert outgoing["feed"] == {"id": FEED["id"], "report": FEED["report"]} and outgoing["level"] == "active"
    assert "title" not in outgoing and "body" not in outgoing
    assert "feed" not in e2e.content_free(_feed_report(feed={**FEED, "id": "bad"}))
    assert "feed" not in e2e.content_free({**_feed_report(), "type": "response.ready"})
