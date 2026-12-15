"""A bot's line said through its pet: conduit_pet_say, kept per home, read by GET /pet-said (pets stage 2)."""
import contextlib
import importlib.util
import json
import os
import pathlib
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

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


said = _load("conduit_push.pet_say", ROOT / "pet_say.py")
tool = _load("conduit_push.pet_say_tool", ROOT / "pet_say_tool.py")
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_pet_say", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)


def test_the_newest_line_shows_until_its_time(tmp_path):
    first = said.say(tmp_path, "Looking it up", now=100.0)
    line = said.say(tmp_path, "  Found   it! ", tone="success", seconds=10, now=101.0)
    assert line["id"] != first["id"]
    assert said.read(tmp_path, now=105.0) == {"id": line["id"], "text": "Found it!", "tone": "success", "at": 101.0, "until": 111.0}
    assert said.read(tmp_path, now=111.0) is None


def test_seconds_are_kept_within_bounds(tmp_path):
    assert said.say(tmp_path, "hi", seconds=1, now=0.0)["until"] == said.SECONDS_MIN
    assert said.say(tmp_path, "hi", seconds=1000, now=0.0)["until"] == said.SECONDS_MAX
    assert said.say(tmp_path, "hi", now=0.0)["until"] == said.SECONDS_DEFAULT


@pytest.mark.parametrize("text, tone, seconds", [("", None, None), ("   ", None, None), (None, None, None),
                                                 ("x" * (said.TEXT_MAX + 1), None, None), ("hi", "loud", None),
                                                 ("hi", None, True), ("hi", None, "5"), ("hi", None, float("nan")),
                                                 ("hi", None, 10 ** 400)])
def test_a_bad_line_is_refused(tmp_path, text, tone, seconds):
    with pytest.raises(said.PetSayError):
        said.say(tmp_path, text, tone=tone, seconds=seconds)
    assert said.read(tmp_path) is None


def test_an_unreadable_or_odd_file_is_no_line(tmp_path):
    path = tmp_path / said.FILE_NAME
    path.write_text("{", encoding="utf-8")
    assert said.read(tmp_path) is None
    path.write_text(json.dumps({"id": "a", "text": "hi", "at": 0, "until": 10_000}), encoding="utf-8")
    # A line kept for longer than a line can be (a clock jump, a hand-edited file) isn't shown.
    assert said.read(tmp_path, now=5.0) is None
    path.write_text(json.dumps({"id": "a", "text": "hi", "at": 1000, "until": 1010}), encoding="utf-8")
    # A line from the future is from another clock.
    assert said.read(tmp_path, now=10.0) is None
    # A number too big for a float is no time at all, not a crash.
    path.write_text('{"id": "a", "text": "hi", "at": 0, "until": 1' + "0" * 400 + '}', encoding="utf-8")
    assert said.read(tmp_path, now=5.0) is None


def test_the_tool_says_it_and_a_subagent_cannot(tmp_path):
    answer = json.loads(tool.handle({"text": "On it", "tone": "wait"}, session_id="s-1", home=tmp_path, now=50.0))
    assert answer["ok"] is True and answer["shown_for"] == said.SECONDS_DEFAULT
    assert said.read(tmp_path, now=51.0)["text"] == "On it"
    child = json.loads(tool.handle({"text": "Me too"}, session_id="child", is_child=lambda s: s == "child", home=tmp_path))
    assert child["error"] == "subagent"
    assert said.read(tmp_path, now=52.0)["text"] == "On it"
    # A fork's execute_code call carries no session; is_child still knows it by its context.
    fork = json.loads(tool.handle({"text": "Me three"}, session_id=None, is_child=lambda s: True, home=tmp_path))
    assert fork["error"] == "subagent"
    assert said.read(tmp_path, now=52.0)["text"] == "On it"
    bad = json.loads(tool.handle({"text": ""}, session_id="s-1", home=tmp_path))
    assert bad["error"] == "invalid"
    huge = json.loads(tool.handle({"text": "hi", "seconds": 10 ** 400}, session_id="s-1", home=tmp_path))
    assert huge["error"] == "invalid"


def test_the_tool_is_offered_only_with_a_conduit_and_a_pet(monkeypatch):
    here = _load("conduit_push.conduit_here", ROOT / "conduit_here.py")
    monkeypatch.setattr(here, "available", lambda: True)
    assert tool.available(lambda: {"display": {"pet": {"enabled": True, "slug": "boba"}}}) is True
    assert tool.available(lambda: {"display": {"pet": {"enabled": False}}}) is False
    assert tool.available(lambda: {"display": {}}) is False
    assert tool.available(lambda: None) is False

    def broken():
        raise OSError("gone")
    assert tool.available(broken) is False
    monkeypatch.setattr(here, "available", lambda: False)
    assert tool.available(lambda: {"display": {"pet": {"enabled": True}}}) is False


def test_the_route_reads_the_profile_s_line(monkeypatch, tmp_path):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    api.pets._pet_said_limiter._mints.clear()
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    http = TestClient(app)
    assert http.get(f"{BASE}/pet-said").json() == {"ok": True, "said": None}
    line = said.say(tmp_path, "Halfway there", seconds=60)
    response = http.get(f"{BASE}/pet-said", params={"profile": "furina"})
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"ok": True, "said": line}


def test_a_missing_pet_say_asks_for_an_update(monkeypatch, tmp_path):
    monkeypatch.setattr(api.core, "_plugin_root", lambda: str(tmp_path))
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    monkeypatch.setattr(api.pets, "_module", None)
    api.pets._pet_said_limiter._mints.clear()
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    response = TestClient(app).get(f"{BASE}/pet-said")
    assert response.status_code == 501
    assert "update the plugin" in response.json()["detail"]
