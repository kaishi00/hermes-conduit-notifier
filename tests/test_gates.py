"""A Conduit tool is offered before the user has shared what it reads.

Hermes caches a tool's availability for the whole process, across chats and
profiles (see ``call_tool.available``), so a gate that would open once a device
shares a thing stays shut in a chat that was already running. The model never
sees the tool, so a user who asks for it is told it doesn't exist instead of
how to turn it on. So a tool whose data the user hasn't shared yet is listed
from the start, and its answer says where to turn that sharing on.

What stays gated is a Conduit that isn't here at all (notify, show, present,
settings), calls that can't ring, and a bot whose workstreams are off.
"""

import importlib.util
import json
import os
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


phone = _load("conduit_push.phone_tool", ROOT / "phone_tool.py")
health = _load("conduit_push.health_tool", ROOT / "health_tool.py")
location = _load("conduit_push.location_tool", ROOT / "location_tool.py")
inbox = _load("conduit_push.inbox_tool", ROOT / "inbox_tool.py")
feeds = _load("conduit_push.feed_tool", ROOT / "feed_tool.py")
feed_manage = _load("conduit_push.feed_manage_tool", ROOT / "feed_manage_tool.py")
maps = _load("conduit_push.maps_tool", ROOT / "maps_tool.py")
pc = _load("conduit_push.pc_control_tool", ROOT / "pc_control_tool.py")
studio = _load("conduit_push.studio_tool", ROOT / "studio_tool.py")
room = _load("conduit_push.room_tool", ROOT / "room_tool.py")
room_asks = _load("conduit_push.room_asks", ROOT / "room_asks.py")
room_free_busy = _load("conduit_push.room_free_busy", ROOT / "room_free_busy.py")
link_ask = _load("conduit_push.link_ask_tool", ROOT / "link_ask_tool.py")


def _registered(module, **kwargs):
    """Every tool the module hands Hermes, by name."""
    entries = []
    ctx = types.SimpleNamespace(register_tool=lambda **entry: entries.append(entry),
                                register_skill=lambda *a, **k: None)
    module.register(ctx, **kwargs)
    return {entry["name"]: entry for entry in entries}


def test_the_phone_tools_are_listed_before_a_device_shares_anything():
    tools = _registered(phone, is_child=lambda _: False, profile=lambda: "default",
                        skill_path=ROOT / "skills" / "conduit-phone.md")
    assert set(tools) == {"conduit_calendar", "conduit_phone", "conduit_contacts", "conduit_photos"}
    assert [name for name, entry in tools.items() if "check_fn" in entry] == []


@pytest.mark.parametrize("module,kwargs,names", [
    (health, {"is_child": lambda _: False, "skill_path": ROOT / "skills" / "conduit-health.md"},
     ["conduit_health"]),
    (location, {"is_child": lambda _: False, "profile": lambda: "default",
                "skill_path": ROOT / "skills" / "conduit-location.md"}, ["conduit_location"]),
    (inbox, {"is_child": lambda _: False}, ["conduit_inbox"]),
    (feeds, {"is_child": lambda _: False}, ["conduit_feeds"]),
    (feed_manage, {"is_child": lambda _: False}, ["conduit_feed_manage"]),
    (maps, {"is_child": lambda _: False, "profile": lambda: "default"}, ["conduit_maps"]),
    (pc, {"is_child": lambda _: False}, ["conduit_user_computer"]),
    (studio, {}, ["conduit_studio"]),
    (room, {"is_child": lambda _: False}, ["conduit_room"]),
    (room_asks, {"is_child": lambda _: False}, ["conduit_ask_owner"]),
    (room_free_busy, {"is_child": lambda _: False}, ["conduit_free_busy"]),
    (link_ask, {"is_child": lambda _: False}, ["conduit_ask_linked"]),
])
def test_a_tool_is_listed_before_its_data_is_turned_on(module, kwargs, names):
    tools = _registered(module, **kwargs)
    assert list(tools) == names
    assert [name for name, entry in tools.items() if "check_fn" in entry] == []


def test_the_turn_note_still_learns_what_the_phone_shares():
    """conduit_first's line reads these, so they outlive the gates."""
    assert phone.calendar_available() is False
    assert phone.phone_available() is False
    assert phone.contacts_available() is False
    assert phone.photos_available() is False
    assert health.available() is False
    assert location.available() is False


@pytest.mark.parametrize("answer,hint", [
    (lambda: phone.handle_calendar({"action": "overview"}), "conduit://settings/phone"),
    (lambda: phone.handle_phone({"action": "status"}), "conduit://settings/phone"),
    (lambda: phone.handle_contacts({"action": "people"}), "conduit://settings/phone"),
    (lambda: phone.handle_photos({"action": "search", "query": "dog"}), "conduit://settings/phone"),
    (lambda: health.handle({"action": "overview"}), "conduit://settings/health"),
    (lambda: location.handle({"action": "now"}), "conduit://settings/location"),
    (lambda: inbox.handle({"action": "overview"}), "Shortcuts"),
    (lambda: feeds.handle({"action": "feeds"}), "Conduit's Inbox"),
])
def test_an_unshared_tool_says_where_to_turn_it_on(answer, hint):
    """Listed without its data, a tool answers with the way to share it, not
    with a dead end."""
    said = answer()
    assert '"ok": false' in said
    assert hint in said


def test_place_rules_before_location_is_shared_say_where_to_turn_it_on(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    said = json.loads(location.handle({"action": "rules"}))
    assert said["ok"] is True and said["rules"] == []
    assert "conduit://settings/location" in said["note"]


def test_place_rules_with_only_reads_logged_still_say_where_to_turn_it_on(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    location.LocationStore(tmp_path).log_read("now", "session-1", "")
    said = json.loads(location.handle({"action": "rules"}))
    assert "conduit://settings/location" in said["note"]
