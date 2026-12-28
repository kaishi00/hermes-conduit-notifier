"""A guest's reminders against a real Hermes: the bot's tool in a guest's turn, the lane's own
scheduler in the gateway and in a standalone dashboard, and Hermes' note written into the guest's
chat with no turn. The rig, and what is made up in it, is test_guest_lane_upstream's.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import time
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest

from test_gateway_listener import ConduitSocket, _resume, _submit
from test_guest_lane_upstream import Guest, Host, _held, _Model, host, mei  # noqa: F401 - the rig's fixtures

ZONE = "America/New_York"


def tool(**args: Any) -> str:
    """As a model calls it: Hermes keeps a plugin's tools behind Tool Search."""
    return f"CALL tool_call {json.dumps({'calls': [{'name': 'conduit_reminders', 'arguments': args}]})} END"


def said(guest: Guest, chat: Optional[str] = None, **args: Any) -> str:
    return guest.end(guest.send(tool(**args), chat or guest.chat))["text"]


def rows(guest: Guest) -> list:
    return guest.ask("guest.reminders", zone=ZONE)["data"]["reminders"]


def set_one(guest: Guest, text: str, chat: Optional[str] = None, **more: Any) -> dict:
    guest.ask("guest.reminders", zone=ZONE)
    deadline = time.monotonic() + 45
    while True:
        answer = said(guest, chat, action="create", text=text, in_minutes=60, **more)
        # Hermes keeps "no guest here yet" for 30 s; the same chat has the tool after that.
        if "is not available in this session" not in answer or time.monotonic() > deadline:
            break
        time.sleep(5)
    assert "reaches_them" in answer, answer
    return next(row for row in rows(guest) if row["text"] == text)


def due_now(host: Host, reminder: dict, late: int = 0) -> int:
    """Brings its time forward in the lane's own store, instead of an hour's wait."""
    at = int(time.time()) - late
    start = datetime.fromtimestamp(at - 60, ZoneInfo(ZONE)).strftime("%Y-%m-%dT%H:%M")
    with contextlib.closing(sqlite3.connect(host.home / "conduit-guests" / "reminders.db", timeout=10)) as db, db:
        assert db.execute("UPDATE reminders SET next_at=?, start=? WHERE id=?",
                          (at, start, reminder["id"])).rowcount == 1
    return at


def came(guest: Guest, text: str) -> dict:
    return guest.until(lambda kind, body: kind == "guest.reminder" and body["text"] == text)


def quiet(guest: Guest, text: str, seconds: float = 4) -> None:
    with pytest.raises(AssertionError, match="the guest heard only"):
        guest.until(lambda kind, body: kind == "guest.reminder" and body["text"] == text, timeout=seconds)


def test_a_guest_sets_one_and_only_they_hear_it(host: Host, mei: Guest) -> None:
    ben = host.join("Ben", "private")
    first = ben.send("Hello")
    ben.end(first)
    ben.chat = ben.chat_of(first)
    kept = set_one(ben, "Water the plants", how="message")
    assert (kept["how"], kept["zone"], kept["paused"], kept["repeat"]) == ("message", ZONE, False, None)
    assert abs(kept["at"] - time.time() - 3600) < 90
    assert not [row for row in rows(mei) if row["text"] == "Water the plants"]
    assert mei.ask("guest.reminders", do="delete", id=kept["id"])["code"] == "gone"
    turns = len(host.queue())
    heard = len(_Model.heard)
    at = due_now(host, kept)
    body = came(ben, "Water the plants")
    assert (body["due"], body["bot"], body["chat"]) == (at, "default", ben.chat)
    last = ben.ask("guest.page", chat=ben.chat)["data"]["messages"][-1]
    assert (last["role"], last["text"]) == ("assistant", "Water the plants")
    assert len(host.queue()) == turns and len(_Model.heard) == heard, "a reminder runs no turn"
    assert rows(ben) == []
    quiet(mei, "Water the plants", 2)
    # The chat goes on, and the bot has read it.
    assert ben.end(ben.send("Thanks", ben.chat))["text"] == "Sunny and warm."
    assert ben.chat in host.owner("GET", "guests")["private_sessions"]


def test_pause_resume_and_delete_from_the_list(host: Host, mei: Guest) -> None:
    kept = set_one(mei, "Stretch", repeat="daily")
    assert kept["repeat"] == {"unit": "day", "interval": 1}
    paused, = [r for r in mei.ask("guest.reminders", do="pause", id=kept["id"])["data"]["reminders"]]
    assert paused["paused"] and paused["at"] is None
    due_now(host, kept)
    quiet(mei, "Stretch")
    back, = mei.ask("guest.reminders", do="resume", id=kept["id"])["data"]["reminders"]
    assert back["at"] > time.time()
    due_now(host, kept)
    came(mei, "Stretch")
    again, = rows(mei)
    assert again["at"] > time.time() + 60  # its next day stands
    assert mei.ask("guest.reminders", do="delete", id=kept["id"])["data"]["reminders"] == []


def test_a_message_waits_for_the_turn_in_its_chat(host: Host, mei: Guest) -> None:
    kept = set_one(mei, "Take the bread out", how="message")
    turn = mei.send("HOLD bread tell me a story", mei.chat)
    mei.heard(turn, "guest.stream")
    due_now(host, kept)
    came(mei, "Take the bread out")  # the notification doesn't wait
    page = mei.ask("guest.page", chat=mei.chat)["data"]["messages"]
    assert "Take the bread out" not in [m["text"] for m in page]
    _held("bread").set()
    mei.end(turn)
    deadline = time.monotonic() + 60
    while True:
        last = mei.ask("guest.page", chat=mei.chat)["data"]["messages"][-1]
        if (last["role"], last["text"]) == ("assistant", "Take the bread out"):
            break
        assert time.monotonic() < deadline, (last, host.log())
        time.sleep(2)


def test_the_owner_cant_set_one_and_a_guest_can_in_their_chat(host: Host, mei: Guest) -> None:
    async def script(sock: ConduitSocket) -> str:
        made = await sock.result("session.create", {})
        chat = made.get("stored_session_id") or made["session_id"]
        await sock.result("session.resume", _resume(chat, omit_messages=True))
        sock.events.clear()
        await sock.result("prompt.submit", _submit(chat, tool(action="create", text="Mine", in_minutes=5)))
        done = await sock.event(chat, "message.complete")
        return chat, done["payload"]["text"]

    chat, answer = host.socket(script)
    assert "only sets reminders for a guest" in answer, answer
    kept = set_one(mei, "Feed the cat", chat=chat, how="message")
    due_now(host, kept)
    body = came(mei, "Feed the cat")
    assert body["chat"] not in (chat, mei.chat)  # a chat of their own, never the owner's
    texts = [m["text"] for m in mei.ask("guest.page", chat=chat)["data"]["messages"]]
    assert "Feed the cat" not in texts


@pytest.mark.parametrize("lane", ["gateway", "dashboard"])
def test_one_due_while_the_host_was_off_comes_once(host: Host, mei: Guest, lane: str) -> None:
    if lane == "dashboard":
        if not os.path.exists("/proc/locks"):
            pytest.skip("reads the lease's holder from /proc/locks")
        host.give_lane_to_dashboard()
    text = f"Call Mum ({lane})"
    deadline = time.monotonic() + 60
    while True:  # "busy" or off while the gateway is still starting
        after = mei.send("Are you back?", mei.chat)
        if mei.until(lambda k, b: k == "guest.reply" and b.get("req") == "s-" + after)["ok"]:
            break
        assert time.monotonic() < deadline
        time.sleep(1)
    mei.end(after)
    kept = set_one(mei, text)
    if lane == "gateway":
        host.kill()
        at = due_now(host, kept, late=600)
        host.start()
    else:
        at = due_now(host, kept, late=600)
    assert came(mei, text)["due"] == at
    host.kill()
    host.start()
    time.sleep(5)
    mei.ask("guest.reminders")
    assert len([1 for kind, body in mei.got if kind == "guest.reminder" and body["text"] == text]) == 1


def test_a_removed_guests_reminders_go(host: Host) -> None:
    host.owner("POST", "rooms/setup", {"ceiling": ["terminal", "web"]})
    cal = host.join("Cal", "shared")
    first = cal.send("Hello")
    cal.end(first)
    cal.chat = cal.chat_of(first)
    set_one(cal, "Never sent", repeat="daily")
    host.owner("DELETE", f"guests/{cal.id}")
    cal.until(lambda kind, body: kind == "guest.revoked")
    with contextlib.closing(sqlite3.connect(host.home / "conduit-guests" / "reminders.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM reminders WHERE guest=?", (cal.id,)).fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM deliveries WHERE guest=?", (cal.id,)).fetchone() == (0,)


def another_device(host: Host, guest: Guest) -> Guest:
    invite = host.owner("POST", "guests/invites", {"name": "Mei", "mode": "shared", "bots": [host.bot],
                                                   "guest_id": guest.id, "owner": "Host"})
    other = Guest(host, f"{guest.id}-other")
    other.join(invite["url"])
    assert other.id == guest.id and other.device != guest.device
    return other


def test_one_that_calls_rings_once_and_speaks_on_one_device(host: Host, mei: Guest) -> None:
    other = another_device(host, mei)
    for device in (mei, other):
        device.ask("guest.reminders", zone=ZONE, rings=True)
    kept = set_one(mei, "Leave for the train", how="call")
    assert kept["how"] == "call"
    for device in (mei, other):  # setting it said nothing of ringing, as an older app's message does
        device.ask("guest.reminders", zone=ZONE, rings=True)
    time.sleep(3)  # Hermes names the chat it was set in
    turns, heard = len(host.queue()), len(_Model.heard)
    due_now(host, kept)
    first, second = came(mei, "Leave for the train"), came(other, "Leave for the train")
    assert first["ring"] == second["ring"] and first["ring"]["until"] > time.time()
    won = mei.ask("guest.ring", id=first["id"], did="answer")
    assert won["data"]["text"] == "Leave for the train"
    assert other.ask("guest.ring", id=first["id"], did="answer")["code"] == "taken"
    assert other.until(lambda kind, body: kind == "guest.ring_over")["outcome"] == "answered"
    assert (len(host.queue()), len(_Model.heard)) == (turns, heard), "a call runs no turn and asks no model"
    host.kill()
    host.start()
    time.sleep(5)
    assert mei.ask("guest.ring", id=first["id"], did="answer")["ok"], "its answer outlives a restart"
    for device in (mei, other):
        assert len([1 for kind, body in device.got if kind == "guest.reminder" and body["id"] == first["id"]]) == 1
    assert len(host.queue()) == turns


def test_one_deleted_while_it_rings_stops(host: Host, mei: Guest) -> None:
    kept = set_one(mei, "Water the garden", how="call", repeat="daily")
    mei.ask("guest.reminders", zone=ZONE, rings=True)
    due_now(host, kept)
    body = came(mei, "Water the garden")
    assert body["ring"]["until"] > time.time()
    mei.ask("guest.reminders", do="delete", id=kept["id"], rings=True)
    over = mei.until(lambda kind, b: kind == "guest.ring_over" and b["id"] == body["id"])
    assert over["outcome"] == "withdrawn"
    assert mei.ask("guest.ring", id=body["id"], did="answer")["code"] == "gone"
