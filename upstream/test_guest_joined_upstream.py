"""A guest's page after Hermes itself joined messages and compacted the chat (guest_joined), on a real Hermes:
by the owner's command, and by itself as a turn starts in a chat grown past its limit."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid

import pytest
import yaml

from test_gateway_listener import _mutate, _resume
from test_guest_lane_upstream import ConduitSocket, Guest, Host, _Model
from test_guest_reminders_upstream import came, due_now, host, set_one  # noqa: F401

HIDDEN = "[Conduit update: made-up hidden note]"
# Hermes keeps the newest 10,000 to 15,000 tokens as they are: twelve of these are about twice that, so there is
# always an older part to sum up, however many turns the reminder took (notifier#2163).
LONG = " and a few more words so there is something to sum up" * 180


def rows(host: Host, where: str, *values: object) -> list:  # noqa: F811
    with contextlib.closing(sqlite3.connect(f"{(host.bot_home / 'state.db').as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(f"SELECT id, content, absorbed_message_uids FROM messages WHERE role='user' AND {where} ORDER BY id",
                          values).fetchall()


def compacted(host: Host, guest: Guest, inside: str, by: str) -> tuple:  # noqa: F811
    """The live row that has ``inside`` once Hermes compacted the chat, as stored."""
    if by == "command":
        async def script(sock: ConduitSocket) -> dict:
            snapshot = await sock.result("session.resume", _resume(guest.chat, omit_messages=True))
            return await sock.result("session.mutate", _mutate(snapshot, guest.chat, "compress", {"partial": True, "keep_last": 2},
                                                               fences_generation=True))

        done = host.socket(script)
        assert done["operation"] == "compress" and done.get("status") != "noop", done
    else:  # the next turn finds the chat past its limit and compacts it first
        kept = yaml.safe_load((host.home / "config.yaml").read_text())
        host.kill()
        (host.home / "config.yaml").write_text(yaml.safe_dump({**kept, "compression": {"threshold_tokens": 9000}}))
        try:
            host.start()
            _Model.prompt_tokens = 20_000  # Hermes goes by what the model counted, not by its own guess
            until_taken(guest, "One that is counted")
            _Model.prompt_tokens = 2_000
            until_taken(guest, "One that starts it")
        finally:
            _Model.prompt_tokens = 7
            host.kill()
            (host.home / "config.yaml").write_text(yaml.safe_dump(kept))
            host.start()
    assert rows(host, "session_id=? AND active=0", guest.chat), f"nothing compacted:\n{host.log()[-3000:]}"
    return rows(host, "session_id=? AND active=1 AND instr(content, ?)", guest.chat, inside)[0]


def until_taken(guest: Guest, text: str) -> None:
    deadline = time.monotonic() + 60
    while True:  # off or "busy" while the gateway is still starting
        turn = guest.send(text, guest.chat)
        if guest.until(lambda k, b: k == "guest.reply" and b.get("req") == "s-" + turn)["ok"]:
            break
        assert time.monotonic() < deadline
        time.sleep(1)
    guest.end(turn)


def newcomer(host: Host) -> Guest:  # noqa: F811
    host.owner("POST", "rooms/setup", {"ceiling": ["terminal", "web"]})
    guest = host.join("Mei", "private")
    first = guest.send("Hello")
    guest.end(first)
    guest.chat = guest.chat_of(first)
    for n in range(12):
        guest.end(guest.send(f"Earlier {n}{LONG}", guest.chat))
    return guest


def pages(guest: Guest) -> list:
    """The whole chat as a client pages it, oldest first."""
    out, before = [], None
    while True:
        page = guest.ask("guest.page", chat=guest.chat, **({} if before is None else {"before": before}))["data"]
        assert all(before is None or m["id"] < before for m in page["messages"])
        out = page["messages"] + out
        if not page["more"] or not page["messages"]:
            break
        before = page["messages"][0]["id"]
    ids = [m["id"] for m in out]
    assert ids == sorted(set(ids)) and all(0 < i < 2 ** 53 for i in ids)
    return out


def around(messages: list, text: str, count: int) -> list:
    at = [m["text"] for m in messages].index(text)
    return [(m["role"], m.get("author"), m["text"]) for m in messages[at + 1 - count:at + 1]]


@pytest.mark.parametrize("by", ["command", "itself"])
def test_a_reminder_and_the_next_message_each_keep_their_writer(host: Host, by: str) -> None:  # noqa: F811
    mei = newcomer(host)
    kept = set_one(mei, "Take the bread out", how="message")
    due_now(host, kept)
    came(mei, "Take the bread out")
    deadline = time.monotonic() + 60
    while mei.ask("guest.page", chat=mei.chat)["data"]["messages"][-1]["text"] != "Take the bread out":
        assert time.monotonic() < deadline
        time.sleep(1)
    mei.end(mei.send("It smells lovely", mei.chat))
    mei.end(mei.send("What is next?", mei.chat))
    row = compacted(host, mei, "no reply asked for]\nTake the bread out", by)
    if by == "command":
        assert "It smells lovely" in row[1], ("Hermes joined nothing here", row)
    else:
        assert "It smells lovely" in row[1] or row[1].startswith("[CONTEXT"), ("Hermes left the reminder's row as it was", row)
    page = pages(mei)
    me = {"id": mei.id, "name": "Mei"}
    assert around(page, "It smells lovely", 2) == [("assistant", None, "Take the bread out"), ("user", me, "It smells lovely")], (row, page)
    assert not [m for m in page if m.get("author") == "owner" and "It smells" in m["text"]]
    assert pages(mei) == page, "the same ids each time"
    until_taken(mei, "Still here")  # and the chat goes on
    assert pages(mei)[-2]["text"] == "Still here"


@pytest.mark.parametrize("by", ["command", "itself"])
@pytest.mark.parametrize("words,kind", [(HIDDEN, "hidden"), ("The owner typed this", None)], ids=["hidden", "owner"])
def test_a_message_joined_to_the_next_is_its_own_writers_or_hidden(host: Host, words, kind, by: str) -> None:  # noqa: F811
    """The first message is put in the store as one stands alone; the joining and the compaction are Hermes'."""
    mei = newcomer(host)
    host.kill()
    with contextlib.closing(sqlite3.connect(host.bot_home / "state.db", timeout=20)) as db, db:
        db.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid, display_kind, active, compacted) "
                   "VALUES (?, 'user', ?, ?, ?, ?, 1, 0)", (mei.chat, words, time.time(), uuid.uuid4().hex, kind))
    host.start()
    until_taken(mei, "After the note")
    mei.end(mei.send("And one more", mei.chat))
    row = compacted(host, mei, "After the note", by)
    assert words in row[1]
    page = pages(mei)
    mine = ("user", {"id": mei.id, "name": "Mei"}, "After the note")
    if kind == "hidden":
        assert HIDDEN not in json.dumps(page), (row, page)
        assert around(page, "After the note", 1) == [mine]
    else:
        assert around(page, "After the note", 2) == [("user", "owner", words), mine], (row, page)


def test_the_message_of_a_turn_compacted_midway_stays(host: Host) -> None:  # noqa: F811
    """Hermes compacts between the turn's tool call and its reply: its message is shown once, under its writer."""
    mei = newcomer(host)
    kept = yaml.safe_load((host.home / "config.yaml").read_text())
    host.kill()
    (host.home / "config.yaml").write_text(yaml.safe_dump({**kept, "compression": {"threshold_tokens": 9000}}))
    try:
        host.start()
        until_taken(mei, "Ready?")
        _Model.prompt_tokens = 20_000
        set_one(mei, "Water the plants", how="message")
    finally:
        _Model.prompt_tokens = 7
        host.kill()
        (host.home / "config.yaml").write_text(yaml.safe_dump(kept))
        host.start()
    assert rows(host, "session_id=? AND active=0", mei.chat), f"nothing compacted:\n{host.log()[-3000:]}"
    page = pages(mei)
    asked = [m for m in page if m["role"] == "user" and "Water the plants" in m["text"]]
    assert [m["author"] for m in asked] == [{"id": mei.id, "name": "Mei"}], (rows(host, "session_id=? AND active=1", mei.chat), page)
    assert asked[0]["text"].startswith("CALL"), asked
