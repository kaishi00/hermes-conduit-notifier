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
import yaml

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


# A JPEG of one white pixel: the picture Conduit for desktop answers a look with.
TINY_JPEG = ("data:image/jpeg;base64,/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAMCAgICAgMCAgIDAwMDBAYEBAQEBAgGBgUGCQgKCgkICQkKDA8MCgsOCwkJ"
             "DRENDg8QEBEQCgwSExIQEw8QEBD/yQALCAABAAEBAREA/8wABgAQEAX/2gAIAQEAAD8A0s8g/9k=")


def test_the_bot_asks_to_look_and_never_gets_the_pictures_letters(listener):
    """drive_preview action look (browser_look): Hermes takes the plugin's look as one of its actions, sends
    it to Conduit with what to look for, and Conduit's picture is handed to Hermes' vision. The model gets
    the picture as an image, or the words of Hermes' vision model, or is told it can't see pictures here;
    never the picture's letters as text (Eric, 2026-12-01: "the agent should be able to see if asked")."""
    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(
            sid, 'CALL drive_preview {"action": "look", "text": "look-question-marker"}'))
        asked = await sock.request("preview.act")
        await sock.answer(asked, {"value": json.dumps({"success": True, "url": "https://example.com/mug",
                                                       "title": "Blue mug", "screenshot": TINY_JPEG})})
        await sock.event(sid, "message.complete", timeout=120)
        return asked

    asked = listener.run(script)
    params = asked["params"]
    assert params.get("action") == "look" and params.get("text") == "look-question-marker", asked
    results = _tool_results('"action": "look"')
    assert results, results
    told = results[-1]
    # The test gateway's fake model is its vision model too, so it describes the picture.
    assert "/9j/4AAQ" not in told, told
    assert "Blue mug (https://example.com/mug)" in told and '"analysis"' in told, told


def test_the_bot_uploads_a_file_it_has_and_conduit_gets_its_path(listener):
    """drive_preview action upload (browser_look): Hermes takes the plugin's upload as one of its actions and
    sends Conduit the target and the file's path on the host in text, the one field its handler is sure to
    pass; Conduit's answer is the bot's (Eric, 2026-12-14: the bot "can't upload a copy of a file they have")."""
    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(
            sid, 'CALL drive_preview {"action": "upload", "ref": "input-resume", "text": "/srv/files/cv.pdf"}'))
        asked = await sock.request("preview.act")
        await sock.answer(asked, {"value": json.dumps({"success": True, "acted": "put “cv.pdf” into upload-marker"})})
        await sock.event(sid, "message.complete")
        return asked

    asked = listener.run(script)
    params = asked["params"]
    assert params.get("action") == "upload" and params.get("ref") == "input-resume", asked
    assert params.get("text") == "/srv/files/cv.pdf", asked
    results = _tool_results('"action": "upload"')
    assert any("upload-marker" in text for text in results), results


def test_an_upload_named_by_a_selector_reaches_conduit_with_it(listener):
    """The upload's file field named by selector rather than ref, as its description offers."""
    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(
            sid, 'CALL drive_preview {"action": "upload", "selector": "#cv", "text": "/srv/files/a.txt\\n/srv/files/b.txt"}'))
        asked = await sock.request("preview.act")
        await sock.answer(asked, {"value": json.dumps({"success": True, "acted": "put 2 files into selector-marker"})})
        await sock.event(sid, "message.complete")
        return asked

    asked = listener.run(script)
    params = asked["params"]
    assert params.get("action") == "upload" and params.get("selector") == "#cv", asked
    assert params.get("text") == "/srv/files/a.txt\n/srv/files/b.txt", asked
    results = _tool_results('"selector": "#cv"')
    assert any("selector-marker" in text for text in results), results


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


def test_what_the_user_marked_on_the_page_goes_to_the_turn_by_number(listener):
    """Mark in the browser's bar: the report's ``browser.marks`` are what the user clicked on the page,
    numbered, and the turn hears each by its number with the selector the browser's tools take."""
    text = "is 1 vegetarian, and add 2 to my order"

    async def script(sock: ConduitSocket) -> None:
        sid = (await sock.result("session.create", _create()))["session_id"]
        status, body = listener.plugin_call("turn-surface", {
            "session_id": sid, "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "surface": "windows",
            "input": "typed", "browser": {"url": "https://eats.example.com/store/42", "title": "Luigi's Pizza", "marks": [
                {"n": 2, "what": "button \"Add\"", "text": "Add", "selector": "#add-margherita"},
                {"n": 1, "what": "link \"Margherita\"", "text": "Margherita", "selector": "#menu > li:nth-of-type(2) > a",
                 "link": "https://eats.example.com/item/7"}]}})
        assert status == 200 and body == {"ok": True, "recorded": True}, (status, body)
        await sock.result("prompt.submit", _submit(sid, text))
        await sock.event(sid, "message.complete")

    listener.run(script)
    told = _told(text)
    assert told, _FakeModel.seen[-1:]
    assert "They marked these on the page for you, by the number each has there and in their message: " \
           "1: link 'Margherita', leading to https://eats.example.com/item/7, selector #menu > li:nth-of-type(2) > a; " \
           "2: button 'Add', selector #add-margherita. When their message says a number, it means that mark." in told[0], told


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


# What the old Bot Chat's owner had said in it, and what its profile turns off: a toolset every chat would
# have (the host's browser) and one of the desktop's own (the repair must not add what the user turned off).
OLD_TURNS = [("user", "what was on the old menu?"), ("assistant", "The old menu had soup.")]
TURNED_OFF = ["browser", "catalog"]


def _rows(home: Path, session_id: str) -> List[tuple]:
    """A chat's stored messages, oldest first: (id, role, content)."""
    db = sqlite3.connect(home / "state.db")
    try:
        return db.execute("SELECT id, role, content FROM messages WHERE session_id = ? ORDER BY id",
                          (session_id,)).fetchall()
    finally:
        db.close()


@pytest.fixture(scope="module")
def carried(listener):
    """A Bot Chat from before the gateway owned sessions, carried over the way a gateway without the
    plugin's wrapper carried it: a ``tui`` row with its history, taken by a native resume (the plugin's
    sweep, Hermes' bot relay), then opened by Conduit. Its profile turns two toolsets off for as long as
    this module's tests of it run. Its id, the policy the gateway kept for it and its stored messages."""
    sid = f"old-bot-chat-{uuid.uuid4().hex[:8]}"
    config_path = listener.home / "config.yaml"
    config_before = config_path.read_text()
    config = yaml.safe_load(config_before)
    config.setdefault("agent", {})["disabled_toolsets"] = TURNED_OFF
    config_path.write_text(yaml.safe_dump(config))
    db = sqlite3.connect(listener.home / "state.db")
    try:
        started = time.time() - 3600
        db.execute("INSERT INTO sessions (id, source, title, started_at) VALUES (?, 'tui', 'Bot Chat', ?)",
                   (sid, started))
        db.executemany("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                       [(sid, role, text, started + index) for index, (role, text) in enumerate(OLD_TURNS)])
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
    try:
        yield {"sid": sid, "policy": policy, "rows": _rows(listener.home, sid)}
    finally:
        config_path.write_text(config_before)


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


def test_the_repair_keeps_the_chat_its_history_and_what_its_profile_turns_off(listener, carried):
    """The repair changes what kind of chat Hermes takes the Bot Chat for, and nothing else of it (Eric,
    2026-11-29): the same chat under the same id, every message it had, and no toolset its profile turns
    off, the desktop's own included. The model's next request shows all three."""
    sid, before = carried["sid"], carried["policy"]
    assert [(role, text) for _, role, text in carried["rows"]][:len(OLD_TURNS)] == OLD_TURNS, carried["rows"]
    marker = f"anything else on it? {uuid.uuid4().hex[:8]}"

    async def script(sock: ConduitSocket) -> Dict[str, Any]:
        await sock.result("session.resume", _resume(sid, True))  # the open that repairs, when no test before did
        await sock.result("prompt.submit", _submit(sid, marker))
        await sock.event(sid, "message.complete")
        return await sock.result("session.resume", _resume(sid, omit_messages=False))

    full = listener.run(script)
    now = _stored_policy(listener.home, sid)
    assert (now["source"], now["platform"]) == ("gui", "desktop"), now

    # The same chat: Conduit opens it under the id it had, and no second Bot Chat was made.
    assert full.get("session_id") == sid, {k: v for k, v in full.items() if k != "messages"}
    db = sqlite3.connect(listener.home / "state.db")
    try:
        chats = [row[0] for row in db.execute("SELECT id FROM sessions WHERE title = 'Bot Chat'")]
    finally:
        db.close()
    assert chats == [sid], chats

    # Its history: the rows it had are the rows it has, the open shows them, and the model reads them.
    rows = _rows(listener.home, sid)
    assert rows[:len(carried["rows"])] == carried["rows"], (rows, carried["rows"])
    shown = [(m.get("role"), m.get("text") or m.get("content")) for m in full["messages"]]
    assert shown[:len(OLD_TURNS)] == OLD_TURNS, shown
    request = next((r for r in _FakeModel.seen
                    if any(m.get("role") == "user" and marker in str(m.get("content")) for m in r["messages"])), None)
    assert request, f"no request to the model carried {marker!r}"
    read = [(m.get("role"), m.get("content")) for m in request["messages"] if m.get("role") in ("user", "assistant")]
    assert read[:len(OLD_TURNS)] == OLD_TURNS, read

    # Its tools: what it had, and the desktop's (added by the repair, or already there where Hermes
    # opened the old chat as a desktop chat itself, v1.0.3 on); nothing its profile turns off came with them.
    assert set(before["toolsets"]) <= set(now["toolsets"]), (before["toolsets"], now["toolsets"])
    assert "desktop_ui" in set(now["toolsets"]), (before["toolsets"], now["toolsets"])
    assert not set(TURNED_OFF) & set(now["toolsets"]), now["toolsets"]
    assert not {name for name in request["tools"] if str(name).startswith("browser_")}, request["tools"]

    # A tool of the desktop toolset the profile turns off is refused in the repaired chat, by Hermes.
    async def reach(sock: ConduitSocket) -> None:
        await sock.result("session.resume", _resume(sid, True))
        await sock.result("prompt.submit", _submit(sid, 'CALL manage_catalog {"action": "list"} turned off'))
        await sock.event(sid, "message.complete")

    listener.run(reach)
    refusal = _tool_results("turned off")[-1:]  # the newest result: the request carries the chat's earlier ones
    assert refusal and "manage_catalog" in refusal[0], refusal
    assert any(said in refusal[0] for said in ("does not exist", "not available", "needs a desktop-app session")), refusal


def test_a_bot_chat_that_only_coordinates_still_uses_the_browser_itself(listener, carried):
    """Conduit answers the browser's tools only for the chat a window shows, and a workstream's chat is
    hidden, so the Bot Chat uses the browser itself under every work setting (Eric, 2026-11-29: "an
    exception for bot mode to use the browser and not get it delegated to a workstream")."""
    sid = carried["sid"]
    status, before = listener.plugin_call("workstreams/settings")
    assert status == 200, before
    status, now = listener.plugin_call("workstreams/settings", {"policy": "strict"})
    assert status == 200 and now["policy"] == "strict", now

    async def browse(sock: ConduitSocket) -> Dict[str, Any]:
        await sock.result("session.resume", _resume(sid, True))
        await sock.result("prompt.submit", _submit(
            sid, 'CALL desktop_preview {"action": "open", "url": "https://example.com/strict", "label": "Strict"}'))
        opened = await sock.event(sid, "preview.open")
        await sock.event(sid, "message.complete")
        return opened

    async def other(sock: ConduitSocket) -> None:
        await sock.result("session.resume", _resume(sid, True))
        await sock.result("prompt.submit", _submit(sid, 'CALL terminal {"command": "echo STRICT-RAN-THIS"}'))
        await sock.event(sid, "message.complete")

    try:
        opened = listener.run(browse)
        listener.run(other)
    finally:
        listener.plugin_call("workstreams/settings", {"policy": before["policy"]})
    assert (opened.get("payload") or {}).get("url") == "https://example.com/strict", opened
    # The setting was this chat's: its other tools were kept for a workstream.
    held = _tool_results("STRICT-RAN-THIS")[-1:]
    assert held and "don't run terminal yourself" in held[0], held


def test_a_read_no_window_answers_tells_the_bot_why_in_conduit(listener):
    """Conduit for desktop declines a browser request for a chat no window of its shows, and Hermes then
    tells the bot to open the page again or update its own desktop app. The plugin adds what it means in
    Conduit (Eric's W34, 2026-11-29: "the bridge died mid-session ... stayed dead even after reopening
    the tab", after he left the workstream's chat for the Bot Chat)."""
    async def script(sock: ConduitSocket) -> None:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(sid, 'CALL desktop_preview {"action": "read", "count": 77}'))
        asked = await sock.request("preview.read")
        # What Conduit for desktop sends for a chat it doesn't show (json-rpc-channel's decline).
        await sock.ws.send(json.dumps({"jsonrpc": "2.0", "id": asked["id"],
                                       "error": {"code": 4404, "message": "No window here shows this chat"}}))
        await sock.event(sid, "message.complete", timeout=120)

    listener.run(script)
    told = _tool_results('"count": 77')[-1:]
    assert told and "No preview tab answered" in told[0], told
    assert "In Conduit for desktop" in told[0] and "only the chat on the user's screen" in told[0], told
    assert "You are a workstream" not in told[0], told


def test_a_press_with_nothing_named_tells_the_bot_how_to_press_a_key_on_the_page(listener):
    """Hermes refuses a drive_preview press with no ref and no selector before it reaches Conduit, and
    its words send the bot for a ref. A key for the page itself has none: the plugin adds the way
    (Eric's bot, 2026-11-30: the error "doesn't mention that body-level printable keys need
    allow_shortcut"). This fails when Hermes rewords the refusal, or stops refusing."""
    async def script(sock: ConduitSocket) -> None:
        sid = (await sock.result("session.create", _create()))["session_id"]
        await sock.result("prompt.submit", _submit(sid, 'CALL drive_preview {"action": "press", "key": "End"}'))
        await sock.event(sid, "message.complete", timeout=120)

    listener.run(script)
    told = [result for result in _tool_results('"key": "End"') if "press needs" in result][-1:]
    assert told and "press needs a ref" in told[0], _tool_results('"key": "End"')
    assert 'give selector \\"body\\"' in told[0] or 'give selector "body"' in told[0], told
    assert "allow_shortcut" in told[0], told

