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

import re
from dataclasses import dataclass
from typing import Any

from . import room_envelope

SEND = "guest.send"
STREAM = "guest.stream"
DONE = "guest.done"
FAILED = "guest.failed"

TURN_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
# The chat id is the Hermes session id.
CHAT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
MAX_TEXT = 32_000
_TOOL_STATES = frozenset({"started", "completed", "failed"})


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


def failed_body(turn_id: str, n: int, code: str) -> dict:
    return {"turn": _turn_id(turn_id), "n": _counter(n), "code": _code(code)}
