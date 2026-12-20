#!/usr/bin/env python3
"""Writes or checks tests/fixtures/guest_vectors.json: the guest protocol as
the plugin makes it, for the phone's and the desktop's ports to test against.

    python3 scripts/guest_vectors.py write   # regenerate the file
    python3 scripts/guest_vectors.py check   # exit 1 when it's stale

Everything that is fresh each time in real use (keys, ephemeral keys,
nonces, times) is fixed here, so the file is the same on every run. The keys
are test keys: nothing real is sealed to them.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import pathlib
import sys
import types
from typing import Optional

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "guest_vectors.json"


def _load(name: str, path: pathlib.Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg
if "hermes_constants" not in sys.modules:  # room_identity's import, unused here
    _constants = types.ModuleType("hermes_constants")
    _constants.get_hermes_home = lambda: pathlib.Path(".")
    sys.modules["hermes_constants"] = _constants

sealing = _load("conduit_push.sealing", ROOT / "sealing.py")
room_identity = _load("conduit_push.room_identity", ROOT / "room_identity.py")
room_envelope = _load("conduit_push.room_envelope", ROOT / "room_envelope.py")
guest_protocol = _load("conduit_push.guest_protocol", ROOT / "guest_protocol.py")
room_mailbox = _load("conduit_push.room_mailbox", ROOT / "room_mailbox.py")
card_schema = _load("conduit_push.card_schema", ROOT / "card_schema.py")

AT = 1_797_600_000  # 2026-12-19
MAILBOX = "https://rooms.milim.dev"
HOST = "rooms.milim.dev"


def _seed(label: str) -> bytes:
    return hashlib.sha256(f"conduit guest vectors: {label}".encode()).digest()


def _b(value: bytes) -> str:
    return sealing.b64u(value)


def _unb(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def identity_from(keys: dict) -> "room_identity.Identity":
    return room_identity._identity(_unb(keys["sign_private"]), _unb(keys["seal_private"]), 0)


def _identity(label: str) -> "room_identity.Identity":
    return room_identity._identity(_seed(f"{label} sign"), _seed(f"{label} seal"), 0)


def _keys(identity) -> dict:
    return {"sign_private": _b(identity.signing_key), "sign_public": _b(identity.signing_public),
            "seal_private": _b(identity.sealing_key), "seal_public": _b(identity.sealing_public),
            "inbox": identity.inbox}


def _seal(sender, recipient, *, link: str, message_id: str, kind: str, body: dict, label: str,
          seal_to: Optional[bytes] = None) -> tuple[bytes, dict]:
    ephemeral, nonce = _seed(f"{label} ephemeral"), _seed(f"{label} nonce")[:12]
    data = room_envelope.seal(sender, link=link, recipient_sign=recipient.signing_public,
                              recipient_seal=seal_to or recipient.sealing_public, message_id=message_id, kind=kind,
                              body=body, at=AT, _ephemeral=ephemeral, _nonce=nonce)
    return data, {"ephemeral_private": _b(ephemeral), "nonce": _b(nonce), "at": AT, "link": link,
                  "id": message_id, "kind": kind}


def _guest_bodies(guest) -> list[tuple[str, dict]]:
    req = "req_00000001"
    bodies = [
        (guest_protocol.JOIN, {"req": req, "invite": "inv_abc123", "secret": "s3cret-s3cret-s3cret",
                               "inbox": guest.inbox, "sign": _b(guest.signing_public),
                               "seal": _b(guest.sealing_public), "token": "lane-token-0123456789",
                               "mailbox": MAILBOX, "device": {"name": "Mei’s iPhone"}}),
        (guest_protocol.BOTS, {"req": "req_00000002"}),
        (guest_protocol.CHATS, {"req": "req_00000003", "bot": "furina"}),
        (guest_protocol.PAGE, {"req": "req_00000004", "chat": "20261219_120000_abcd", "before": 40}),
        (guest_protocol.SEND, {"req": "req_00000005", "turn": "turn_0000000a", "chat": "new",
                               "text": "Book Luca’s at 7 — for four 🍝", "bot": "furina"}),
        (guest_protocol.SEND, {"req": "req_00000006", "turn": "turn_0000000b", "chat": "20261219_120000_abcd",
                               "text": "Try again", "retry_of": "turn_0000000a"}),
        (guest_protocol.STOP, {"req": "req_00000007", "turn": "turn_0000000a"}),
        (guest_protocol.ANSWER, {"req": "req_00000008", "turn": "turn_0000000a", "prompt": "run_1:approval",
                                 "choice": "once"}),
        (guest_protocol.SYNC, {"req": "req_00000009", "turn": "turn_0000000a", "after": -1}),
        (guest_protocol.LEAVE, {"req": "req_0000000a"}),
        # Stage 3: files, voice messages and notifications.
        (guest_protocol.UPLOAD, {"req": "req_0000000b", "upload": UPLOAD, "name": "Luca’s menu.jpg",
                                 "size": 4, "sha256": hashlib.sha256(b"menu").hexdigest(), "i": 0, "of": 1,
                                 "data": _std_b64(b"menu")}),
        (guest_protocol.ATTACH, {"req": "req_0000000c", "upload": UPLOAD}),
        (guest_protocol.SEND, {"req": "req_0000000d", "turn": "turn_0000000c", "chat": "20261219_120000_abcd",
                               "files": [{"upload": UPLOAD, "name": "Luca’s menu.jpg"}],
                               "voice": {"upload": VOICE_UPLOAD, "name": "voice.m4a", "words": "Is this one good?"},
                               "text": ""}),
        (guest_protocol.FILE, {"req": "req_0000000e", "file": OFFER, "from": 0}),
        (guest_protocol.PUSH, {"req": "req_0000000f", "relay_url": "https://push.milim.dev", "code": "ABCDE-FGHIJ",
                               "installation_id": "inst_0123456789", "e2e": {"kid": "0123456789abcdef" * 2,
                                                                            "secret": _b(b"k" * 32)}}),
    ]
    for kind, body in bodies:
        assert guest_protocol.parse_request(kind, body) == body, kind  # each is the canonical form
    return bodies


def _owner_bodies() -> list[tuple[str, str, dict]]:
    turn = "turn_0000000a"
    bots = [guest_protocol.bot_body("furina", "Furina"), guest_protocol.bot_body("zhongli", "Zhongli")]
    return [
        (guest_protocol.WELCOME, guest_protocol.welcome_id("req_00000001"),
         guest_protocol.welcome_body("req_00000001", "g_mei", "Eric", "device-token-0123456789", bots)),
        (guest_protocol.REPLY, "r.req_00000003", guest_protocol.reply_body("req_00000003", {"chats": [
            {"id": "20261219_120000_abcd", "title": "Dinner plan for Friday", "updated_at": AT,
             "started_by": "owner", "mine": False}]})),
        (guest_protocol.REPLY, "r.req_00000005", guest_protocol.reply_body("req_00000005", code="cap_reached")),
        (guest_protocol.REPLY, guest_protocol.accept_id("req_00000006"),
         guest_protocol.reply_body("req_00000006", {"turn": "turn_0000000b", "chat": "20261219_120000_abcd"})),
        (guest_protocol.STREAM, guest_protocol.message_id(turn, 0), guest_protocol.stream_body(turn, 0, [
            {"t": "delta", "text": "Luca’s has a table at 7"}, {"t": "tool", "name": "web_search",
                                                                 "state": "started"}])),
        (guest_protocol.PROMPT, guest_protocol.message_id(turn, 1),
         guest_protocol.prompt_body(turn, 1, "run_1:approval", "approval", "Book a table at Luca’s?",
                                    ["once", "always", "deny"])),
        (guest_protocol.DONE, guest_protocol.message_id(turn, 2),
         guest_protocol.done_parts(turn, 2, "Booked for four at 7.", {"turns": 1, "tokens": 812})[0]),
        (guest_protocol.FAILED, guest_protocol.message_id("turn_0000000b", 3),
         guest_protocol.failed_body("turn_0000000b", 3, "lost", tools=[
             {"name": "web_search", "state": "done"}, {"name": "book_table", "state": "unknown"},
             {"name": "send_message", "state": "failed"}])),
        (guest_protocol.REPLY, "v.req_0000000c", guest_protocol.reply_body("req_0000000c", {"missing": [1, 2]})),
        (guest_protocol.REPLY, "v.req_0000000e", guest_protocol.reply_body("req_0000000e", {
            "file": OFFER, "name": "chart.png", "size": CHUNK_FILE_BYTES, "mime": "image/png",
            "sha256": hashlib.sha256(CHUNK_FILE).hexdigest(), "of": 2, "from": 0})),
        (guest_protocol.CHUNK, guest_protocol.chunk_id("req_0000000e", 0),
         guest_protocol.chunk_body("req_0000000e", 0, CHUNK_FILE[:guest_protocol.CHUNK_BYTES])),
        (guest_protocol.CHUNK, guest_protocol.chunk_id("req_0000000e", 1),
         guest_protocol.chunk_body("req_0000000e", 1, CHUNK_FILE[guest_protocol.CHUNK_BYTES:])),
        (guest_protocol.DONE, guest_protocol.message_id("turn_0000000c", 0),
         guest_protocol.done_parts("turn_0000000c", 0, "Here’s the chart.", {"turns": 1},
                                   files=[guest_protocol.file_entry(OFFER, "chart.png", CHUNK_FILE_BYTES,
                                                                    "image/png", "image")],
                                   cards={"cards": [_stat_card()],
                                          "markdown": "**Steps:** 9,000"})[0]),
        (guest_protocol.REPLY, "r.req_00000002", guest_protocol.reply_body("req_00000002", {"bots": [
            guest_protocol.bot_body("furina", "Furina", {"file": AVATAR_OFFER, "revision": "png:1766145600000000000:2048"})]})),
        (guest_protocol.REVOKED, guest_protocol.REVOKED_ID, guest_protocol.revoked_body()),
        (guest_protocol.REVOKED, guest_protocol.revoked_reply_id("req_00000007"), guest_protocol.revoked_body()),
    ]


def _envelopes(owner, guest) -> list[dict]:
    cases = []
    for index, (kind, body) in enumerate(_guest_bodies(guest)):
        message_id = f"r.{body['req']}" if kind != guest_protocol.JOIN else "j.req_00000001"
        data, inputs = _seal(guest, owner, link="dev_mei_iphone", message_id=message_id, kind=kind, body=body,
                             label=f"guest {index}")
        sender_sign = None if kind == guest_protocol.JOIN else _b(guest.signing_public)
        cases.append({**inputs, "from": "guest", "to": "owner", "sender_sign": sender_sign, "body": body,
                      "data": data.decode("ascii")})
    for index, (kind, message_id, body) in enumerate(_owner_bodies()):
        data, inputs = _seal(owner, guest, link="dev_mei_iphone", message_id=message_id, kind=kind, body=body,
                             label=f"owner {index}")
        cases.append({**inputs, "from": "owner", "to": "guest", "sender_sign": _b(owner.signing_public),
                      "body": body, "data": data.decode("ascii")})
    return cases


def _open_only(owner, guest, stranger) -> list[dict]:
    body = {"req": "req_0000000f"}
    good, _ = _seal(guest, owner, link="dev_mei_iphone", message_id="r.req_0000000f", kind="guest.bots",
                    body=body, label="refusal")
    fields = json.loads(good)
    flipped = dict(fields, sig=("A" if fields["sig"][0] != "A" else "B") + fields["sig"][1:])
    sealed_elsewhere, _ = _seal(guest, owner, link="dev_mei_iphone", message_id="r.req_0000000f",
                                kind="guest.bots", body=body, label="refusal elsewhere",
                                seal_to=stranger.sealing_public)
    missing = {key: value for key, value in fields.items() if key != "epk"}

    def dump(value: dict) -> str:
        return json.dumps(value, separators=(",", ":"))

    guest_sign = _b(guest.signing_public)
    return [
        {"code": "bad_signature", "as": "owner", "sender_sign": guest_sign, "data": dump(flipped)},
        {"code": "bad_seal", "as": "owner", "sender_sign": guest_sign, "data": sealed_elsewhere.decode("ascii")},
        {"code": "not_for_me", "as": "guest", "sender_sign": guest_sign, "data": good.decode("ascii")},
        {"code": "wrong_sender", "as": "owner", "sender_sign": _b(stranger.signing_public),
         "data": good.decode("ascii")},
        {"code": "malformed", "as": "owner", "sender_sign": guest_sign, "data": dump(missing)},
        # Sealed at AT, opened past the freshness window: `now` is what to open it with.
        {"code": "stale", "as": "owner", "sender_sign": guest_sign, "data": good.decode("ascii"),
         "now": AT + room_envelope.MAX_AGE_S + 1},
    ]


def _mailbox_auth(guest) -> list[dict]:
    cases = []
    for index, (method, target, payload) in enumerate([
            ("GET", f"/v1/inboxes/{guest.inbox}/envelopes?after=12&limit=50&wait=25", None),
            ("POST", f"/v1/inboxes/{guest.inbox}/ack", {"through": 14}),
            ("PUT", f"/v1/inboxes/{guest.inbox}/senders/lane", {"token_sha256": room_mailbox.token_sha256(
                "lane-token-0123456789")}),
            ("POST", "/v1/inboxes", {"key": _b(guest.signing_public)})]):
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ts, nonce = AT + index, _b(_seed(f"mailbox nonce {index}")[:18])
        cases.append({"method": method, "host": HOST, "target": target, "ts": ts, "nonce": nonce,
                      "body_b64u": _b(body),
                      "signed_string": room_mailbox.signed_string(method, HOST, target, ts, nonce, body).decode(),
                      "authorization": room_mailbox.owner_authorization(guest, method, HOST, target, body, ts=ts,
                                                                        nonce=nonce)})
    return cases


UPLOAD = "20261219-" + "0123456789abcdef" * 2
VOICE_UPLOAD = "20261219-" + "fedcba9876543210" * 2
OFFER = "f." + "0a1b2c3d4e5f6071" * 2
AVATAR_OFFER = "f." + "1b2c3d4e5f607182" * 2


def _stat_card() -> dict:
    """A real schema card (Conduit's ``stats``), as the apps draw it."""
    card = card_schema.normalize_card(
        {"type": "stats", "title": "Steps", "stats": [{"label": "Steps", "value": "9,000"}]})
    assert card is not None, "the vector's stats card must be valid under cards/card-schema.json"
    return card
# Two chunks: a whole one and 10 bytes.
CHUNK_FILE = bytes(range(256)) * (guest_protocol.CHUNK_BYTES // 256) + b"0123456789"
CHUNK_FILE_BYTES = len(CHUNK_FILE)


def _std_b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _text(spec: dict) -> str:
    return spec["pattern"] * spec["count"]


def _done_parts() -> list[dict]:
    cases = []
    for name, spec, first_n in [("empty", {"pattern": "", "count": 1}, 0),
                                ("long ascii", {"pattern": "a", "count": 300_000}, 5),
                                ("emoji and newlines", {"pattern": "😀\n", "count": 30_000}, 0),
                                ("escapes", {"pattern": "\"\\\t\u0001é", "count": 40_000}, 3)]:
        text, usage = _text(spec), {"turns": 1, "tokens": 1234}
        parts = []
        for body in guest_protocol.done_parts("turn_0000000a", first_n, text, usage):
            chunk = body["text"].encode("utf-8")
            parts.append({**{key: value for key, value in body.items() if key != "text"},
                          "text_utf8_bytes": len(chunk), "text_sha256": hashlib.sha256(chunk).hexdigest()})
        cases.append({"name": name, "text": spec, "usage": usage, "first_n": first_n,
                      "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "parts": parts})
    return cases


def _invites(owner) -> list[dict]:
    payload = {"v": 1, "owner": "Éric", "mailbox": MAILBOX, "inbox": owner.inbox, "sign": _b(owner.signing_public),
               "seal": _b(owner.sealing_public), "invite": "inv_abc123", "token": "invite-token-0123456789",
               "secret": "s3cret-s3cret-s3cret", "exp": AT + 86_400,
               "bots": [{"id": "furina", "name": "Furina"}, {"id": "zhongli", "name": "Zhongli"}]}
    encoded = _b(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    return [{"url": "conduit://guest#" + encoded, "pasted": f"Join my bots: conduit://guest#{encoded} (Eric)",
             "fields": payload}]


def build() -> dict:
    owner, guest, stranger = _identity("owner"), _identity("guest"), _identity("stranger")
    return {
        "about": "Made by scripts/guest_vectors.py from the plugin's room_envelope, room_mailbox and "
                 "guest_protocol. Test keys only. Regenerate with `python3 scripts/guest_vectors.py write`.",
        "identities": {"owner": _keys(owner), "guest": _keys(guest), "stranger": _keys(stranger)},
        "envelopes": _envelopes(owner, guest),
        "open_only": _open_only(owner, guest, stranger),
        "mailbox_auth": _mailbox_auth(guest),
        "done_parts": _done_parts(),
        "invites": _invites(owner),
    }


def render() -> str:
    return json.dumps(build(), indent=1, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    if argv[1:] == ["write"]:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(render(), encoding="utf-8")
        return 0
    if argv[1:] == ["check"]:
        if not FIXTURE.exists() or FIXTURE.read_text(encoding="utf-8") != render():
            print(f"{FIXTURE.relative_to(ROOT)} is stale: run `python3 scripts/guest_vectors.py write`")
            return 1
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
