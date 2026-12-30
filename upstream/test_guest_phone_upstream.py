"""A guest's own phone against a real Hermes: the bot's tool in a guest's turn, the ask through the
mailbox to the device that wrote, its answer back, and everyone else hearing nothing. The rig, and what
is made up in it, is test_guest_lane_upstream's; so is what the phones answer.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from typing import Any, Optional

import pytest

from test_gateway_listener import ConduitSocket, _resume, _submit
from test_guest_lane_upstream import Guest, Host, host, mei  # noqa: F401 - the rig's fixtures

ALL = ("calendar", "reminders", "location")


def tool(**args: Any) -> str:
    """As a model calls it: Hermes keeps a plugin's tools behind Tool Search."""
    return f"CALL tool_call {json.dumps({'calls': [{'name': 'conduit_guest_phone', 'arguments': args}]})} END"


def events(word: str) -> dict:
    return {"events": [{"title": word, "start": "2026-12-27T15:00", "end": "2026-12-27T15:30", "all_day": False}],
            "more": False, "zone": "America/New_York"}


def write(guest: Guest, text: str, chat: Optional[str] = None, phone: Optional[tuple] = ALL) -> str:
    turn = "turn-" + secrets.token_hex(6)
    guest.post("guest.send", {"req": "s-" + turn, "turn": turn, "chat": chat or "new", "text": text,
                              "zone": "America/New_York", **({} if chat else {"bot": guest.host.bot}),
                              **({} if phone is None else {"phone": list(phone)})})
    return turn


def said(guest: Guest, text: str, chat: Optional[str] = None, phone: Optional[tuple] = ALL) -> dict:
    """How a turn that calls the tool goes: its ask, or its end. Hermes keeps "no guest here yet" for
    30 s; the same chat has the tool after that."""
    deadline = time.monotonic() + 45
    while True:
        turn = write(guest, text, chat, phone)
        heard = guest.until(lambda k, b: k in ("guest.phone", "guest.done", "guest.failed") and b.get("turn") == turn)
        if "is not available in this session" not in heard.get("text", "") or time.monotonic() > deadline:
            return heard
        time.sleep(5)


def asked(guest: Guest, chat: Optional[str] = None, **args: Any) -> dict:
    ask = said(guest, tool(**{"what": "calendar", **args}), chat)
    assert ask["kind"] in ALL, json.dumps(ask)  # whole: pytest cuts a dict short, and its text says why; the body's own kind: an end has none of these
    return ask


def answer(guest: Guest, ask: dict, word: str) -> dict:
    return guest.ask("guest.phone.answer", ask=ask["ask"], ok=True, data=events(word))


def quiet(word: str, *guests: Guest) -> None:
    for guest in guests:
        with pytest.raises(AssertionError, match="the guest heard only"):
            guest.until(lambda kind, body: kind == "guest.phone" or word in json.dumps(body), timeout=2)


def on_disk(host: Host) -> bytes:
    return b"".join(path.read_bytes() for path in (host.home / "conduit-guests").glob("phone.db*"))


def test_the_phone_that_wrote_answers_and_nobody_else_hears(host: Host, mei: Guest) -> None:
    ben = host.join("Ben", "private")
    invite = host.owner("POST", "guests/invites", {"name": "Ben", "mode": "private", "bots": [host.bot], "owner": "Host",
                                                   "guest_id": ben.id})
    tablet = Guest(host, "Ben-tablet")
    tablet.join(invite["url"])
    assert tablet.id == ben.id
    ask = asked(ben)
    assert (ask["audience"], ask["bot"], ask["kind"]) == ("private", host.bot, "calendar") and ask["from"] == ask["to"]
    for other in (tablet, mei):
        assert answer(other, ask, "Forged")["code"] == "over"
    assert answer(ben, ask, "Zebrafinch")["ok"]
    assert "Zebrafinch" in ben.end(ask["turn"])["text"]
    quiet("Zebrafinch", tablet, mei)
    assert b"Zebrafinch" not in on_disk(host)
    chat = ben.chat_of(ask["turn"])
    assert chat in host.owner("GET", "guests")["private_sessions"]
    assert mei.ask("guest.page", chat=chat)["code"] == "not_yours"
    # The next message, written on the tablet, asks the tablet.
    heard = len(ben.got)
    ask = asked(tablet, chat)
    assert tablet.ask("guest.phone.answer", ask=ask["ask"], ok=False, code="denied")["ok"]
    assert "chose not to share" in tablet.end(ask["turn"])["text"]
    ben.ask("guest.bots")
    assert "guest.phone" not in [kind for kind, _ in ben.got[heard:]]


def test_a_shared_chat_says_so_and_a_stop_ends_the_ask(host: Host, mei: Guest) -> None:
    ask = asked(mei, mei.chat, what="location")
    assert ask["audience"] == "shared" and "from" not in ask
    mei.ask("guest.stop", turn=ask["turn"])
    assert mei.end(ask["turn"])["code"] == "stopped"
    late = mei.ask("guest.phone.answer", ask=ask["ask"], ok=True,
                   data={"location": {"lat": 1.0, "lon": 1.0, "accuracy_m": 100, "at": 1}})
    assert late["code"] == "over"


def test_a_removed_guests_answer_reaches_nobody(host: Host) -> None:
    host.owner("POST", "rooms/setup", {"ceiling": ["terminal", "web"]})
    cal = host.join("Cal", "private")
    ask = asked(cal)
    host.owner("DELETE", f"guests/{cal.id}")
    cal.until(lambda kind, body: kind == "guest.revoked")
    with pytest.raises(cal.parts.room_mailbox.MailboxError):
        cal.post("guest.phone.answer", {"req": "ans-0001", "ask": ask["ask"], "ok": True, "data": events("Ostrich")})
    assert ask["ask"].encode() not in on_disk(host) and cal.id.encode() not in on_disk(host)


def test_only_what_the_writing_device_offers_is_asked(host: Host, mei: Guest) -> None:
    assert "can't share this" in said(mei, tool(what="calendar"), mei.chat, None)["text"]
    assert "haven't turned Location on" in said(mei, tool(what="location"), mei.chat, ("calendar",))["text"]

    async def script(sock: ConduitSocket) -> str:
        made = await sock.result("session.create", {})
        chat = made.get("stored_session_id") or made["session_id"]
        await sock.result("session.resume", _resume(chat, omit_messages=True))
        sock.events.clear()
        await sock.result("prompt.submit", _submit(chat, tool(what="calendar")))
        return (await sock.event(chat, "message.complete"))["payload"]["text"]

    heard, deadline = len(mei.got), time.monotonic() + 45
    # The owner's chat can hold an older "not offered" for 30 s too (said, above): refused either way.
    while "is not available in this session" in (text := host.socket(script)) and time.monotonic() < deadline:
        time.sleep(5)
    assert "only reads a guest's own phone" in text
    mei.ask("guest.bots")
    assert "guest.phone" not in [kind for kind, _ in mei.got[heard:]]


def test_the_answer_comes_back_through_a_dashboard_that_reads_the_mailbox(host: Host, mei: Guest) -> None:
    """The tool waits in the gateway while another process takes the guest's envelopes."""
    if not os.path.exists("/proc/locks"):
        pytest.skip("reads the lease's holder from /proc/locks")
    host.give_lane_to_dashboard()
    deadline = time.monotonic() + 60
    while True:  # "busy" or off while the gateway is still starting
        turn = mei.send("Are you back?", mei.chat)
        if mei.until(lambda k, b: k == "guest.reply" and b.get("req") == "s-" + turn)["ok"]:
            break
        assert time.monotonic() < deadline
        time.sleep(1)
    mei.end(turn)
    ask = asked(mei, mei.chat)
    assert answer(mei, ask, "Kookaburra")["ok"]
    assert "Kookaburra" in mei.end(ask["turn"])["text"]
