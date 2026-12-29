"""Hermes' own past-chat search in a guest's turn: the tool's stored answer, not what a model says of it."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid

import pytest

from test_gateway_listener import _resume, _submit
from test_guest_joined_upstream import until_taken
from test_guest_lane_upstream import ConduitSocket, Guest, Host, _held
from test_guest_owner_chats_upstream import owners
from test_guest_reminders_upstream import host  # noqa: F401

UNSEEN = ("lonehidden", "joinhidden", "toolanswer", "toolargument")


def rows(host: Host, sql: str, *values: object) -> list:  # noqa: F811
    with contextlib.closing(sqlite3.connect(f"{(host.bot_home / 'state.db').as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(sql, values).fetchall()


@pytest.fixture(scope="module")
def chat(host: Host) -> str:  # noqa: F811
    """An owner's chat with a hidden note, one Hermes joined to a guest's words, and a tool's call and answer."""
    chat = owners(host, "Talk about marmalade")[0]
    early = joined(host, "Ada", "private")
    host.kill()
    with contextlib.closing(sqlite3.connect(host.bot_home / "state.db", timeout=20)) as db, db:
        def add(role: str, content: str, kind=None, live=1, uid=None, held=None, calls=None, tool=None) -> str:
            uid = uid or uuid.uuid4().hex
            db.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid, display_kind, active, compacted, "
                       "absorbed_message_uids, tool_calls, tool_call_id, tool_name) VALUES (?,?,?,?,?,?,?,0,?,?,?,?)",
                       (chat, role, content, time.time(), uid, kind, live, held, calls, "c1" if tool else None, tool))
            return uid
        add("user", "lonehidden zirconium", "hidden")
        add("assistant", "fine")
        note = add("user", "joinhidden palladium", "hidden", 0)
        words = add("user", "[Mei is writing.]\nvisible marzipan", None, 0)
        add("user", "joinhidden palladium\n\n[Mei is writing.]\nvisible marzipan", None, 1, note, json.dumps([words]))
        add("assistant", "looking", calls=json.dumps([{"id": "c1", "type": "function", "function": {
            "name": "read_file", "arguments": json.dumps({"path": "/toolargument"})}}]))
        add("tool", "toolanswer rhodium", tool="read_file")
        add("assistant", "done with marzipan")
    host.start()
    until_taken(early, "Are you back?")  # a join is refused, and not asked again, while the gateway still starts
    return chat


@pytest.fixture(scope="module")
def mei(host: Host, chat: str) -> Guest:  # noqa: F811
    return joined(host, "Mei", "shared")


def joined(host: Host, name: str, mode: str) -> Guest:  # noqa: F811
    host.owner("POST", "rooms/setup", {"ceiling": ["terminal", "web", "session_search"]})
    guest = host.join(name, mode)
    first = guest.send("Hello")
    guest.end(first)
    guest.chat = guest.chat_of(first)
    return guest


def answer(host: Host, session: str) -> str:  # noqa: F811
    return rows(host, "SELECT content FROM messages WHERE session_id=? AND role='tool' ORDER BY id DESC LIMIT 1", session)[0][0]


def asks(guest: Guest, **args: object) -> dict:
    guest.end(guest.send("CALL session_search " + json.dumps(args) + " END", guest.chat))
    got = answer(guest.host, guest.chat)
    said = {**json.loads(got), "query": ""}  # it repeats what was asked
    assert not [word for word in UNSEEN if word in json.dumps(said)], got
    return said


def test_a_search_finds_what_a_guest_sees_and_nothing_else(host: Host, chat: str, mei: Guest) -> None:  # noqa: F811
    entry, = asks(mei, query="marzipan")["results"]
    assert entry["session_id"] == chat and ">>>marzipan<<<" in entry["snippet"]
    texts = [m["content"] for name in ("bookend_start", "messages", "bookend_end") for m in entry[name]]
    assert "[Mei is writing.]\nvisible marzipan" in texts and "Talk about marmalade" in texts and "looking" in texts
    assert [r["session_id"] for r in asks(mei, query="marmalade")["results"]] == [chat]
    assert all(r["snippet"] for r in asks(mei, query="marzipan", session_id=chat)["results"])
    for hidden in ("palladium", "zirconium", "toolargument"):
        assert asks(mei, query=hidden)["results"] == [], hidden
    assert asks(mei, query="rhodium", role_filter="tool")["results"] == []


def test_a_read_and_a_scroll_too(host: Host, chat: str, mei: Guest) -> None:  # noqa: F811
    last, = rows(host, "SELECT MAX(id) FROM messages WHERE session_id=? AND role='assistant'", chat)[0]
    for args in ({}, {"around_message_id": last}):
        got = asks(mei, session_id=chat, **args)
        assert got["success"], got
        texts = [m["content"] for m in got["messages"]]
        assert "[Mei is writing.]\nvisible marzipan" in texts and "done with marzipan" in texts and "looking" in texts
        assert [c["function"]["name"] for m in got["messages"] for c in m.get("tool_calls", ())] == ["read_file"]
    assert "Talk about marmalade" in [r["preview"] for r in asks(mei)["results"]]


def test_the_owners_own_search_has_it_all(host: Host, chat: str, mei: Guest) -> None:  # noqa: F811
    async def script(sock: ConduitSocket) -> str:
        made = await sock.result("session.create", {})
        own = made.get("stored_session_id") or made["session_id"]
        await sock.result("session.resume", _resume(own, omit_messages=True))
        await sock.result("prompt.submit", _submit(own, "CALL session_search " + json.dumps({"session_id": chat}) + " END"))
        await sock.event(own, "message.complete")
        return own

    got = answer(host, host.socket(script))
    assert all(word in got for word in UNSEEN), got


def test_a_private_guest_still_finds_only_their_own(host: Host, chat: str, mei: Guest) -> None:  # noqa: F811
    ben = joined(host, "Ben", "private")
    assert asks(ben, query="marzipan")["results"] == []
    assert asks(ben, session_id=chat)["success"] is False
    assert [m["content"] for m in asks(ben, session_id=ben.chat).get("messages", ())][:2] in (
        ["[Ben is writing.]\nHello", "Sunny and warm."], [])
    assert asks(mei, session_id=ben.chat)["success"] is False


def test_one_removed_mid_turn_finds_nothing_more(host: Host, chat: str) -> None:  # noqa: F811
    cal = joined(host, "Cal", "shared")
    assert asks(cal, query="marzipan")["results"]
    asked = answer(host, cal.chat)
    turn = cal.send('HOLD removed CALL session_search {"query": "marmalade"} END', cal.chat)
    cal.heard(turn, "guest.stream")
    host.owner("DELETE", f"guests/{cal.id}")
    cal.until(lambda kind, body: kind == "guest.revoked")
    _held("removed").set()
    time.sleep(6)
    after = answer(host, cal.chat)
    assert after == asked or json.loads(after)["success"] is False, after
