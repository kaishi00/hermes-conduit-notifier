"""A room that pushes only its lead's replies (issue 1899): the other members' replies stay in the room, and
everything that needs the owner still pushes."""
import json
import sqlite3
import stat

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_room_bridge_member import ROOT, _load
from test_room_choices import api
from test_room_rules import FURINA, LAIFU, NAHIDA, _members, _room, _room_session, plugin

pushes = _load("conduit_push.room_pushes", ROOT / "room_pushes.py")
BASE = "/api/plugins/conduit_push"


def _route(path, room_id, **context):
    """The room's settings, saved as Hermes saves them: one room.context_set event."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS hosted_room_events (room_id TEXT, seq INTEGER, kind TEXT, "
                 "payload_json TEXT)")
    seq = conn.execute("SELECT COUNT(*) FROM hosted_room_events").fetchone()[0] + 1
    conn.execute("INSERT INTO hosted_room_events VALUES (?, ?, 'room.context_set', ?)",
                 (room_id, seq, json.dumps({"purpose": "", "notes": "", **context})))
    conn.commit()
    conn.close()


@pytest.fixture
def root(tmp_path):
    """A Hermes whose room ``trip`` is led by Furina."""
    home = tmp_path / "hermes"
    _room(home / "state.db", "trip", [FURINA, NAHIDA, LAIFU])
    _route(home / "state.db", "trip", routing="lead", lead_member_id="furina")
    return home


def test_only_the_leads_replies_push_in_a_room_set_so(root):
    nahida = root / "profiles" / "nahida"
    assert not pushes.held_back("trip", "nahida", nahida), "off until the owner turns it on"
    assert pushes.put(root, "trip", True) == {"room_id": "trip", "lead_only": True}
    assert pushes.held_back("trip", "nahida", nahida), "every profile reads the room's one setting"
    assert not pushes.held_back("trip", "furina", root / "profiles" / "furina")
    assert not pushes.held_back("other", "nahida", nahida)
    assert stat.S_IMODE((root / "conduit-rooms" / "pushes.json").stat().st_mode) == 0o600
    pushes.put(root, "trip", False)
    assert not pushes.held_back("trip", "nahida", nahida)


def test_every_reply_pushes_again_without_a_lead_of_this_hermes(root):
    pushes.put(root, "trip", True)
    store = root / "state.db"
    _route(store, "trip", routing="everyone", lead_member_id="")
    assert not pushes.held_back("trip", "nahida", root)
    _route(store, "trip", routing="lead", lead_member_id="nahida")
    assert pushes.held_back("trip", "furina", root) and not pushes.held_back("trip", "nahida", root)
    # A lead on another Hermes pushes nothing here: the members' replies are all the owner would hear.
    _route(store, "trip", routing="lead", lead_member_id="laifu")
    assert not pushes.held_back("trip", "nahida", root)
    _route(store, "trip", routing="lead", lead_member_id="furina")
    _members(store, "trip", [NAHIDA])
    assert not pushes.held_back("trip", "nahida", root), "a lead that left the room"


def test_what_cant_be_read_pushes_and_is_never_written_over(root):
    pushes.put(root, "trip", True)
    path = root / "conduit-rooms" / "pushes.json"
    path.write_text("{")
    assert not pushes.held_back("trip", "nahida", root)
    with pytest.raises(pushes.PushesError, match="damaged"):
        pushes.put(root, "other", True)
    assert path.read_text() == "{"
    path.unlink()
    pushes.put(root, "trip", True)
    conn = sqlite3.connect(root / "state.db")
    conn.execute("DROP TABLE hosted_room_events")
    conn.commit()
    conn.close()
    assert not pushes.held_back("trip", "nahida", root)


def test_a_full_store_keeps_what_it_has(root, monkeypatch):
    monkeypatch.setattr(pushes, "MAX_ROOMS", 1)
    pushes.put(root, "trip", True)
    with pytest.raises(pushes.PushesError, match="At most 1"):
        pushes.put(root, "other", True)
    assert pushes.put(root, "trip", True)["lead_only"], "a room it already has"
    assert pushes.view(root, "trip")["lead_only"] and not pushes.view(root, "other")["lead_only"]


@pytest.fixture
def sent(root, monkeypatch):
    home = root / "profiles" / "nahida"
    _room_session(home, "s-nahida", "trip")
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: home)
    monkeypatch.setattr(plugin.calls, "get_hermes_home", lambda: home)
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *args, **kwargs: False)
    monkeypatch.setattr(plugin, "_later", lambda delay, work: None)
    monkeypatch.setattr(plugin, "_pending_ready", {})
    monkeypatch.setattr(plugin, "_parent_turns", {})
    monkeypatch.setattr(plugin, "_routing_turns", {})
    monkeypatch.setattr(plugin, "_current_profile", lambda: "nahida")
    events = []
    monkeypatch.setattr(plugin, "enqueue", events.append)
    return events


def _turn(reply, *, failed=False):
    plugin._post_llm_call(session_id="s-nahida", turn_id="t", assistant_response=reply)
    plugin._on_session_end(session_id="s-nahida", turn_id="t", completed=not failed, failed=failed,
                           interrupted=False)


def test_a_members_reply_stays_in_the_room(root, sent, monkeypatch):
    noted = []
    monkeypatch.setattr(plugin, "_note_quiet_turn", lambda session_id, quiet, *rest, **kwargs: noted.append(quiet))
    _turn("My part is done.")
    assert [event["type"] for event in sent] == ["response.ready"]
    sent.clear()
    pushes.put(root, "trip", True)
    _turn("My part is done.")
    assert sent == [] and noted == [False, True], "Conduit for desktop hears the same decision"


def test_a_members_failure_still_pushes(root, sent):
    # The lead may wait for it for good, so its answer may never come.
    pushes.put(root, "trip", True)
    _turn("The provider returned an error.", failed=True)
    assert [event["type"] for event in sent] == ["turn.failed"]
    kept = plugin.quiet_turns.QuietTurnStore(root / "profiles" / "nahida").newest(["s-nahida"])
    assert kept["quiet"] is False, "and Conduit for desktop's notification shows"


def test_conduit_reads_and_sets_it(root, monkeypatch):
    monkeypatch.setattr(api.linked_rooms, "_room_links_root", lambda: root)
    monkeypatch.setattr(api.linked_rooms._room_choices_limiter, "_mints", {})
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    got = client.get(f"{BASE}/rooms/pushes", params={"room_id": "trip"})
    assert got.json() == {"ok": True, "room_id": "trip", "lead_only": False}
    put = client.put(f"{BASE}/rooms/pushes", json={"room_id": "trip", "lead_only": True})
    assert put.json() == {"ok": True, "room_id": "trip", "lead_only": True}
    assert put.headers["cache-control"] == "no-store"
    assert client.get(f"{BASE}/rooms/pushes", params={"room_id": "trip"}).json()["lead_only"] is True
    for body in ({"room_id": "trip"}, {"room_id": "trip", "lead_only": 1}, {"room_id": "../x", "lead_only": True},
                 {"lead_only": True}):
        assert client.put(f"{BASE}/rooms/pushes", json=body).status_code == 400
    assert client.get(f"{BASE}/rooms/pushes").status_code == 400
    (root / "conduit-rooms" / "pushes.json").write_text("{")
    damaged = client.get(f"{BASE}/rooms/pushes", params={"room_id": "trip"})
    assert damaged.status_code == 400 and "damaged" in damaged.json()["detail"]
