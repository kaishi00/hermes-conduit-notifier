"""Conduit's shared browser answers Hermes' own in-app browser tools.

Hermes offers a chat on its desktop surface (``source`` gui or desktop) the
``desktop_ui`` tools: ``desktop_preview`` opens, closes and reads the in-app
browser, ``drive_preview`` clicks and types in it, ``annotate_preview`` marks
it. Each reaches the app as an event (``preview.open``) or as a request the
app answers (``preview.read``, ``preview.act``). Conduit for desktop is such
an app: its shared browser answers them, so a bot uses the browser Eric is
looking at with the tools it already has.

These check that half against a real gateway: the tools are offered to a
chat Conduit creates, the event and the requests arrive on Conduit's socket
in the shapes its browser reads, and what Conduit answers is what the model
is given as the tool's result. The last one is the plugin's part: the page a
message is sent with reaches that message's turn.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

import pytest

from test_gateway_listener import DRIVER, ConduitSocket, _create, _FakeModel, _resume, _submit, _told, listener  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


def _tool_results(marker: str) -> List[str]:
    """What the model was handed back as tool results, in the requests after ``marker``'s."""
    found: List[str] = []
    for request in _FakeModel.seen:
        messages = request["messages"]
        if not any(m.get("role") == "user" and marker in str(m.get("content")) for m in messages):
            continue
        found.extend(str(m.get("content")) for m in messages if m.get("role") == "tool")
    return found


def test_the_bot_opens_a_page_in_conduits_browser(listener):
    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(
            sid, 'CALL desktop_preview {"action": "open", "url": "https://example.com/menu", "label": "Menu"}'))
        opened = await sock.event(sid, "preview.open")
        await sock.event(sid, "message.complete")
        return opened

    opened = listener.run(script)
    payload = opened.get("payload") or {}
    assert payload.get("url") == "https://example.com/menu" and payload.get("label") == "Menu", opened


def test_conduit_answers_a_page_read_and_the_bot_gets_its_text(listener):
    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(sid, 'CALL desktop_preview {"action": "read", "count": 500}'))
        asked = await sock.request("preview.read")
        await sock.answer(asked, {"value": json.dumps({"url": "https://example.com/menu", "title": "Menu",
                                                       "text": "Margherita 12.50 conduit-read-marker"})})
        await sock.event(sid, "message.complete")
        return {"sid": sid, "asked": asked}

    done = listener.run(script)
    params = done["asked"]["params"]
    assert params.get("session_id") == done["sid"] and params.get("count") == 500, done["asked"]
    results = _tool_results("CALL desktop_preview {\"action\": \"read\"")
    assert any("conduit-read-marker" in text for text in results), results


def test_conduit_answers_a_click_and_the_bot_gets_the_outcome(listener):
    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(sid, 'CALL drive_preview {"action": "click", "ref": "btn-add-to-cart"}'))
        asked = await sock.request("preview.act")
        await sock.answer(asked, {"value": json.dumps({"success": True, "clicked": "btn-add-to-cart",
                                                       "note": "conduit-act-marker"})})
        await sock.event(sid, "message.complete")
        return asked

    asked = listener.run(script)
    params = asked["params"]
    assert params.get("action") == "click" and params.get("ref") == "btn-add-to-cart", asked
    results = _tool_results("CALL drive_preview")
    assert any("conduit-act-marker" in text for text in results), results


def test_conduit_answers_a_highlight_as_a_pin_on_the_same_request(listener):
    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(
            sid, 'CALL annotate_preview {"action": "add", "ref": "link-margherita", "label": "cheapest"}'))
        asked = await sock.request("preview.act")
        await sock.answer(asked, {"value": json.dumps({"success": True, "pinned": "link-margherita",
                                                       "note": "conduit-pin-marker"})})
        await sock.event(sid, "message.complete")
        return asked

    asked = listener.run(script)
    params = asked["params"]
    # Hermes' wire verb for a lasting mark is "pin", its caption is "text".
    assert (params.get("action"), params.get("ref"), params.get("text")) == ("pin", "link-margherita", "cheapest"), asked
    results = _tool_results("CALL annotate_preview")
    assert any("conduit-pin-marker" in text for text in results), results


def test_a_message_sent_with_the_page_tells_the_turn_what_the_browser_shows(listener):
    """The Viewing chip: Conduit reports the page with the message's hash just before it sends
    (POST /turn-surface, ``browser``), and that turn is told the page and the tools for it."""
    text = "is the second one vegetarian"

    async def script(sock: ConduitSocket) -> None:
        sid = (await sock.result("session.create", _create()))["session_id"]
        status, body = listener.plugin_call("turn-surface", {
            "session_id": sid, "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "surface": "windows",
            "input": "typed", "browser": {"url": "https://eats.example.com/store/42", "title": "Luigi's Pizza",
                                          "selection": "Margherita 12.50"}})
        assert status == 200 and body == {"ok": True, "recorded": True}, (status, body)
        await sock.result("prompt.submit", _submit(sid, text))
        await sock.event(sid, "message.complete")

    listener.run(script)
    told = _told(text)
    assert told, _FakeModel.seen[-1:]
    assert "[Conduit: beside this chat, on their computer, the user has the shared browser open on " \
           "\"Luigi's Pizza\" (https://eats.example.com/store/42)." in told[0], told
    assert 'They selected this text on the page: "Margherita 12.50".' in told[0], told
    assert "desktop_preview" in told[0] and "drive_preview" in told[0], told


def test_a_message_with_no_page_tells_the_turn_the_browser_is_there(listener):
    """No page goes with the message (the panel is shut, or the chip is off): Conduit reports
    ``shared_browser``, and the turn of a chat on Hermes' desktop surface hears that the tools open one."""
    text = "open the menu for me"

    async def script(sock: ConduitSocket) -> None:
        sid = (await sock.result("session.create", _create()))["session_id"]
        status, body = listener.plugin_call("turn-surface", {
            "session_id": sid, "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "surface": "windows",
            "input": "typed", "shared_browser": True})
        assert status == 200 and body == {"ok": True, "recorded": True}, (status, body)
        await sock.result("prompt.submit", _submit(sid, text))
        await sock.event(sid, "message.complete")

    listener.run(script)
    told = _told(text)
    assert told, _FakeModel.seen[-1:]
    assert "[Conduit: this chat has a browser you share with the user" in told[0], told
    assert "no page has to be open first" in told[0] and "desktop_preview" in told[0], told


def _plugin_module(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"conduit_push_upstream_{name}", ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stored_policy(home: Path, session_id: str) -> Dict[str, Any]:
    """The policy the gateway keeps for a chat (its receipt in state_meta)."""
    db = sqlite3.connect(home / "state.db")
    try:
        row = db.execute("SELECT value FROM state_meta WHERE key = ?", (f"gateway.local_policy.v1:{session_id}",)).fetchone()
    finally:
        db.close()
    assert row, f"the gateway keeps no policy for {session_id}"
    stored = json.loads(row[0])
    return stored.get("policy") if isinstance(stored.get("policy"), dict) else stored


@pytest.fixture(scope="module")
def carried(listener):
    """A Bot Chat from before the gateway owned sessions, carried over the way a gateway without the
    plugin's wrapper carried it: a ``tui`` row, taken by a native resume (the plugin's sweep, Hermes' bot
    relay), then opened by Conduit. Its id and the policy the gateway kept for it."""
    sid = f"old-bot-chat-{uuid.uuid4().hex[:8]}"
    db = sqlite3.connect(listener.home / "state.db")
    try:
        db.execute("INSERT INTO sessions (id, source, title, started_at) VALUES (?, 'tui', 'Bot Chat', ?)",
                   (sid, time.time()))
        db.commit()
    finally:
        db.close()

    async def opened(sock: ConduitSocket) -> None:
        await sock.result("session.resume", _resume(sid, True))

    status, out = listener.plugin_call("bot-chat-desktop?on=0", plugin=DRIVER)
    assert status == 200 and out == {"wrapped": False}, (status, out)
    try:
        outcome = _plugin_module("bot_chat_adopt").adopt(listener.home, sid)
        assert outcome == "adopted", outcome
        listener.run(opened)
        policy = _stored_policy(listener.home, sid)
    finally:
        status, out = listener.plugin_call("bot-chat-desktop?on=1", plugin=DRIVER)
    assert status == 200 and out == {"wrapped": True}, (status, out)
    return {"sid": sid, "policy": policy}


def test_hermes_opens_an_old_bot_chat_with_the_desktops_tools(carried, known_failure):
    """Hermes adopts a row under the label it carries, so an old Bot Chat stays a terminal chat that is
    refused ``desktop_preview`` however often a desktop app opens it."""
    policy = carried["policy"]
    known_failure((policy["source"], policy["platform"]) == ("gui", "desktop") and "desktop_ui" in policy["toolsets"],
                  "old Bot Chat kept as a terminal chat",
                  f"{policy['source']}/{policy['platform']}, desktop_ui in toolsets: {'desktop_ui' in policy['toolsets']}")


def test_a_bot_chat_carried_over_as_a_terminal_chat_gets_the_browser(listener, carried):
    """The plugin's part (bot_chat_desktop): the next open has Hermes commit the chat as a desktop chat,
    so the shared browser works in the chat its owner uses most, and stays that way."""
    sid = carried["sid"]

    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        await sock.result("session.resume", _resume(sid, True))
        await sock.result("prompt.submit", _submit(
            sid, 'CALL desktop_preview {"action": "open", "url": "https://example.com/carried", "label": "Carried"}'))
        opened = await sock.event(sid, "preview.open")
        await sock.event(sid, "message.complete")
        return opened

    opened = listener.run(script)
    assert (opened.get("payload") or {}).get("url") == "https://example.com/carried", opened
    now = _stored_policy(listener.home, sid)
    assert (now["source"], now["platform"]) == ("gui", "desktop"), now
    assert "desktop_ui" in now["toolsets"], now["toolsets"]
    # The launch request is Hermes' record of how the chat began: left as it was.
    assert json.loads(now["request_json"]) == json.loads(carried["policy"]["request_json"]), now["request_json"]

    async def again(sock: ConduitSocket) -> Dict[str, Any]:
        await sock.result("session.resume", _resume(sid, True))
        await sock.result("prompt.submit", _submit(
            sid, 'CALL desktop_preview {"action": "open", "url": "https://example.com/again", "label": "Again"}'))
        opened = await sock.event(sid, "preview.open")
        await sock.event(sid, "message.complete")
        return opened

    assert (listener.run(again).get("payload") or {}).get("url") == "https://example.com/again"
    assert _stored_policy(listener.home, sid)["source"] == "gui"
