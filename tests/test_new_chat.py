"""/new tells Hermes' plugins which chat replaced which (dashboard/api/new_chat.py, hermes-conduit issue 5498)."""

import contextlib
import importlib.util
import pathlib
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("conduit_plugin_api_new_chat", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)
PATH = "/api/plugins/conduit_push/sessions/replaced"


@pytest.fixture()
def fired(monkeypatch):
    calls = []
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    monkeypatch.setattr(api.voice_calls, "_fire_voice_hook", lambda name, **kwargs: calls.append((name, kwargs)))
    api.new_chat._limiter.__init__(60, 60.0)
    return calls


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/conduit_push")
    return TestClient(app)


def _expected(old, new, platform):
    return [("on_session_reset", {"session_id": new, "reason": "new_session", "platform": platform,
                                  "old_session_id": old, "new_session_id": new})]


def _tui(monkeypatch, sessions):
    monkeypatch.setattr(api.core, "_gateway_runner", lambda: None)
    monkeypatch.setattr(api.watch_jobs, "_tui_session_api", lambda: types.SimpleNamespace(_sessions=sessions))


def _authority(monkeypatch, chats):
    live = types.SimpleNamespace(source=types.SimpleNamespace(platform=types.SimpleNamespace(value="local")))
    monkeypatch.setattr(api.core, "_gateway_runner", lambda: object())
    monkeypatch.setattr(api.core, "_authority_session", lambda sid: (None, chats[sid], live) if sid in chats else None)
    monkeypatch.setattr(api.core, "_authority_scope", lambda authority: contextlib.nullcontext())
    # "old" was compacted: its rows are under "old-2" now.
    monkeypatch.setattr(api.core, "_authority_agent",
                        lambda sid: (chats[sid], types.SimpleNamespace(session_id="old-2")) if sid == "old" else None)


def test_the_gateways_chats_are_named_by_the_ids_their_rows_are_under(monkeypatch, client, fired):
    bot = object()
    _authority(monkeypatch, {"old": bot, "new": bot})
    answer = client.post(PATH, json={"old_session_id": "old", "new_session_id": "new"})
    assert answer.json() == {"ok": True, "told": True}
    assert fired == _expected("old-2", "new", "local")


def test_the_dashboards_own_chats_are_named_by_their_stored_ids(monkeypatch, client, fired):
    _tui(monkeypatch, {"r1": {"session_key": "stored-1", "source": "desktop", "profile_home": None},
                       "r2": {"session_key": "stored-2", "source": "desktop", "profile_home": None}})
    assert client.post(PATH, json={"old_session_id": "r1", "new_session_id": "r2"}).json()["told"] is True
    assert fired == _expected("stored-1", "stored-2", "desktop")


def test_chats_of_two_profiles_or_not_open_here_tell_nobody(monkeypatch, client, fired):
    _authority(monkeypatch, {"old": object(), "new": object()})
    assert client.post(PATH, json={"old_session_id": "old", "new_session_id": "new"}).json()["told"] is False
    assert client.post(PATH, json={"old_session_id": "gone", "new_session_id": "new"}).json()["told"] is False
    _tui(monkeypatch, {"a": {"profile_home": "/one"}, "b": {"profile_home": "/two"}})
    assert client.post(PATH, json={"old_session_id": "a", "new_session_id": "b"}).json()["told"] is False
    assert fired == []


@pytest.mark.parametrize("body", [[], {}, {"old_session_id": "a"}, {"old_session_id": "a", "new_session_id": "a"},
                                  {"old_session_id": 1, "new_session_id": "b"},
                                  {"old_session_id": "a", "new_session_id": "b" * 300}])
def test_a_body_that_doesnt_name_two_chats_is_refused(client, fired, body):
    assert client.post(PATH, json=body).status_code == 400
    assert fired == []


def test_a_slow_plugin_doesnt_hold_the_answer(monkeypatch, client, fired):
    import threading
    done = threading.Event()
    _tui(monkeypatch, {"a": {}, "b": {}})
    monkeypatch.setattr(api.new_chat, "HOOK_WAIT_S", 0.05)
    monkeypatch.setattr(api.voice_calls, "_fire_voice_hook", lambda name, **kwargs: done.wait(5))
    try:
        assert client.post(PATH, json={"old_session_id": "a", "new_session_id": "b"}).json()["told"] is True
        assert not done.is_set()
    finally:
        done.set()


def test_a_failing_hook_doesnt_fail_the_new_chat(monkeypatch, client, fired):
    def fail(name, **kwargs):
        raise RuntimeError("a plugin broke")
    _tui(monkeypatch, {"a": {}, "b": {}})
    monkeypatch.setattr(api.voice_calls, "_fire_voice_hook", fail)
    answer = client.post(PATH, json={"old_session_id": "a", "new_session_id": "b"})
    assert (answer.status_code, answer.json()) == (200, {"ok": True, "told": False})
