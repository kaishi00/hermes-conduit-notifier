"""The guest protocol's cross-language vectors (tests/fixtures/guest_vectors.json).

The phone and the desktop port room_envelope, the mailbox's request signing
and guest.done's parts; their tests read this file. It must match what the
plugin makes today, and every envelope in it must open.
"""
import base64
import importlib.util
import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "guest_vectors.py"
FIXTURE = ROOT / "tests" / "fixtures" / "guest_vectors.json"


def _vectors_module():
    spec = importlib.util.spec_from_file_location("guest_vectors_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _b(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def test_guest_vectors_are_current():
    result = subprocess.run([sys.executable, str(SCRIPT), "check"], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_every_vector_envelope_opens():
    script = _vectors_module()
    envelope = script.room_envelope
    vectors = json.loads(FIXTURE.read_text(encoding="utf-8"))
    identities = {name: script.identity_from(keys) for name, keys in vectors["identities"].items()}
    assert vectors["envelopes"]
    for case in vectors["envelopes"]:
        recipient = identities[case["to"]]
        sender_sign = _b(case["sender_sign"]) if case["sender_sign"] else None
        opened = envelope.open_envelope(recipient, case["data"].encode("ascii"), sender_sign)
        assert opened.body == case["body"], case["kind"]
        assert opened.header.kind == case["kind"]


def test_every_refusal_vector_is_refused_with_its_code():
    script = _vectors_module()
    envelope = script.room_envelope
    vectors = json.loads(FIXTURE.read_text(encoding="utf-8"))
    identities = {name: script.identity_from(keys) for name, keys in vectors["identities"].items()}
    codes = set()
    for case in vectors["open_only"]:
        sender_sign = _b(case["sender_sign"]) if case["sender_sign"] else None
        try:
            envelope.open_envelope(identities[case["as"]], case["data"].encode("ascii"), sender_sign,
                                   now=case.get("now"))
        except envelope.EnvelopeError as exc:
            assert exc.code == case["code"]
            codes.add(exc.code)
        else:
            raise AssertionError(f"{case['code']} opened")
    assert codes == {"bad_signature", "bad_seal", "not_for_me", "wrong_sender", "malformed", "stale"}


def test_the_guest_vectors_card_is_a_real_schema_card():
    script = _vectors_module()
    vectors = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cards = [case["body"]["cards"]["cards"][0] for case in vectors["envelopes"]
             if case["kind"] == "guest.done" and case["body"].get("cards", {}).get("cards")]
    assert cards and cards[0]["type"] == "stats" and cards[0]["stats"][0]["label"] == "Steps"
    assert script.card_schema.normalize_card(cards[0]) == cards[0]
