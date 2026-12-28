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

Files, cards and notifications (stage 3). A guest sends a file to the owner
as ``guest.upload`` chunks of CHUNK_BYTES, then asks ``guest.attach`` whether
it's whole (``missing`` names the chunks still owed, so an upload resumes),
and names it on a ``guest.send`` (``files``, or ``voice`` with the words the
device heard). A file the guest is shown (a page's message, a turn's close,
a bot's picture) is an offer, ``f.`` and 32 hex: ``guest.file`` asks for a
window of up to FILE_WINDOW chunks from ``from``, answered by a reply with
the file's size and sha256 and then ``guest.chunk`` envelopes ``c.{req}.{i}``.
A message or a close may carry ``cards`` (``conduit_show``'s answer).
``guest.push`` hands the owner a relay pairing code and the device's
end-to-end key, for that guest's notifications.

Reminders (stage 5). ``guest.reminders`` lists a guest's own reminders (and,
for a Shared guest, the bot's scheduled jobs by name), or pauses, resumes or
deletes one of theirs (``do`` and ``id``). A reminder that comes round goes to
each of the guest's devices as a ``guest.reminder``. The device's time zone
rides on this request and on every message (``zone``), since "at five" means
five where the guest is.

A reminder that calls carries ``ring`` (until when it rings) in its
``guest.reminder``; a device whose app rings says so beside ``zone``
(``rings``). ``guest.ring`` answers or declines one: the first device wins,
and only an ok lets it speak. ``guest.ring_over`` tells the others.

The guest's own phone (stage 6). A message says what the device that sent it
would let this bot read (``phone``, of PHONE_KINDS). ``guest.phone`` asks that
device for one of them, and ``guest.phone.answer`` answers with ``data`` or
the ``code`` it didn't with (PHONE_CODES).
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Optional

from . import room_envelope

SEND = "guest.send"
CLASSIC = "guest.classic"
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
# Stage 3: files, cards and notifications.
UPLOAD = "guest.upload"
ATTACH = "guest.attach"
FILE = "guest.file"
CHUNK = "guest.chunk"
PUSH = "guest.push"
# Stage 4B: a Live call (guest_live.py). LIVE starts one, LIVE_ON is its device's check-in, LIVE_TURN is what the
# voice handed over, as a turn; LIVE_OVER tells the device the host ended it.
LIVE = "guest.live"
LIVE_ON = "guest.live.on"
LIVE_END = "guest.live.end"
LIVE_TURN = "guest.live.turn"
LIVE_OVER = "guest.live.over"
# Stage 5: a guest's reminders, asked for and coming round.
REMINDERS = "guest.reminders"
REMINDER = "guest.reminder"
RING = "guest.ring"
RING_OVER = "guest.ring_over"
# Stage 6: the guest's own calendar, reminders or location, asked of the device that sent the turn.
PHONE = "guest.phone"
PHONE_ANSWER = "guest.phone.answer"
# A guest's Apple Watch: a device of its own, let in by the guest's iPhone (``do``: invite, remove), which it
# can also leave by itself (leave) without ending the guest's access on the iPhone, as LEAVE does.
WATCH = "guest.watch"
WATCH_ACTIONS = ("invite", "remove", "leave")
KINDS_FROM_GUEST = frozenset({JOIN, BOTS, CHATS, PAGE, SEND, CLASSIC, STOP, ANSWER, SYNC, LEAVE, UPLOAD, ATTACH, FILE, PUSH,
                              LIVE, LIVE_ON, LIVE_END, LIVE_TURN, REMINDERS, PHONE_ANSWER, WATCH, RING})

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
# Raw bytes in one chunk (as room_files_link.CHUNK_BYTES) and the largest file either way (the rooms' 16 MB).
CHUNK_BYTES = 96 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_FILES_PER_SEND = 10
# The most chunks one guest.file answers.
FILE_WINDOW = 16
# What this owner's lane takes past stage 2, on a welcome and a bots reply: the guest app offers + and the
# mic, registers for notifications, and shows Reminders and what bots can see, only when its owner's plugin says so.
FEATURES = ("files", "push", "reminders", "watch", "phone")
# On a bots reply, when this host can carry a Live call's sound to a Watch.
WATCH_LIVE = "watch-live"
PHONE_KINDS = ("calendar", "reminders", "location")
PHONE_CODES = frozenset({"off", "denied", "not_allowed", "open_app", "failed", "over"})
PHONE_MAX_DAYS = 31
# The most entries an answer has (``more`` says there were others), and the longest title or place.
PHONE_MAX_ROWS = 100
PHONE_MAX_WORDS = 200
_ASK_ID = re.compile(r"^[0-9a-f]{32}\Z")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
_WALL = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?\Z")
REMINDER_ACTIONS = ("list", "pause", "resume", "delete")
_REMINDER_ID = re.compile(r"^[0-9a-f]{16}\Z")
RING_ACTIONS = ("answer", "decline")
_RING_ID = re.compile(r"^[0-9a-f]{16}\.[0-9]{1,12}\Z")
RING_OUTCOMES = frozenset({"answered", "declined", "missed", "withdrawn"})
_ZONE_TEXT = re.compile(r"^[A-Za-z0-9_+./-]{1,64}\Z")
FILE_KINDS = frozenset({"image", "audio", "video", "file"})
_UPLOAD_ID = re.compile(r"^\d{8}-[0-9a-f]{32}\Z")
_OFFER_ID = re.compile(r"^f\.[0-9a-f]{32}\Z")
_DIGEST = re.compile(r"^[0-9a-f]{64}\Z")
_FILE_NAME = re.compile(r"^[^\\/\x00-\x1f\x7f]{1,255}\Z")
_E2E_KID = re.compile(r"^[0-9a-f]{32}\Z")
_E2E_SECRET = re.compile(r"^[A-Za-z0-9_-]{43}\Z")
_B64 = re.compile(r"^[A-Za-z0-9+/]*={0,2}\Z")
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
# A WebRTC offer, and the id OpenAI gives a handover.
MAX_SDP = 64 * 1024
_DELEGATION = re.compile(r"^[\x21-\x7e]{1,256}\Z")
_SHORT_ESCAPES = frozenset('"\\\b\f\n\r\t')


@dataclass(frozen=True)
class GuestSend:
    turn_id: str
    chat_id: str
    text: str
    files: tuple[tuple[str, str], ...] = ()
    voice: Optional[tuple[str, str, Optional[str]]] = None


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


def upload_id(value: Any) -> str:
    """An upload's folder name, as room files' (``YYYYMMDD-`` and 32 hex)."""
    if not isinstance(value, str) or not _UPLOAD_ID.match(value):
        raise _malformed("upload is a date, a dash and 32 hex characters")
    return value


def offer_id(value: Any) -> str:
    if not isinstance(value, str) or not _OFFER_ID.match(value):
        raise _malformed("file is f. and 32 hex characters")
    return value


def _file_name(value: Any) -> str:
    if not isinstance(value, str) or not _FILE_NAME.match(value):
        raise _malformed("name is 1 to 255 characters with no separator or control character")
    return value


def _files(value: Any) -> list[dict]:
    if not isinstance(value, list) or len(value) > MAX_FILES_PER_SEND:
        raise _malformed(f"files is a list of at most {MAX_FILES_PER_SEND}")
    out = []
    for entry in value:
        if not isinstance(entry, dict):
            raise _malformed("a file is an object with an upload and a name")
        out.append({"upload": upload_id(entry.get("upload")), "name": _file_name(entry.get("name"))})
    return out


def _voice(value: Any) -> dict:
    if not isinstance(value, dict):
        raise _malformed("voice is an object with an upload and a name")
    out = {"upload": upload_id(value.get("upload")), "name": _file_name(value.get("name"))}
    if value.get("words") is not None:
        out["words"] = _text(value["words"])
    return out


def _send_text(text: Any, has_files: bool) -> str:
    """A send's text: 1 to MAX_TEXT characters, or empty when files or a voice message go with it."""
    if has_files and text == "":
        return ""
    return _text(text)


def send_body(turn_id: str, chat_id: str, text: str, files: Any = (), voice: Any = None) -> dict:
    body: dict = {"turn": _turn_id(turn_id), "chat": _chat_id(chat_id)}
    clean_files = _files([{"upload": u, "name": n} for u, n in files])
    clean_voice = None
    if voice is not None:
        upload, name, words = voice
        clean_voice = _voice({"upload": upload, "name": name, "words": words})
    body["text"] = _send_text(text, bool(clean_files) or clean_voice is not None)
    if clean_files:
        body["files"] = clean_files
    if clean_voice is not None:
        body["voice"] = clean_voice
    return body


def parse_send(body: Any) -> GuestSend:
    if not isinstance(body, dict):
        raise _malformed("a guest.send body is a JSON object")
    files = _files(body["files"]) if body.get("files") is not None else []
    voice = _voice(body["voice"]) if body.get("voice") is not None else None
    text = _send_text(body.get("text"), bool(files) or voice is not None)
    return GuestSend(_turn_id(body.get("turn")), _chat_id(body.get("chat")), text,
                     tuple((f["upload"], f["name"]) for f in files),
                     (voice["upload"], voice["name"], voice.get("words")) if voice is not None else None)


def file_entry(offer: str, name: str, size: int, mime: str, kind: str) -> dict:
    """A file a guest is shown, on a page's message or a turn's close: fetched by its offer id."""
    if kind not in FILE_KINDS:
        raise _malformed("a file's kind is image, audio, video or file")
    if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
        raise _malformed("a file's size is 0 to MAX_FILE_BYTES")
    if not isinstance(mime, str) or not 1 <= len(mime) <= 128:
        raise _malformed("a file has a MIME type")
    return {"file": offer_id(offer), "name": _file_name(name), "size": size, "mime": mime, "kind": kind}


def cards_entry(value: Any) -> Optional[dict]:
    """A message's cards (``conduit_show``'s answer): its ``cards``, ``layout`` and ``next`` when present,
    and its ``markdown``. None when there's nothing to show."""
    if not isinstance(value, dict):
        return None
    out: dict = {}
    if isinstance(value.get("cards"), list) and value["cards"]:
        out["cards"] = [card for card in value["cards"] if isinstance(card, dict)]
    if isinstance(value.get("layout"), str):
        out["layout"] = value["layout"]
    if isinstance(value.get("next"), list) and value["next"]:
        out["next"] = value["next"]
    if isinstance(value.get("markdown"), str) and value["markdown"]:
        out["markdown"] = value["markdown"]
    return out if out.get("cards") or out.get("markdown") else None


def _close_extras(body: dict, files: Any, cards: Any) -> dict:
    if files:
        body["files"] = [dict(entry) for entry in files]
    clean = cards_entry(cards) if cards is not None else None
    if clean is not None:
        body["cards"] = clean
    return body


def chunk_id(req: str, i: int) -> str:
    """A ``guest.chunk``'s envelope id: chunk ``i`` of the file request ``req``."""
    return f"c.{_turn_id(req)}.{_counter(i)}"


def chunk_body(req: str, i: int, data: bytes) -> dict:
    if not isinstance(data, (bytes, bytearray)) or len(data) > CHUNK_BYTES:
        raise _malformed("a chunk is at most CHUNK_BYTES bytes")
    return {"req": _turn_id(req), "i": _counter(i), "data": base64.b64encode(bytes(data)).decode("ascii")}


def reminder_id(delivery: str) -> str:
    """A ``guest.reminder``'s envelope id: one per time a reminder comes round."""
    return f"m.{delivery}"


def reminder_body(delivery: str, bot: str, text: str, due: int, chat: Optional[str] = None, *,
                  ring: Optional[int] = None, over: Optional[str] = None) -> dict:
    """A reminder that came round: ``due`` is the time it was for, ``chat`` the chat it was also written in.
    ``ring``: it calls, until then; ``over`` when that already ended, and how."""
    if not isinstance(text, str) or not text:
        raise _malformed("a guest.reminder has text")
    body = {"id": delivery, "bot": _bot(bot), "text": text, "due": _counter(due)}
    if chat is not None:
        body["chat"] = _chat_id(chat)
    if ring is not None:
        body["ring"] = {"until": _counter(ring)}
        if over is not None:
            body["ring"]["over"] = _outcome(over)
    return body


def _outcome(value: Any) -> str:
    if value not in RING_OUTCOMES:
        raise _malformed("a ring ends answered, declined, missed or withdrawn")
    return value


def ring_over_body(delivery: str, outcome: str) -> dict:
    """A call's end, for the devices that didn't settle it."""
    return {"id": delivery, "outcome": _outcome(outcome)}


def phone_id(ask: str) -> str:
    """A ``guest.phone``'s envelope id."""
    return f"a.{ask}"


def phone_body(ask: str, turn: str, chat: str, bot: str, grant: str, kind: str, audience: str, until: int, *,
               first: Optional[str] = None, last: Optional[str] = None) -> dict:
    """What a bot asks the device that sent ``turn`` for. ``first`` and ``last``
    are days where the device is, both included. ``audience`` is who can read
    the chat the answer lands in: ``private``, or ``shared`` with others. ``grant`` is the marker ``guest.bots``
    gave the device when it turned a switch on: under another the switches are off."""
    if not _ASK_ID.match(ask) or not _DIGEST.match(grant) or kind not in PHONE_KINDS or audience not in ("private", "shared"):
        raise _malformed("a guest.phone names an ask, what it's for and who can read it")
    body = {"ask": ask, "turn": _turn_id(turn), "chat": _chat_id(chat), "bot": _bot(bot), "grant": grant, "kind": kind,
            "audience": audience, "until": _counter(until)}
    for key, day in (("from", first), ("to", last)):
        if day is not None:
            if not _DAY.match(day):
                raise _malformed("a day is YYYY-MM-DD")
            body[key] = day
    return body


def _phone_answer(body: dict) -> dict:
    """A clean ``guest.phone.answer``: only the fields below, each checked."""
    ask = body.get("ask")
    if not isinstance(ask, str) or not _ASK_ID.match(ask):
        raise _malformed("ask is a guest.phone's")
    if body.get("ok") is not True:
        if not isinstance(body.get("code"), str) or body["code"] not in PHONE_CODES:
            raise _malformed("code is one of PHONE_CODES")
        return {"ask": ask, "code": body["code"]}
    data = body.get("data")
    if not isinstance(data, dict):
        raise _malformed("data is an object")
    if isinstance(data.get("location"), dict):
        return {"ask": ask, "data": {"location": _phone_location(data["location"])}}
    for key, read in (("events", _phone_event), ("reminders", _phone_reminder)):
        rows = data.get(key)
        if isinstance(rows, list) and len(rows) <= PHONE_MAX_ROWS:
            clean: dict = {key: [read(row) for row in rows], "more": data.get("more") is True}
            zone = data.get("zone")
            if isinstance(zone, str) and _ZONE_TEXT.match(zone):
                clean["zone"] = zone
            return {"ask": ask, "data": clean}
    raise _malformed("data has events, reminders or a location")


def _phone_words(row: Any, key: str) -> str:
    value = row.get(key) if isinstance(row, dict) else None
    if not isinstance(value, str) or len(value) > PHONE_MAX_WORDS:
        raise _malformed(f"{key} is at most {PHONE_MAX_WORDS} characters")
    return value


def _phone_wall(row: dict, key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not _WALL.match(value):
        raise _malformed(f"{key} is a local date, or a date and time")
    return value


def _phone_event(row: Any) -> dict:
    event = {"title": _phone_words(row, "title"), "start": _phone_wall(row, "start"), "end": _phone_wall(row, "end"),
             "all_day": row.get("all_day") is True}
    if row.get("place") is not None:
        event["place"] = _phone_words(row, "place")
    return event


def _phone_reminder(row: Any) -> dict:
    reminder = {"title": _phone_words(row, "title")}
    if row.get("due") is not None:
        reminder["due"] = _phone_wall(row, "due")
    return reminder


def _phone_location(row: dict) -> dict:
    lat, lon = row.get("lat"), row.get("lon")
    for value, most in ((lat, 90), (lon, 180)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not -most <= value <= most:
            raise _malformed("lat and lon are degrees")
    # About 100 metres, whatever the device sent.
    return {"lat": round(lat, 3), "lon": round(lon, 3), "accuracy_m": max(100, _int_from(row.get("accuracy_m"), 0, "accuracy_m")),
            "at": _int_from(row.get("at"), 0, "at")}


def stream_body(turn_id: str, n: int, items: list[dict]) -> dict:
    if not isinstance(items, list) or not items:
        raise _malformed("a guest.stream body has at least one item")
    return {"turn": _turn_id(turn_id), "n": _counter(n), "items": [_item(item) for item in items]}


def done_body(turn_id: str, n: int, text: str, usage: dict, files: Any = (), cards: Any = None) -> dict:
    if not isinstance(text, str) or not isinstance(usage, dict):
        raise _malformed("a guest.done body has text and a usage object")
    return _close_extras({"turn": _turn_id(turn_id), "n": _counter(n), "text": text, "usage": dict(usage)},
                         files, cards)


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


def done_parts(turn_id: str, first_n: int, text: str, usage: dict, files: Any = (), cards: Any = None
               ) -> list[dict]:
    """``guest.done`` bodies for ``text``, split so each one's encoded body fits ``DONE_PART_BYTES``.

    Each part takes the next n from ``first_n``; ``usage``, ``files`` and ``cards`` ride only on the last.
    An empty text is one part.
    """
    if not isinstance(text, str) or not isinstance(usage, dict):
        raise _malformed("a guest.done body has text and a usage object")
    turn_id, first_n = _turn_id(turn_id), _counter(first_n)
    # Size the frame as if every part carried the usage and the widest counters. The width is fixed, never
    # taken from first_n, so a text splits the same wherever its parts start: Recover counts the parts of a
    # close at n 0 and must get the count the first close had.
    budget = DONE_PART_BYTES - encoded_len(_close_extras(
        {"turn": turn_id, "n": _WIDEST_N, "part": _WIDEST_N, "parts": _WIDEST_N, "text": "", "usage": usage},
        files, cards))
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
            _close_extras(body, files, cards)
        parts.append(body)
    return parts


def bot_body(bot_id: str, name: str, avatar: Any = None, live: bool = False) -> dict:
    """A bot on the wire: ``id`` is the profile name; ``live`` when it takes Live calls."""
    if not isinstance(bot_id, str) or not _BOT_ID.match(bot_id) or not isinstance(name, str):
        raise _malformed("a bot has an id (a profile name) and a name")
    body = {"id": bot_id, "name": name}
    if avatar is not None:
        if (not isinstance(avatar, dict) or not isinstance(avatar.get("revision"), str)
                or not 1 <= len(avatar["revision"]) <= 128):
            raise _malformed("a bot's avatar is an offer and a revision")
        body["avatar"] = {"file": offer_id(avatar.get("file")), "revision": avatar["revision"]}
    if live:
        body["live"] = True
    return body


def welcome_body(req: str, guest: str, owner: str, token: str, bots: list[dict]) -> dict:
    for value in (guest, owner, token):
        if not isinstance(value, str) or not value:
            raise _malformed("a guest.welcome names the guest and owner and carries a token")
    if not isinstance(bots, list):
        raise _malformed("a guest.welcome lists bots")
    return {"req": _turn_id(req), "guest": guest, "owner": owner, "token": token, "bots": list(bots),
            "features": list(FEATURES)}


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


def live_over_id(call: str) -> str:
    """The envelope id of the notice that the host ended a Live call."""
    return f"l.{_turn_id(call)}"


def live_over_body(call: str, reason: str) -> dict:
    return {"call": _turn_id(call), "reason": _code(reason)}


def _string(body: dict, key: str, limit: int = 2048) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        raise _malformed(f"{key} is 1 to {limit} characters")
    return value


def _bot(value: Any) -> str:
    if not isinstance(value, str) or not _BOT_ID.match(value):
        raise _malformed("bot is 1 to 64 letters, digits, _ . or -")
    return value


def _marker(body: dict) -> str:
    """A call's grant marker (guest_handlers._classic_marker)."""
    marker = body.get("classic")
    if not isinstance(marker, str) or not _DIGEST.match(marker):
        raise _malformed("classic is the call's grant marker")
    return marker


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
    if kind in (SEND, CLASSIC, LIVE_TURN, REMINDERS):
        zone = body.get("zone")
        if isinstance(zone, str) and _ZONE_TEXT.match(zone):
            out["zone"] = zone  # one this host doesn't know is passed over, never a refusal
        if body.get("rings") is True:
            out["rings"] = True
        if kind != REMINDERS and isinstance(body.get("phone"), list):
            # What an app from after this one adds is passed over too.
            out["phone"] = [what for what in PHONE_KINDS if what in body["phone"]]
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
    elif kind == BOTS and "classic_bot" in body:
        out["classic_bot"] = _bot(body["classic_bot"])
    elif kind == CHATS:
        out["bot"] = _bot(body.get("bot"))
    elif kind == PAGE:
        chat = _chat_id(body.get("chat"))
        if chat == "new":
            raise _malformed("a page is of a chat that exists")
        out["chat"] = chat
        if body.get("before") is not None:
            out["before"] = _int_from(body["before"], 0, "before")
    elif kind == LIVE:
        out["call"] = _turn_id(body.get("call"))
        out["bot"] = _bot(body.get("bot"))
        out["classic"] = _marker(body)
        if "audio" in body:
            # A Watch, which has no WebRTC: the host carries the sound (dashboard/api/guest_watch_live.py).
            if body["audio"] != "host" or "sdp" in body:
                raise _malformed("audio is host, and then there is no sdp")
            out["audio"] = "host"
        else:
            out["sdp"] = _string(body, "sdp", MAX_SDP)
            if not out["sdp"].startswith("v=0"):
                raise _malformed("sdp is a WebRTC offer")
    elif kind in (LIVE_ON, LIVE_END):
        out["call"] = _turn_id(body.get("call"))
    elif kind in (SEND, CLASSIC, LIVE_TURN):
        if kind != SEND:
            if any(key in body for key in ("files", "voice", "retry_of")):
                raise _malformed("a call's turn needs its grant marker and text only")
            out["classic"] = _marker(body)
            out["bot"] = _bot(body.get("bot"))
        if kind == LIVE_TURN:
            out["call"] = _turn_id(body.get("call"))
            delegation = body.get("delegation")
            if not isinstance(delegation, str) or not _DELEGATION.match(delegation):
                raise _malformed("delegation is 1 to 256 printable ASCII characters")
            out["delegation"] = delegation
        out["turn"] = _turn_id(body.get("turn"))
        out["chat"] = _chat_id(body.get("chat"))
        if body.get("files") is not None:
            out["files"] = _files(body["files"])
        if body.get("voice") is not None:
            out["voice"] = _voice(body["voice"])
        out["text"] = _send_text(body.get("text"), bool(out.get("files")) or "voice" in out)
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
    elif kind == UPLOAD:
        out["upload"] = upload_id(body.get("upload"))
        out["name"] = _file_name(body.get("name"))
        size = _int_from(body.get("size"), 0, "size")
        if size > MAX_FILE_BYTES:
            raise _malformed("a file is at most MAX_FILE_BYTES")
        digest = body.get("sha256")
        if not isinstance(digest, str) or not _DIGEST.match(digest):
            raise _malformed("sha256 is 64 lowercase hex characters")
        of = _int_from(body.get("of"), 1, "of")
        if of != max(1, math.ceil(size / CHUNK_BYTES)):
            raise _malformed("of is the file's chunk count")
        i = _int_from(body.get("i"), 0, "i")
        if i >= of:
            raise _malformed("i is below of")
        data = body.get("data")
        if not isinstance(data, str) or len(data) > 4 * math.ceil(CHUNK_BYTES / 3) or not _B64.match(data):
            raise _malformed("data is base64 of at most CHUNK_BYTES")
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise _malformed("data is base64 of at most CHUNK_BYTES") from None
        if len(raw) > CHUNK_BYTES:
            raise _malformed("data is base64 of at most CHUNK_BYTES")
        out.update({"size": size, "sha256": digest, "i": i, "of": of, "data": data})
    elif kind == REMINDERS:
        out["do"] = body.get("do", "list")
        if out["do"] not in REMINDER_ACTIONS:
            raise _malformed("do is list, pause, resume or delete")
        if out["do"] != "list":
            wanted = body.get("id")
            if not isinstance(wanted, str) or not _REMINDER_ID.match(wanted):
                raise _malformed("id is a reminder's")
            out["id"] = wanted
    elif kind == RING:
        wanted = body.get("id")
        if not isinstance(wanted, str) or not _RING_ID.match(wanted):
            raise _malformed("id is a reminder's that came round")
        if body.get("did") not in RING_ACTIONS:
            raise _malformed("did is answer or decline")
        out.update(id=wanted, did=body["did"])
    elif kind == PHONE_ANSWER:
        out.update(_phone_answer(body))
    elif kind == WATCH:
        out["do"] = body.get("do")
        if out["do"] not in WATCH_ACTIONS:
            raise _malformed("do is invite, remove or leave")
        if body.get("owner") is not None:
            out["owner"] = _string(body, "owner", 64)  # who the guest knows their host as, for the Watch to show
    elif kind == ATTACH:
        out["upload"] = upload_id(body.get("upload"))
    elif kind == FILE:
        out["file"] = offer_id(body.get("file"))
        out["from"] = _int_from(body.get("from"), 0, "from")
    elif kind == PUSH:
        out["relay_url"] = _string(body, "relay_url", 512)
        out["code"] = _string(body, "code", 64)
        out["installation_id"] = _string(body, "installation_id", 128)
        e2e = body.get("e2e")
        if (not isinstance(e2e, dict) or not isinstance(e2e.get("kid"), str) or not _E2E_KID.match(e2e["kid"])
                or not isinstance(e2e.get("secret"), str) or not _E2E_SECRET.match(e2e["secret"])):
            raise _malformed("e2e is a kid of 32 lowercase hex and a 32-byte base64url secret")
        out["e2e"] = {"kid": e2e["kid"], "secret": e2e["secret"]}
    return out
