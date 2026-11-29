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
import json
from typing import Any, Dict, List

from test_gateway_listener import ConduitSocket, _create, _FakeModel, _submit, _told, listener  # noqa: F401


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
