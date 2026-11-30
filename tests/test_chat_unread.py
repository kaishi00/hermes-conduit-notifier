"""Unread chats: when each chat last got a row it shows (chat_unread.py,
dashboard/api/chat_unread.py), hermes-conduit#3594."""

import contextlib
import importlib.util
import os
import pathlib
import sqlite3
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

import conduit_push.chat_unread as unread  # noqa: E402

_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_chat_unread", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)


def _state(home, rows):
    """A state.db with ``rows``: (session, role, content, display_kind, timestamp[, active])."""
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, "
                     "content TEXT, display_kind TEXT, timestamp REAL, active INTEGER NOT NULL DEFAULT 1)")
        for row in rows:
            session, role, content, kind, stamp, *rest = row
            conn.execute("INSERT INTO messages (session_id, role, content, display_kind, timestamp, active) "
                         "VALUES (?, ?, ?, ?, ?, ?)", (session, role, content, kind, stamp, rest[0] if rest else 1))
    return home


def test_only_rows_the_chat_shows_count(tmp_path):
    home = _state(tmp_path, [
        ("bot", "user", "plan the week", None, 100.0),
        ("bot", "assistant", "Here's the plan.", None, 110.0),
        # A background turn after it: nothing a person reads.
        ("bot", "user", "Work update from your workstreams. W2 finished.", "hidden", 200.0),
        ("bot", "assistant", "", None, 201.0),  # tool calls only
        ("bot", "tool", "{\"ok\": true}", None, 202.0),
        ("bot", "assistant", "[SILENT]", None, 203.0),
        ("bot", "user", "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns, summarized.", None, 204.0),
        ("bot", "assistant", "An older reply the compaction set aside.", None, 205.0, 0),
        ("cron", "assistant", "Nightly backup finished.", None, 300.0),  # a cron note counts
        ("quiet", "user", "Work update.", "hidden", 50.0),
    ])

    assert unread.last_visible(home, ["bot", "cron", "quiet", "missing", 7, " "]) == {
        "bot": 110.0, "cron": 300.0, "quiet": None, "missing": None}


def test_a_long_run_of_silence_markers_does_not_hide_the_reply_before_it(tmp_path, monkeypatch):
    rows = [("bot", "assistant", "The reply you read.", None, 100.0)]
    rows += [("bot", "assistant", "[SILENT]", None, 200.0 + i) for i in range(30)]
    rows += [("all-quiet", "assistant", "[SILENT]", None, 300.0 + i) for i in range(5)]
    home = _state(tmp_path, rows)
    assert unread.last_visible(home, ["bot"]) == {"bot": 100.0}
    # Past the rows looked at, the chat isn't known: left out, not answered None.
    monkeypatch.setattr(unread, "NEWEST_ROWS", 5)
    assert unread.last_visible(home, ["bot", "all-quiet"]) == {}


def test_an_odd_row_time_leaves_only_its_chat_out(tmp_path):
    home = _state(tmp_path, [
        ("odd", "assistant", "A reply.", None, "2026-11-03 15:43:11"),
        ("bot", "assistant", "Another.", None, 100.0),
    ])
    assert unread.last_visible(home, ["odd", "bot"]) == {"bot": 100.0}


def test_a_home_without_hermes_chats_is_unreadable(tmp_path):
    with pytest.raises(unread.hermes.HermesUnreadable):
        unread.last_visible(tmp_path, ["bot"])


@pytest.fixture()
def route_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    api.chat_unread._chat_unread_limiter._mints.clear()
    return tmp_path


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_the_route_answers_per_chat(route_home):
    _state(route_home, [("bot", "assistant", "Hi.", None, 10.0), ("bot", "user", "wake", "hidden", 20.0)])
    response = _http().post(f"{BASE}/sessions/last-visible?profile=work", json={"ids": ["bot", "gone"]})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "sessions": {"bot": 10.0, "gone": None}}


def test_the_route_refuses_bad_requests_and_says_when_hermes_cant_be_read(route_home):
    http = _http()
    assert http.post(f"{BASE}/sessions/last-visible", json={"ids": "bot"}).status_code == 400
    assert http.post(f"{BASE}/sessions/last-visible", json=[1]).status_code == 400
    assert http.post(f"{BASE}/sessions/last-visible", json={"ids": ["bot"]}).status_code == 503
