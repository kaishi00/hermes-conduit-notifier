"""The bodies a guest and an owner's guest lane exchange (guest access, stage 1).

A guest turn is one ``guest.send`` from the guest, answered by a run of
``guest.stream`` envelopes (text deltas and tool progress, batched), closed by
exactly one ``guest.done`` or ``guest.failed``. Each is the body of a
``room_envelope`` sealed to the recipient, so the mailbox sees none of it.

``n`` counts the envelopes the owner's lane sends for a turn, from 0, with no
gaps across stream, done and failed. The guest uses it to order and
deduplicate. ``message_id`` turns the pair into the envelope id, which the
mailbox also takes as its Idempotency-Key, so a retried send is harmless.
Nothing here imports the rest of the plugin but room_envelope.py.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from . import room_envelope

SEND = "guest.send"
STREAM = "guest.stream"
DONE = "guest.done"
FAILED = "guest.failed"
# Stage 2: what a guest asks (JOIN is the invite sender's alone) and what the owner answers.
JOIN = "guest.join"
BOTS = "guest.bots"
CHATS = "guest.chats"
PAGE = "guest.page"
STOP = "guest.stop"
ANSWER = "guest.answer"
SYNC = "guest.sync"
LEAVE = "guest.leave"
WELCOME = "guest.welcome"
REPLY = "guest.reply"
PROMPT = "guest.prompt"
REVOKED = "guest.revoked"
KINDS_FROM_GUEST = frozenset({JOIN, BOTS, CHATS, PAGE, SEND, STOP, ANSWER, SYNC, LEAVE})

TURN_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
# The chat id is the Hermes session id.
CHAT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
MAX_TEXT = 32_000
_TOOL_STATES = frozenset({"started", "completed", "failed"})
_LOST_TOOL_STATES = frozenset({"done", "failed", "unknown"})
# The budget of one done part's JSON-encoded body, leaving room for the seal and base64.
DONE_PART_BYTES = 150_000
MAX_ANSWER = 2_000
_BOT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_PROMPT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
PROMPT_ID = _PROMPT_ID
_APPROVAL_CHOICES = ("once", "always", "deny")
# A join's fields, as an invite and a device make them: the invite id short enough that its sender
# ("gi-" and the id) is a link id, the secret base64url (``secrets.token_urlsafe``), the device's inbox
# and keys 43 base64url characters, and its send token what the mailbox takes.
_B64U_KEY = re.compile(r"^[A-Za-z0-9_-]{43}\Z")
_JOIN_FIELDS = (
    ("invite", re.compile(r"^[A-Za-z0-9_-]{1,45}\Z"), "1 to 45 letters, digits, _ or -"),
    ("secret", re.compile(r"^[A-Za-z0-9_-]{16,128}\Z"), "16 to 128 letters, digits, _ or -"),
    ("inbox", _B64U_KEY, "43 base64url characters"),
    ("sign", _B64U_KEY, "43 base64url characters"),
    ("seal", _B64U_KEY, "43 base64url characters"),
    ("token", re.compile(r"^[\x21-\x7e]{1,512}\Z"), "1 to 512 printable ASCII characters"),
)
_SHORT_ESCAPES = frozenset('"\\\b\f\n\r\t')


@dataclass(frozen=True)
class GuestSend:
    turn_id: str
    chat_id: str
    text: str


def _malformed(message: str) -> room_envelope.EnvelopeError:
    return room_envelope.EnvelopeError("malformed", message)


def _turn_id(value: Any) -> str:
    if not isinstance(value, str) or not TURN_ID.match(value):
        raise _malformed("turn is 8 to 64 letters, digits, _ or -")
    return value


def _chat_id(value: Any) -> str:
    if not isinstance(value, str) or not CHAT_ID.match(value):
        raise _malformed("chat is 1 to 128 letters, digits, _ . : or -")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_TEXT:
        raise _malformed(f"text is 1 to {MAX_TEXT} characters")
    return value


def _counter(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise _malformed("n is a whole number from 0")
    return value


def _code(value: Any) -> str:
    if not isinstance(value, str) or not room_envelope.KIND.match(value):
        raise _malformed("code is a lowercase name")
    return value


def _item(item: Any) -> dict:
    if not isinstance(item, dict):
        raise _malformed("a stream item is an object")
    if item.get("t") == "delta" and isinstance(item.get("text"), str) and item["text"]:
        return {"t": "delta", "text": item["text"]}
    if (item.get("t") == "tool" and isinstance(item.get("name"), str) and item["name"]
            and isinstance(item.get("state"), str) and item["state"] in _TOOL_STATES):
        return {"t": "tool", "name": item["name"], "state": item["state"]}
    raise _malformed("a stream item is a delta with text, or a tool with a name and a state")


def item(value: Any) -> dict:
    """A clean copy of one stream item, or EnvelopeError when stream_body would refuse it."""
    return _item(value)


def message_id(turn_id: str, n: int) -> str:
    """The envelope id, and the mailbox's Idempotency-Key, for envelope ``n`` of a turn."""
    return f"g.{_turn_id(turn_id)}.{_counter(n)}"


def send_body(turn_id: str, chat_id: str, text: str) -> dict:
    return {"turn": _turn_id(turn_id), "chat": _chat_id(chat_id), "text": _text(text)}


def parse_send(body: Any) -> GuestSend:
    if not isinstance(body, dict):
        raise _malformed("a guest.send body is a JSON object")
    return GuestSend(_turn_id(body.get("turn")), _chat_id(body.get("chat")), _text(body.get("text")))


def stream_body(turn_id: str, n: int, items: list[dict]) -> dict:
    if not isinstance(items, list) or not items:
        raise _malformed("a guest.stream body has at least one item")
    return {"turn": _turn_id(turn_id), "n": _counter(n), "items": [_item(item) for item in items]}


def done_body(turn_id: str, n: int, text: str, usage: dict) -> dict:
    if not isinstance(text, str) or not isinstance(usage, dict):
        raise _malformed("a guest.done body has text and a usage object")
    return {"turn": _turn_id(turn_id), "n": _counter(n), "text": text, "usage": dict(usage)}


def failed_body(turn_id: str, n: int, code: str, tools: Any = None) -> dict:
    """``tools`` (each ``{name, state}`` with state done, failed or unknown) is
    optional: a lost turn's, or a failed one's whose ledger still holds a
    call that started and never ended."""
    body = {"turn": _turn_id(turn_id), "n": _counter(n), "code": _code(code)}
    if tools is not None:
        if not isinstance(tools, list):
            raise _malformed("tools is a list")
        clean = []
        for tool in tools:
            if (not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]
                    or tool.get("state") not in _LOST_TOOL_STATES):
                raise _malformed("a lost turn's tool has a name and a state of done, failed or unknown")
            clean.append({"name": tool["name"], "state": tool["state"]})
        body["tools"] = clean
    return body


def encoded_len(body: dict) -> int:
    """The bytes ``room_envelope.seal`` makes of a body, before sealing."""
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "replace"))


def char_cost(char: str) -> int:
    """The bytes one character takes inside a JSON string, as seal encodes it."""
    if char in _SHORT_ESCAPES:
        return 2
    code = ord(char)
    if code < 0x20:
        return 6
    if code < 0x80:
        return 1
    if code < 0x800:
        return 2
    if code < 0x10000:
        return 3
    return 4


def reply_id(req: str) -> str:
    """The envelope id of the answer to request ``req``."""
    return f"r.{_turn_id(req)}"


def accept_id(req: str) -> str:
    """The envelope id of a send's accept (``{turn, chat}``): apart from ``reply_id``, so an
    earlier try's refusal still waiting in the device's inbox doesn't take its place."""
    return f"a.{_turn_id(req)}"


def welcome_id(req: str) -> str:
    """The envelope id of a join's welcome: its own, so a refused try and a later welcome don't share one."""
    return f"w.{_turn_id(req)}"


def revoked_reply_id(req: str) -> str:
    """The envelope id of the guest.revoked a revoked guest's request ``req`` is answered with."""
    return f"v.{_turn_id(req)}"


# The envelope id of the revoked notice a guest's device is sent.
REVOKED_ID = "v.revoked"


# The widest counter a done part is sized for (JSON's largest safe integer).
_WIDEST_N = 2**53 - 1


def done_parts(turn_id: str, first_n: int, text: str, usage: dict) -> list[dict]:
    """``guest.done`` bodies for ``text``, split so each one's encoded body fits ``DONE_PART_BYTES``.

    Each part takes the next n from ``first_n``; ``usage`` rides only on the last. An empty text is one part.
    """
    if not isinstance(text, str) or not isinstance(usage, dict):
        raise _malformed("a guest.done body has text and a usage object")
    turn_id, first_n = _turn_id(turn_id), _counter(first_n)
    # Size the frame as if every part carried the usage and the widest counters. The width is fixed, never
    # taken from first_n, so a text splits the same wherever its parts start: Recover counts the parts of a
    # close at n 0 and must get the count the first close had.
    budget = DONE_PART_BYTES - encoded_len(
        {"turn": turn_id, "n": _WIDEST_N, "part": _WIDEST_N, "parts": _WIDEST_N, "text": "", "usage": usage})
    if budget < 1:
        raise _malformed("the usage is too large for a guest.done part")
    chunks: list[str] = []
    start, used = 0, 0
    for index, char in enumerate(text):
        cost = char_cost(char)
        if used + cost > budget:
            chunks.append(text[start:index])
            start, used = index, 0
        used += cost
    chunks.append(text[start:])
    total = len(chunks)
    if first_n + total - 1 > _WIDEST_N:
        raise _malformed("a guest.done part's n is past the widest counter")
    parts = []
    for part, chunk in enumerate(chunks):
        body = {"turn": turn_id, "n": first_n + part, "part": part, "parts": total, "text": chunk}
        if part == total - 1:
            body["usage"] = dict(usage)
        parts.append(body)
    return parts


def bot_body(bot_id: str, name: str, avatar: Any = None) -> dict:
    """A bot on the wire: ``id`` is the profile name."""
    if not isinstance(bot_id, str) or not _BOT_ID.match(bot_id) or not isinstance(name, str):
        raise _malformed("a bot has an id (a profile name) and a name")
    body = {"id": bot_id, "name": name}
    if avatar is not None:
        if not isinstance(avatar, str):
            raise _malformed("a bot's avatar is a string")
        body["avatar"] = avatar
    return body


def welcome_body(req: str, guest: str, owner: str, token: str, bots: list[dict]) -> dict:
    for value in (guest, owner, token):
        if not isinstance(value, str) or not value:
            raise _malformed("a guest.welcome names the guest and owner and carries a token")
    if not isinstance(bots, list):
        raise _malformed("a guest.welcome lists bots")
    return {"req": _turn_id(req), "guest": guest, "owner": owner, "token": token, "bots": list(bots)}


def reply_body(req: str, data: Any = None, *, code: Any = None) -> dict:
    """``{req, ok: true, data}``, or ``{req, ok: false, code}`` when ``code`` is given."""
    if code is not None:
        return {"req": _turn_id(req), "ok": False, "code": _code(code)}
    return {"req": _turn_id(req), "ok": True, "data": data}


def prompt_body(turn_id: str, n: int, prompt: str, kind: str, text: str, choices: list[str]) -> dict:
    if (not isinstance(prompt, str) or not _PROMPT_ID.match(prompt) or kind not in ("approval", "question")
            or not isinstance(text, str) or not isinstance(choices, list)
            or not all(isinstance(choice, str) for choice in choices)):
        raise _malformed("a guest.prompt has an id, a kind, text and choices")
    return {"turn": _turn_id(turn_id), "n": _counter(n), "prompt": prompt, "kind": kind, "text": text,
            "choices": list(choices)}


def revoked_body() -> dict:
    return {}


def _string(body: dict, key: str, limit: int = 2048) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        raise _malformed(f"{key} is 1 to {limit} characters")
    return value


def _bot(value: Any) -> str:
    if not isinstance(value, str) or not _BOT_ID.match(value):
        raise _malformed("bot is 1 to 64 letters, digits, _ . or -")
    return value


def _int_from(value: Any, low: int, name: str) -> int:
    if type(value) is not int or value < low:
        raise _malformed(f"{name} is a whole number from {low}")
    return value


def parse_request(kind: str, body: Any) -> dict:
    """A clean copy of a guest-to-owner body, or EnvelopeError("malformed")."""
    if kind not in KINDS_FROM_GUEST:
        raise _malformed("not a guest request")
    if not isinstance(body, dict):
        raise _malformed(f"a {kind} body is a JSON object")
    out: dict = {"req": _turn_id(body.get("req"))}
    if kind == JOIN:
        for key, pattern, what in _JOIN_FIELDS:
            value = body.get(key)
            if not isinstance(value, str) or not pattern.match(value):
                raise _malformed(f"{key} is {what}")
            out[key] = value
        out["mailbox"] = _string(body, "mailbox")
        device = body.get("device")
        if not isinstance(device, dict):
            raise _malformed("device is an object with a name")
        out["device"] = {"name": _string(device, "name", 80)}
    elif kind == CHATS:
        out["bot"] = _bot(body.get("bot"))
    elif kind == PAGE:
        chat = _chat_id(body.get("chat"))
        if chat == "new":
            raise _malformed("a page is of a chat that exists")
        out["chat"] = chat
        if body.get("before") is not None:
            out["before"] = _int_from(body["before"], 0, "before")
    elif kind == SEND:
        out["turn"] = _turn_id(body.get("turn"))
        out["chat"] = _chat_id(body.get("chat"))
        out["text"] = _text(body.get("text"))
        if out["chat"] == "new":
            out["bot"] = _bot(body.get("bot"))
        elif body.get("bot") is not None:
            out["bot"] = _bot(body["bot"])
        if body.get("retry_of") is not None:
            out["retry_of"] = _turn_id(body["retry_of"])
            if out["retry_of"] == out["turn"]:
                raise _malformed("a retry is a turn of its own: retry_of names an earlier one")
    elif kind == STOP:
        out["turn"] = _turn_id(body.get("turn"))
    elif kind == ANSWER:
        out["turn"] = _turn_id(body.get("turn"))
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not _PROMPT_ID.match(prompt):
            raise _malformed("prompt is 1 to 128 letters, digits, _ . : or -")
        out["prompt"] = prompt
        out["choice"] = _string(body, "choice", MAX_ANSWER)
    elif kind == SYNC:
        out["turn"] = _turn_id(body.get("turn"))
        out["after"] = _int_from(body.get("after"), -1, "after")
    return out
