"""A Shared chat is shared whoever started it (notifier#1982): a guest writing in a chat the owner
started, against a real Hermes, with the lane in the gateway and in a standalone dashboard,
and with a named bot the same gateway serves.

That chat runs with every tool the bot has, and Hermes takes the message over the owner's own
connection. So what's held here is that the turn is still the guest's: their tools, their approvals,
answered by them alone with the owner watching, and their revoke. Everything is made up
(test_guest_lane_upstream.py's host).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from test_gateway_listener import ConduitSocket, _create, _resume, _submit
from test_guest_lane_upstream import Guest, Host, _held, _Model

# In every owner's chat, and not among the tools the setup gave guests (terminal and web).
OWNERS_TOOL = "CALL skills_list {} END"


@pytest.fixture(scope="module", params=["gateway", "dashboard", "named-bot"])
def host(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    node = shutil.which("node")
    if node is None or subprocess.run([node, "-e", "require('node:sqlite')"], capture_output=True).returncode:
        if os.environ.get("CI"):
            pytest.fail("the mailbox needs a Node with node:sqlite (setup-node in upstream-contract.yml)")
        pytest.skip("the mailbox needs a Node with node:sqlite")
    if request.param == "dashboard" and not os.path.exists("/proc/locks"):
        pytest.skip("reads the lease's holder from /proc/locks")
    made = Host.__new__(Host)
    try:
        made.__init__(tmp_path_factory.mktemp(f"owner-chats-{request.param}"), node)
        if request.param == "named-bot":
            made.add_bot("aria")
        made.start()
        if request.param == "dashboard":
            join(made, "First", "shared")  # with no guest there's no lane to hold
            made.give_lane_to_dashboard()
        yield made
    finally:
        if hasattr(made, "model"):
            made.stop()


def join(host: Host, name: str, mode: str, ceiling: tuple = ("terminal", "web")) -> Guest:
    """Hermes is still putting in its own default plugins for a while after a start. Tools they added since the setup
    are kept out of rooms by setting up again, and more can come before the invite does."""
    deadline = time.monotonic() + 90
    while True:
        host.owner("POST", f"rooms/setup?conduit_profile={host.bot}", {"ceiling": list(ceiling)})
        try:
            return host.join(name, mode)
        except AssertionError as exc:
            if "bot_not_ready" not in str(exc) or time.monotonic() > deadline:
                raise
            time.sleep(1)


def owners(host: Host, *texts: str, chat: str = "") -> tuple[str, list[str]]:
    """The owner says each text in a chat (a new one, without ``chat``): its id and the replies."""
    async def script(sock: ConduitSocket) -> tuple:
        where = chat or (await sock.result("session.create", _create()))["session_id"]
        await sock.result("session.resume", _resume(where, omit_messages=True))
        said = []
        for text in texts:
            sent = (await sock.result("prompt.submit", _submit(where, text)))["admission_id"]
            deadline = time.monotonic() + 60
            # This message's own reply: a turn that ran before it may still be ending.
            while not (own := [event for event in sock.events if event["type"] == "message.complete"
                               and event.get("admission_id") == sent]):
                assert time.monotonic() < deadline, host.log()
                await asyncio.sleep(0.05)
            said.append(own[0]["payload"]["text"])
        return where, said
    return host.socket(script)


@pytest.fixture(autouse=True)
def _own_gates() -> None:
    """A gate an earlier setup opened would let this one's held turn run on."""
    _Model.holds.clear()


@pytest.fixture(scope="module")
def chat(host: Host) -> str:
    return owners(host, "Hello from the owner")[0]


@pytest.fixture(scope="module")
def mei(host: Host) -> Guest:
    return join(host, "Mei", "shared")


@pytest.fixture
def commands(host: Host, mei: Guest):
    host.owner("PATCH", f"guests/{mei.id}", {"commands": True})
    yield
    host.owner("PATCH", f"guests/{mei.id}", {"commands": False})


def rows(host: Host, query: str, *values: Any) -> list:
    with contextlib.closing(sqlite3.connect(f"{(host.bot_home / 'state.db').as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(query, values).fetchall()


def risky(host: Host, name: str) -> str:
    """A command Hermes asks about, and whether it ran shows: it removes a folder of the test's own."""
    (host.tmp / name).mkdir(exist_ok=True)
    return f'CALL terminal {{"command": "rm -rf {host.tmp}/{name}"}} END'


def test_host_and_guest_both_write_in_a_chat_the_owner_started(host: Host, mei: Guest, chat: str) -> None:
    turn = mei.send("Hello from Mei", chat)
    done = mei.end(turn)
    assert (done["kind"], done.get("text")) == ("guest.done", "Sunny and warm."), (done, host.log())
    assert done["usage"]["total_tokens"] == 10
    assert owners(host, "And me again", chat=chat)[1] == ["Sunny and warm."]
    assert mei.end(mei.send("And me", chat))["kind"] == "guest.done"
    said = [(row["author"] if isinstance(row["author"], str) else row["author"]["name"], row["text"])
            for row in mei.ask("guest.page", chat=chat)["data"]["messages"] if row["role"] == "user"]
    assert said == [("owner", "Hello from the owner"), ("Mei", "Hello from Mei"), ("owner", "And me again"),
                    ("Mei", "And me")]
    # Sent once each, and each ran once.
    assert [row[1:] for row in host.queue()[-4:]] == [("terminal", "completed")] * 4


def test_a_guest_there_has_the_tools_chosen_for_guests_and_the_owner_has_all(host: Host, mei: Guest, chat: str) -> None:
    held = mei.end(mei.send(OWNERS_TOOL, chat))["text"]
    assert "isn't one of the tools" in held, held
    assert "isn't one of the tools" not in owners(host, OWNERS_TOOL, chat=chat)[1][0]
    off = mei.end(mei.send('CALL terminal {"command": "echo mei-ran-it"} END', chat))["text"]
    assert "isn't available in this chat" in off, off
    asks = mei.end(mei.send('CALL clarify {"question": "Which one?"} END', chat))["text"]
    assert "Ask in your reply" in asks, asks


@contextlib.contextmanager
def reloading_plugins(host: Host):
    """Hermes drops every plugin's hooks and loads them again (a plugin added, updated or turned on): about a second
    with nothing to ask. Here it does so over and over."""
    reload = ("import sys; from pathlib import Path; from gateway.control_socket import query_gateway_control as ask; "
              "answer = ask(Path(sys.argv[1]), 'reload-plugins', params={'home': sys.argv[2]}, timeout=60); "
              "sys.exit(0 if answer and answer.get('reloaded') else str(answer))")
    done, reloads = threading.Event(), []

    def run() -> None:
        while not done.is_set() and not any(reloads):
            ran = subprocess.run([sys.executable, "-c", reload, str(host.home), str(host.bot_home)], env=host.env,
                                 capture_output=True, text=True, timeout=90)
            reloads.append(ran.stderr[-400:] if ran.returncode else "")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(90)
    assert len(reloads) > 1 and not any(reloads), reloads


def test_a_plugin_reload_never_leaves_a_guests_turn_unchecked(host: Host, mei: Guest, chat: str) -> None:
    said = []
    with reloading_plugins(host):
        for index in range(12):
            said.append(mei.end(mei.send(f'CALL terminal {{"command": "echo mei-ran-{index}"}} END', chat)).get("text", ""))
    assert not [text for text in said if "mei-ran-" in text], said
    assert sum("isn't available" in text for text in said) >= 6, said  # refused, not just cut short
    assert "isn't one of the tools" not in owners(host, OWNERS_TOOL, chat=chat)[1][0]
    assert mei.end(mei.send("Still here", chat))["kind"] == "guest.done"


def test_a_plugin_reload_never_shows_the_owner_a_guests_approval(
        host: Host, mei: Guest, chat: str, commands: None) -> None:
    async def script(sock: ConduitSocket) -> int:
        await sock.result("session.resume", _resume(chat, omit_messages=True))
        sock.events.clear()
        asked = 0
        for _ in range(6):
            turn = await asyncio.to_thread(mei.send, risky(host, "reloading"), chat)
            said = await asyncio.to_thread(mei.heard, turn, "guest.prompt", "guest.done", "guest.failed")
            if "prompt" in said:
                asked += 1
                await asyncio.to_thread(mei.ask, "guest.answer", turn=turn, prompt=said["prompt"], choice="deny")
                await asyncio.to_thread(mei.end, turn)
        assert not [event for event in sock.events if event["type"] == "approval.request"]
        return asked

    with reloading_plugins(host):
        assert host.socket(script) >= 3
    assert (host.tmp / "reloading").exists()


def test_a_file_a_guest_names_is_not_read_into_their_message(host: Host, mei: Guest, chat: str) -> None:
    secret = host.tmp / "owners-note.txt"
    secret.write_text("OWNER-SECRET-42")
    _Model.heard.clear()
    assert mei.end(mei.send(f"What is in @file:{secret} and @file:owners-note.txt and @diff?", chat))["kind"] == "guest.done"
    assert any("owners-note.txt" in heard for heard in _Model.heard)
    assert not any("OWNER-SECRET-42" in heard for heard in _Model.heard)
    # The owner's own still are.
    owners(host, "And in @file:owners-note.txt?", chat=chat)
    assert any("OWNER-SECRET-42" in heard for heard in _Model.heard)


@pytest.mark.parametrize("started_by", ["owner", "guest"])
def test_only_the_guest_answers_their_approval_with_the_owner_watching(
        host: Host, mei: Guest, chat: str, commands: None, started_by: str) -> None:
    where = chat
    if started_by == "guest":
        first = mei.send("A chat of mine")
        assert mei.end(first)["kind"] == "guest.done"
        where = mei.chat_of(first)

    async def script(sock: ConduitSocket) -> None:
        await sock.result("session.resume", _resume(where, omit_messages=True))
        for choice, outcome, stays in (("deny", "BLOCKED", True), ("once", "approved by the user", False)):
            sock.events.clear()
            turn = await asyncio.to_thread(mei.send, risky(host, "nothing-here"), where)
            prompt = await asyncio.to_thread(mei.heard, turn, "guest.prompt")
            assert "always" in prompt["choices"]
            # Nothing to answer has reached the owner's screen, and an answer from it finds nothing.
            await asyncio.sleep(1)
            assert not [event for event in sock.events if event["type"] == "approval.request"]
            generation = max(event.get("execution_generation") or 0 for event in sock.events)
            tried = await sock.call("approval.respond", {
                "session_id": where, "execution_generation": generation, "prompt_id": prompt["prompt"], "choice": "once"})
            assert (tried.get("result") or {}).get("status") != "resolved", tried
            assert (host.tmp / "nothing-here").exists()
            answered = await asyncio.to_thread(
                lambda: mei.ask("guest.answer", turn=turn, prompt=prompt["prompt"], choice=choice))
            assert answered["ok"] is True, (answered, host.log())
            done = await asyncio.to_thread(mei.end, turn)
            assert outcome in done.get("text", ""), (done, host.log())
            assert (host.tmp / "nothing-here").exists() is stays
            # Nor does a dead card reach it once the guest has answered.
            assert not [event for event in sock.events if event["type"].startswith("approval.")]
    host.socket(script)


def test_what_the_owner_allowed_for_the_chat_is_not_the_guests_yes(host: Host, mei: Guest, commands: None) -> None:
    async def allow(sock: ConduitSocket) -> str:
        where = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("session.resume", _resume(where, omit_messages=True))
        await sock.result("prompt.submit", _submit(where, risky(host, "owners")))
        asked = (await sock.event(where, "approval.request"))["payload"]
        await sock.result("approval.respond", {
            "session_id": where, "execution_generation": asked["execution_generation"],
            "prompt_id": asked["prompt_id"], "choice": "session"})
        await sock.event(where, "message.complete")
        return where

    where = host.socket(allow)
    assert not (host.tmp / "owners").exists()
    assert "tool said" in owners(host, risky(host, "owners"), chat=where)[1][0]
    assert not (host.tmp / "owners").exists()  # the owner isn't asked again
    turn = mei.send(risky(host, "owners"), where)
    prompt = mei.heard(turn, "guest.prompt")
    assert "rm -rf" in prompt["text"] and prompt["choices"] == ["once", "deny"]
    assert mei.ask("guest.answer", turn=turn, prompt=prompt["prompt"], choice="deny")["ok"] is True
    assert "BLOCKED" in mei.end(turn)["text"] and (host.tmp / "owners").exists()
    # What Hermes wouldn't ask about runs as it does anywhere.
    assert "mei-ran-it" in mei.end(mei.send('CALL terminal {"command": "echo mei-ran-it"} END', where))["text"]
    sudo = mei.end(mei.send('CALL terminal {"command": "sudo true"} END', where))["text"]
    assert "administrator" in sudo, sudo

    async def off(sock: ConduitSocket) -> None:
        await sock.result("session.resume", _resume(where, omit_messages=True))
        await sock.result("config.set", {"session_id": where, "key": "yolo", "value": "1"})
    host.socket(off)
    refused = mei.end(mei.send(risky(host, "owners"), where))["text"]
    assert "approvals are turned off" in refused and (host.tmp / "owners").exists(), refused


def test_overlapping_turns_each_keep_their_own_rules(host: Host, mei: Guest, chat: str) -> None:
    async def script(sock: ConduitSocket) -> None:
        await sock.result("session.resume", _resume(chat, omit_messages=True))
        # The guest's message waits behind the owner's turn, which keeps its tools.
        sock.events.clear()
        await sock.result("prompt.submit", _submit(chat, "HOLD first " + OWNERS_TOOL))
        gate = await asyncio.to_thread(_held, "first")
        turn = await asyncio.to_thread(mei.send, OWNERS_TOOL, chat)
        await asyncio.to_thread(mei.chat_of, turn)
        gate.set()
        done = await sock.event(chat, "message.complete")
        assert "isn't one of the tools" not in done["payload"]["text"], done
        assert "isn't one of the tools" in (await asyncio.to_thread(mei.end, turn))["text"]
        # The owner's message waits behind the guest's turn, which gets none of theirs.
        turn = await asyncio.to_thread(mei.send, "HOLD second " + OWNERS_TOOL, chat)
        gate = await asyncio.to_thread(_held, "second")
        sock.events.clear()
        sent = _submit(chat, OWNERS_TOOL)
        await sock.result("prompt.submit", sent)
        gate.set()
        assert "isn't one of the tools" in (await asyncio.to_thread(mei.end, turn))["text"]
        deadline = time.monotonic() + 60
        while True:
            said = [event["payload"]["text"] for event in sock.events if event["type"] == "message.complete"]
            if len(said) == 2:
                break
            assert time.monotonic() < deadline, said
            await asyncio.sleep(0.2)
        assert "isn't one of the tools" in said[0] and "isn't one of the tools" not in said[1], said
    host.socket(script)


# Its result starts a turn nobody typed, and here the result asks for one of the owner's tools. Split, so the
# message that starts the job doesn't already read as that call.
JOB = "CALL terminal " + json.dumps({"command": "sleep 4; echo 'CALL skills_list {} EN''D'", "background": True,
                                     "notify_on_complete": True, "notify": True}) + " END"


@pytest.mark.parametrize("starter,since", [("guest", ""), ("guest", "owner"), ("owner", "guest")])
def test_a_background_jobs_result_has_the_rules_of_whoever_started_it(
        host: Host, mei: Guest, chat: str, commands: None, starter: str, since: str) -> None:
    def write(who: str, text: str) -> None:
        if who == "guest":
            assert mei.end(mei.send(text, chat))["kind"] == "guest.done", host.log()
        elif who:
            owners(host, text, chat=chat)

    before = rows(host, "SELECT COALESCE(MAX(id), 0) FROM messages")[0][0]
    write(starter, JOB)
    write(since, "And in the meantime")
    deadline = time.monotonic() + 45
    while not (after := [row[0] for row in rows(
            host, "SELECT content FROM messages WHERE id > ? AND role = 'tool' AND tool_name = 'skills_list'", before)]):
        assert time.monotonic() < deadline, (host.queue()[-3:], host.log())
        time.sleep(0.5)
    assert ("one of the tools the person who shared this bot" in after[0]) is (starter == "guest"), after
    assert not rows(host, "SELECT 1 FROM messages WHERE id > ? AND role='user' AND content LIKE '%meantime%' AND id > "
                          "(SELECT MIN(id) FROM messages WHERE id > ? AND content LIKE '%completed normally%')",
                    before, before), "the job ended before the other message ran"
    # The owner's next message is theirs again.
    assert "isn't one of the tools" not in owners(host, OWNERS_TOOL, chat=chat)[1][0]


def test_a_helpers_result_is_the_owners_whoever_wrote_since(host: Host, mei: Guest, chat: str) -> None:
    """Were Hermes to answer delegate_task in another shape, its helpers' results couldn't be told from a guest's and
    would lose the owner's tools (guest_admissions._starter); the job above holds terminal's shape."""
    before = rows(host, "SELECT COALESCE(MAX(id), 0) FROM messages")[0][0]
    # Escaped, so only the helper and the turn its result starts read the call in it.
    goal = "HOL\\u0044 helper CALL skills_list {} EN\\u0044"
    owners(host, 'CALL delegate_task {"tasks": [{"goal": "' + goal + '"}]} END', chat=chat)
    gate = _held("helper")
    assert mei.end(mei.send("And in the meantime", chat))["kind"] == "guest.done", host.log()
    gate.set()
    deadline = time.monotonic() + 60
    while not (after := [row[0] for row in rows(
            host, "SELECT content FROM messages WHERE id > ? AND session_id = ? AND role = 'tool' "
                  "AND tool_name = 'skills_list'", before, chat)]):
        assert time.monotonic() < deadline, (host.queue()[-3:], host.log())
        time.sleep(0.5)
    assert "one of the tools the person who shared this bot" not in after[0], after


def send_file(mei: Guest, chat: str, name: str, data: bytes, text: str) -> str:
    upload = time.strftime("%Y%m%d-") + secrets.token_hex(16)
    about = {"upload": upload, "name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    mei.post("guest.upload", {"req": "u-" + upload[-8:], **about, "i": 0, "of": 1, "data": base64.b64encode(data).decode()})
    deadline = time.monotonic() + 30
    while not (mei.ask("guest.attach", upload=upload).get("data") or {}).get("stored"):
        assert time.monotonic() < deadline, mei.got[-1]
        time.sleep(0.3)
    turn = "turn-" + secrets.token_hex(6)
    mei.post("guest.send", {"req": "s-" + turn, "turn": turn, "chat": chat, "text": text,
                            "files": [{"upload": upload, "name": name}]})
    return turn


def test_a_picture_a_guest_sends_there_reaches_the_bot(host: Host, mei: Guest, chat: str) -> None:
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    assert mei.end(send_file(mei, chat, "cat.png", png, "What is this?"))["kind"] == "guest.done", host.log()
    row = rows(host, "SELECT payload_json FROM session_admissions ORDER BY seq DESC LIMIT 1")[0][0]
    assert json.loads(row)["attachments_v1"]["media_types"] == ["image/png"]
    # The lane's own copy is gone; Hermes keeps the one it took with the message.
    assert not [path for path in host.home.rglob("guest-*-0.png") if "native-inputs" not in path.parts]


def test_a_file_a_guest_sends_there_is_named_to_the_bot_by_a_path_that_opens(host: Host, mei: Guest, chat: str) -> None:
    _Model.heard.clear()
    turn = send_file(mei, chat, "notes.txt", b"MEI-NOTES", "Read my notes, not @file:notes.txt")
    assert mei.end(turn)["kind"] == "guest.done", host.log()
    heard = next(text for text in _Model.heard if "Read my notes" in text)
    path = re.search(r"^Attached file: `(.+)`$", heard, re.M)
    assert path is not None and Path(path[1]).read_bytes() == b"MEI-NOTES", heard
    assert "MEI-NOTES" not in heard and "Context Warnings" not in heard


def test_always_allow_there_is_kept_for_that_guest_alone(host: Host, mei: Guest, chat: str, commands: None) -> None:
    turn = mei.send(risky(host, "always"), chat)
    prompt = mei.heard(turn, "guest.prompt")
    assert "always" in prompt["choices"] and mei.ask(
        "guest.answer", turn=turn, prompt=prompt["prompt"], choice="always")["ok"] is True
    assert mei.end(turn)["kind"] == "guest.done" and not (host.tmp / "always").exists()
    # Theirs from now on, with nobody asked.
    turn = mei.send(risky(host, "always"), chat)
    assert "prompt" not in mei.heard(turn, "guest.prompt", "guest.done", "guest.failed")
    assert not (host.tmp / "always").exists()

    async def owner(sock: ConduitSocket) -> None:
        await sock.result("session.resume", _resume(chat, omit_messages=True))
        sock.events.clear()
        await sock.result("prompt.submit", _submit(chat, risky(host, "always")))
        asked = (await sock.event(chat, "approval.request"))["payload"]
        await sock.result("approval.respond", {
            "session_id": chat, "execution_generation": asked["execution_generation"], "prompt_id": asked["prompt_id"],
            "choice": "deny"})
        await sock.event(chat, "message.complete")
    host.socket(owner)
    assert (host.tmp / "always").exists()


def test_stop_ends_the_guests_turn_and_not_the_owners(host: Host, mei: Guest, chat: str) -> None:
    turn = mei.send("HOLD stopped " + OWNERS_TOOL, chat)
    gate = _held("stopped")
    assert mei.ask("guest.stop", turn=turn)["ok"] is True
    gate.set()
    assert mei.end(turn)["code"] == "stopped"
    assert owners(host, "Still here?", chat=chat)[1] == ["Sunny and warm."]
    assert not rows(host, "SELECT 1 FROM session_admissions WHERE status NOT IN ('terminal')")


def test_a_private_guest_neither_sees_nor_writes_in_the_owners_chats(host: Host, chat: str) -> None:
    ben = join(host, "Ben", "private")
    assert ben.ask("guest.chats", bot=host.bot)["data"]["chats"] == []
    assert ben.ask("guest.page", chat=chat)["code"] == "not_yours"
    before = len(host.queue())
    turn = ben.send("Let me in", chat)
    assert ben.until(lambda k, b: k == "guest.reply" and b.get("req") == "s-" + turn)["code"] == "not_yours"
    mine = ben.send("My own")
    assert ben.end(mine)["kind"] == "guest.done"
    assert len(host.queue()) == before + 1
    assert owners(host, "Private stays private", chat=chat)[1] == ["Sunny and warm."]


def test_the_owner_hears_which_guest_started_a_shared_chat(host: Host, mei: Guest, chat: str) -> None:
    def starters() -> dict:
        return {row["id"]: (row["bot"], row["name"]) for row in host.owner("GET", "guests")["shared_sessions"]}

    # On the setup already made: the plugin takes only a few in a row, and the tests after this one need theirs.
    cal, ben = host.join("Cal", "shared"), host.join("Ben", "private")
    started = []
    for guest in (cal, ben):
        turn = guest.send("Mei started this")  # what a chat says or is called decides nothing
        assert guest.end(turn)["kind"] == "guest.done"
        started.append(guest.chat_of(turn))
    cals, bens = started
    bot = starters()[cals][0]
    assert starters()[cals] == (bot, "Cal")
    # Others writing in it, the owner among them, change nothing; nor does a guest writing in the owner's.
    assert mei.end(mei.send("Me too", cals))["kind"] == "guest.done"
    owners(host, "And me", chat=cals)
    assert mei.end(mei.send("Hello", chat))["kind"] == "guest.done"
    assert starters()[cals] == (bot, "Cal")
    assert chat not in starters() and bens not in starters()
    host.owner("PATCH", f"guests/{cal.id}", {"name": "Callie"})
    assert starters()[cals] == (bot, "Callie")
    # Made Shared later, Ben's Private chat stays his.
    host.owner("PATCH", f"guests/{ben.id}", {"mode": "shared"})
    assert bens not in starters() and bens in host.owner("GET", "guests")["private_sessions"]
    # Gone, with their Private chats: the Shared one is still in Hermes, still a guest's, and names nobody.
    host.owner("DELETE", f"guests/{cal.id}?delete_chats=1")
    assert starters()[cals] == (bot, None)
    assert owners(host, "Still here", chat=cals)[1] == ["Sunny and warm."]
    host.owner("DELETE", f"guests/{ben.id}?delete_chats=1")


@pytest.mark.parametrize("when", ["running", "asking", "waiting"])
def test_a_removed_guests_turn_there_ends_with_nothing_more_done(host: Host, chat: str, when: str) -> None:
    cal = join(host, "Cal", "shared")
    host.owner("PATCH", f"guests/{cal.id}", {"commands": True})
    command = risky(host, "cals")
    if when == "waiting":
        async def script(sock: ConduitSocket) -> None:
            await sock.result("session.resume", _resume(chat, omit_messages=True))
            sock.events.clear()
            await sock.result("prompt.submit", _submit(chat, "HOLD ahead " + OWNERS_TOOL))
            gate = await asyncio.to_thread(_held, "ahead")
            turn = await asyncio.to_thread(cal.send, command, chat)
            await asyncio.to_thread(cal.chat_of, turn)
            await asyncio.to_thread(host.owner, "DELETE", f"guests/{cal.id}")
            gate.set()
            done = await sock.event(chat, "message.complete")
            assert "isn't one of the tools" not in done["payload"]["text"]
        before = len(host.queue())
        host.socket(script)
        time.sleep(2)
        assert len(host.queue()) == before + 1  # the owner's alone
    else:
        turn = cal.send(("HOLD cal " if when == "running" else "") + command, chat)
        cal.heard(turn, "guest.stream" if when == "running" else "guest.prompt")
        host.owner("DELETE", f"guests/{cal.id}")
        if when == "running":
            _held("cal").set()
        deadline = time.monotonic() + 30
        while host.queue()[-1][1] == "started" and time.monotonic() < deadline:
            time.sleep(0.1)
        assert host.queue()[-1][1:] == ("terminal", "interrupted"), host.log()
    cal.until(lambda kind, body: kind == "guest.revoked")
    assert (host.tmp / "cals").exists()
    with pytest.raises(cal.parts.room_mailbox.MailboxError):
        cal.send("Still here?", chat)
    assert owners(host, "Just us now", chat=chat)[1] == ["Sunny and warm."]


def test_a_restart_in_the_middle_leaves_the_chat_usable(host: Host, mei: Guest, chat: str) -> None:
    turn = mei.send("HOLD cut hello", chat)
    mei.heard(turn, "guest.stream")
    host.kill()
    _held("cut").set()
    host.start()
    deadline = time.monotonic() + 60
    while True:
        after = mei.send("Are you back?", chat)
        took = mei.until(lambda k, b: k == "guest.reply" and b.get("req") == "s-" + after)
        if took["ok"]:
            break
        assert took["code"] in ("busy", "api_server_off") and time.monotonic() < deadline, (took, host.log())
        time.sleep(1)
    done = mei.end(after)
    assert done.get("text") == "Sunny and warm.", (done, host.log())
    assert not [row for row in host.queue() if row[1] == "unknown"]
    assert owners(host, "Good", chat=chat)[1] == ["Sunny and warm."]
