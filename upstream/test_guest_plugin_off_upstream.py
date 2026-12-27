"""A guest's rules when Conduit's plugin goes away in the middle of their turn, against a real Hermes (hook_gap).

Turning a plugin off takes its hooks away at once, under calls that are already running. A second plugin
here waits inside a call at a point the test names, so that lands exactly between the check of a tool call
and what comes after it: the approval Hermes then asks for, or the search result it then hands on.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from typing import Any, Callable

import pytest
import yaml

from conftest import _hermes_bin
from test_gateway_listener import ConduitSocket, _resume, _submit
from test_guest_lane_upstream import Guest, Host
from test_guest_owner_chats_upstream import join, owners, risky, rows

SEARCHES = ("terminal", "web", "session_search")
SECRET = "zebra-lantern"
SEARCH = "CALL session_search " + json.dumps({"query": SECRET}) + " END"
PAUSE = """
import os, time
from pathlib import Path
HERE = Path(__file__).parent

def wait(name):
    def hook(**kwargs):
        armed = HERE / (name + ".armed")
        if armed.exists() and armed.read_text() in str(kwargs.get("args")):
            armed.unlink()
            (HERE / "waiting").touch()
            end = time.monotonic() + 25
            while (HERE / "waiting").exists() and time.monotonic() < end:
                time.sleep(0.05)
    return hook

def register(ctx):
    for name in ("pre_tool_call", "post_tool_call"):
        ctx.register_hook(name, wait(name))
    # As a plugin of the user's that has its own say on every result, and is asked first.
    ctx.register_hook("transform_tool_result", lambda **kwargs: kwargs["result"])
"""


@pytest.fixture(scope="module")
def host(tmp_path_factory: pytest.TempPathFactory):
    node = shutil.which("node")
    if node is None or subprocess.run([node, "-e", "require('node:sqlite')"], capture_output=True).returncode:
        if os.environ.get("CI"):
            pytest.fail("the mailbox needs a Node with node:sqlite (setup-node in upstream-contract.yml)")
        pytest.skip("the mailbox needs a Node with node:sqlite")
    made = Host.__new__(Host)
    try:
        made.__init__(tmp_path_factory.mktemp("plugin-off"), node)
        folder = made.home / "plugins" / "a_pause"
        folder.mkdir()
        (folder / "plugin.yaml").write_text("name: a_pause\nversion: 1.0.0\ndescription: waits in a call\n")
        (folder / "__init__.py").write_text(PAUSE)
        config = yaml.safe_load((made.home / "config.yaml").read_text())
        config["plugins"]["enabled"].append("a_pause")
        (made.home / "config.yaml").write_text(yaml.safe_dump(config))
        made.start()
        yield made
    finally:
        if hasattr(made, "model"):
            made.stop()


@pytest.fixture(scope="module")
def chat(host: Host) -> str:
    return owners(host, "Hello from the owner")[0]


@pytest.fixture(scope="module")
def mei(host: Host) -> Guest:
    guest = join(host, "Mei", "shared", SEARCHES)
    host.owner("PATCH", f"guests/{guest.id}", {"commands": True})
    first = guest.send("Hello")
    assert guest.end(first)["kind"] == "guest.done"
    guest.chat = guest.chat_of(first)
    return guest


@pytest.fixture(scope="module")
def hidden(host: Host) -> None:
    """A Private guest's chat, which nobody else's search shows."""
    ann = join(host, "Ann", "private", SEARCHES)
    assert ann.end(ann.send(f"My word is {SECRET}"))["kind"] == "guest.done"


def _plugin(host: Host, what: str) -> None:
    ran = subprocess.run([_hermes_bin(), "plugins", what, "conduit_push"], env=host.env, capture_output=True, text=True,
                         timeout=120)
    assert ran.returncode == 0 and "reloaded" in ran.stdout, ran.stdout + ran.stderr


@contextlib.contextmanager
def _paused(host: Host, where: str, marker: str):
    """Waits for the call with ``marker`` in it at ``where``, and lets it go on after the block."""
    folder = host.home / "plugins" / "a_pause"
    (folder / f"{where}.armed").write_text(marker)

    def reached() -> None:
        deadline = time.monotonic() + 40
        while not (folder / "waiting").exists():
            assert time.monotonic() < deadline, host.log()
            time.sleep(0.05)
    try:
        yield reached
    finally:
        for name in ("waiting", f"{where}.armed"):
            (folder / name).unlink(missing_ok=True)


@pytest.fixture
def off_again(host: Host):
    yield
    _plugin(host, "enable")


def _last(host: Host) -> int:
    return rows(host, "SELECT COALESCE(MAX(id), 0) FROM messages")[0][0]


def _answer(host: Host, after: int, tool: str) -> str:
    deadline = time.monotonic() + 40
    while not (found := rows(host, "SELECT content FROM messages WHERE id > ? AND role='tool' AND tool_name=?", after, tool)):
        assert time.monotonic() < deadline, (host.queue()[-3:], host.log())
        time.sleep(0.2)
    return found[0][0]


def _watching(host: Host, chat: str, do: Callable[[], Any]) -> list[dict]:
    """What the owner's app is shown in the chat while ``do`` runs."""
    async def script(sock: ConduitSocket) -> list:
        await sock.result("session.resume", _resume(chat, omit_messages=True))
        sock.events.clear()
        await asyncio.to_thread(do)
        await asyncio.sleep(1)
        return [event for event in sock.events if event["type"].startswith("approval.")]
    return host.socket(script)


@pytest.mark.parametrize("where", ["owner's chat", "guest's chat"])
def test_an_approval_asked_as_the_plugin_goes_is_nobodys_but_the_guests(
        host: Host, chat: str, mei: Guest, off_again: None, where: str) -> None:
    name = where.replace("'s ", "-")
    chat, heard = chat if where == "owner's chat" else mei.chat, []

    def ask() -> None:
        with _paused(host, "pre_tool_call", name) as reached:
            turn = mei.send(risky(host, name), chat)
            reached()
            _plugin(host, "disable")
        heard.append(mei.heard(turn, "guest.prompt", "guest.done", "guest.failed"))
        if "prompt" in heard[0]:
            time.sleep(1)  # long enough for the owner's app to be shown it too
            mei.ask("guest.answer", turn=turn, prompt=heard[0]["prompt"], choice="deny")
            mei.end(turn)

    shown = _watching(host, chat, ask)
    assert not shown and (host.tmp / name).exists(), shown
    assert "prompt" in heard[0], heard


def test_the_owners_approvals_go_on_with_the_plugin_off(host: Host, chat: str, mei: Guest, off_again: None) -> None:
    async def script(sock: ConduitSocket) -> None:
        await sock.result("session.resume", _resume(chat, omit_messages=True))
        sock.events.clear()
        with _paused(host, "pre_tool_call", "owners-own") as reached:
            await sock.result("prompt.submit", _submit(chat, risky(host, "owners-own")))
            await asyncio.to_thread(reached)
            await asyncio.to_thread(_plugin, host, "disable")
        for _ in range(2):  # the call it went under, and one asked wholly without it
            asked = (await sock.event(chat, "approval.request"))["payload"]
            sock.events.clear()
            await sock.result("approval.respond", {
                "session_id": chat, "execution_generation": asked["execution_generation"], "prompt_id": asked["prompt_id"],
                "choice": "once"})
            await sock.event(chat, "message.complete")
            assert not (host.tmp / "owners-own").exists()
            sock.events.clear()
            if not _:
                await sock.result("prompt.submit", _submit(chat, risky(host, "owners-own")))
    host.socket(script)


@pytest.mark.parametrize("who", ["guest", "owner"])
def test_a_search_answered_as_the_plugin_goes_shows_a_guest_no_private_chat(
        host: Host, chat: str, mei: Guest, hidden: None, off_again: None, who: str) -> None:
    last = _last(host)
    if who == "guest":
        mei.end(mei.send(SEARCH, chat))
        assert "My word is" not in _answer(host, last, "session_search")
        last = _last(host)
    with _paused(host, "post_tool_call", SECRET) as reached:
        if who == "guest":
            mei.send(SEARCH, chat)
        else:
            async def say(sock: ConduitSocket) -> None:
                await sock.result("session.resume", _resume(chat, omit_messages=True))
                await sock.result("prompt.submit", _submit(chat, SEARCH))
            host.socket(say)
        reached()
        _plugin(host, "disable")
    answer = json.loads(_answer(host, last, "session_search"))
    assert ("My word is" in json.dumps(answer)) is (who == "owner") is answer["success"], answer
