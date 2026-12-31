"""Muted group rooms (room_mute.py): reply and failure pushes wait out the
mute, approvals and questions don't use this store."""
import os
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_room_choices import ROOT, _load, api
from test_room_rules import _room_session, plugin

mutes = _load("conduit_push.room_mute", ROOT / "room_mute.py")
BASE = "/api/plugins/conduit_push"


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_a_timed_mute_ends_on_its_own(tmp_path):
    clock = Clock()
    assert not mutes.muted(tmp_path, "trip", clock=clock)
    assert mutes.set_mute(tmp_path, "trip", 900, clock=clock) == [
        {"room_id": "trip", "until": 1900.0, "remaining_s": 900}]
    assert mutes.muted(tmp_path, "trip", clock=clock)
    assert not mutes.muted(tmp_path, "other", clock=clock)
    clock.now = 1899.0
    assert mutes.muted(tmp_path, "trip", clock=clock)
    clock.now = 1900.0
    assert not mutes.muted(tmp_path, "trip", clock=clock)
    assert mutes.mutes(tmp_path, clock=clock) == []
    assert (tmp_path / mutes.FILE_NAME).stat().st_mode & 0o777 == 0o600


def test_until_unmuted_lasts_and_unmuting_ends_it(tmp_path):
    clock = Clock()
    assert mutes.set_mute(tmp_path, "trip", None, clock=clock) == [
        {"room_id": "trip", "until": None, "remaining_s": None}]
    clock.now += 10 * 366 * 86400
    assert mutes.muted(tmp_path, "trip", clock=clock)
    assert mutes.set_mute(tmp_path, "trip", 0, clock=clock) == []
    assert not mutes.muted(tmp_path, "trip", clock=clock)


def test_muting_again_replaces_and_bad_input_is_refused(tmp_path):
    clock = Clock()
    mutes.set_mute(tmp_path, "trip", None, clock=clock)
    clock.now += 1
    assert mutes.set_mute(tmp_path, "trip", 3600, clock=clock)[0]["until"] == 4601.0
    assert mutes.parse({"room_id": "trip", "mute_s": 10800}) == ("trip", 10800.0)
    assert mutes.parse({"room_id": "trip", "mute_s": None}) == ("trip", None)
    assert mutes.parse({"room_id": "trip", "mute_s": 0}) == ("trip", 0.0)
    for body in ({"room_id": "../x", "mute_s": 60}, {"room_id": "trip"},
                 {"room_id": "trip", "mute_s": -1}, {"room_id": "trip", "mute_s": True},
                 {"room_id": "trip", "mute_s": mutes.MAX_MUTE_S + 1}, {"mute_s": 60}, "trip"):
        with pytest.raises(mutes.RoomMuteError):
            mutes.parse(body)


def test_conduit_reads_and_sets_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(api.linked_rooms._room_choices_limiter, "_mints", {})
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    assert client.get(f"{BASE}/rooms/muted").json() == {"ok": True, "rooms": []}
    put = client.put(f"{BASE}/rooms/muted", json={"room_id": "trip", "mute_s": 10800})
    assert put.json()["ok"] is True
    assert put.json()["rooms"][0]["room_id"] == "trip"
    assert put.json()["rooms"][0]["remaining_s"] == 10800
    assert put.json()["rooms"][0]["until"] > 0
    assert [room["room_id"] for room in client.get(f"{BASE}/rooms/muted").json()["rooms"]] == ["trip"]
    assert client.put(f"{BASE}/rooms/muted", json={"room_id": "trip", "mute_s": None}).json()["rooms"][0]["remaining_s"] is None
    assert client.put(f"{BASE}/rooms/muted", json={"room_id": "trip", "mute_s": 0}).json() == {"ok": True, "rooms": []}
    for body in ({"room_id": "../x", "mute_s": 60}, {"room_id": "trip"}, {"mute_s": 60}):
        assert client.put(f"{BASE}/rooms/muted", json=body).status_code == 400


def test_a_muted_rooms_reply_and_failure_stay_in_the_room(tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "nahida"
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

    def turn(reply, *, failed=False):
        plugin._post_llm_call(session_id="s-nahida", turn_id="t", assistant_response=reply)
        plugin._on_session_end(session_id="s-nahida", turn_id="t", completed=not failed,
                               failed=failed, interrupted=False)

    turn("Hello from the room.")
    assert [event["type"] for event in events] == ["response.ready"]
    events.clear()
    mutes.set_mute(home, "trip", 3600)
    turn("Hello again.")
    assert events == []
    turn("The provider returned an error.", failed=True)
    assert events == []
    mutes.set_mute(home, "trip", 0)
    turn("Hello once more.")
    assert [event["type"] for event in events] == ["response.ready"]
