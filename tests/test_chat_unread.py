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


# --- Chat list previews (dashboard/api/chat_previews.py), hermes-conduit#3717 ---


def test_the_preview_is_the_newest_message_the_chat_shows(tmp_path):
    home = _state(tmp_path, [
        ("bot", "user", "plan the week", None, 100.0),
        ("bot", "assistant", "Here's   the\n\nplan.", None, 110.0),
        ("bot", "user", "Work update from your workstreams.", "hidden", 200.0),
        ("bot", "assistant", "", None, 201.0),
        ("bot", "assistant", "[SILENT]", None, 203.0),
        ("mine", "assistant", "Done.", None, 10.0),
        ("mine", "user", "what about Friday?", None, 20.0),
        ("quiet", "user", "Work update.", "hidden", 50.0),
    ])
    assert unread.latest_preview(home, ["bot", "mine", "quiet", "missing", 7]) == {
        "bot": {"role": "assistant", "text": "Here's the plan.", "at": 110.0},
        "mine": {"role": "user", "text": "what about Friday?", "at": 20.0},
        "quiet": None,
        "missing": None,
    }


def test_a_prompt_previews_as_typed(tmp_path):
    home = _state(tmp_path, [
        ("pic", "assistant", "Earlier reply.", None, 1.0),
        ("pic", "user", "[screenshot]\n[screenshot detail=high]", None, 2.0),  # only pictures: passed over
        ("ctx", "user", "look at this\n[screenshot]\n<memory-context>recalled</memory-context>", None, 3.0),
        ("ref", "user", "summarize @file:notes.md\n--- Attached Context ---\nthe file's text", None, 4.0),
        ("long", "assistant", "word " * 200, None, 5.0),
    ])
    found = unread.latest_preview(home, ["pic", "ctx", "ref", "long"])
    assert found["pic"] == {"role": "assistant", "text": "Earlier reply.", "at": 1.0}
    assert found["ctx"]["text"] == "look at this"
    assert found["ref"]["text"] == "summarize @file:notes.md"
    assert len(found["long"]["text"]) <= unread.PREVIEW_CHARS and found["long"]["text"].startswith("word word")


def test_a_note_previews_as_a_note_and_a_cron_report_by_its_job(tmp_path):
    # Issue 4809: a note is stored as a user row, but nobody typed it.
    header = '[Cron job "Morning briefing" report: shown in the chat, no reply asked for]'
    home = _state(tmp_path, [
        ("brief", "assistant", "Earlier reply.", None, 1.0),
        ("brief", "user", header + "\n\nRain at 9.\n@image:/home/me/.hermes/cache/radar.png", "internal_notification", 2.0),
        ("carried", "user", header + "\n\nRain at 10.", None, 3.0),  # a compaction's carry dropped its type
        ("done", "user", "Your research finished.", "internal_notification", 4.0),
        ("bare", "user", header, "internal_notification", 5.0),
        ("folded", "user", "[CONTEXT SUMMARY]: Earlier.\n\n--- END OF CONTEXT SUMMARY — respond to the message below, "
         "not the summary above ---\n\n" + header + "\n\nRain at 11.", None, 6.0),
    ])
    assert unread.latest_preview(home, ["brief", "carried", "done", "bare", "folded"]) == {
        "brief": {"role": "note", "text": "Morning briefing: Rain at 9. radar.png", "at": 2.0},
        "carried": {"role": "note", "text": "Morning briefing: Rain at 10.", "at": 3.0},
        "done": {"role": "note", "text": "Your research finished.", "at": 4.0},
        "bare": {"role": "note", "text": "Morning briefing", "at": 5.0},
        "folded": {"role": "note", "text": "Morning briefing: Rain at 11.", "at": 6.0},
    }


def test_the_preview_knows_a_cron_note_by_the_header_the_plugin_writes():
    from conduit_push import cron_bot_chat
    found = unread._CRON_NOTE.match(cron_bot_chat.HEADER.format(name="News") + "\n\nRain.")
    assert found and found.group(1) == "News"


def test_an_odd_time_still_previews(tmp_path):
    home = _state(tmp_path, [("odd", "assistant", "A reply.", None, "2026-11-03 15:43:11")])
    assert unread.latest_preview(home, ["odd"]) == {"odd": {"role": "assistant", "text": "A reply.", "at": None}}


def test_the_preview_route_answers_per_chat(route_home):
    api.chat_previews._chat_previews_limiter._mints.clear()
    _state(route_home, [("bot", "assistant", "Hi.", None, 10.0), ("bot", "user", "wake", "hidden", 20.0)])
    http = _http()
    response = http.post(f"{BASE}/sessions/latest-preview?profile=work", json={"ids": ["bot", "gone"]})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "sessions": {
        "bot": {"role": "assistant", "text": "Hi.", "at": 10.0}, "gone": None}}
    assert http.post(f"{BASE}/sessions/latest-preview", json={"ids": "bot"}).status_code == 400


def test_the_preview_route_says_when_hermes_cant_be_read(route_home):
    api.chat_previews._chat_previews_limiter._mints.clear()
    assert _http().post(f"{BASE}/sessions/latest-preview", json={"ids": ["bot"]}).status_code == 503


def test_a_summary_folded_into_the_newest_row_is_not_its_preview(tmp_path):
    home = _state(tmp_path, [
        ("prior", "user", "lets wire those up", None, 1.0),
        ("prior", "assistant", "[PRIOR CONTEXT — for reference only; not a new message]\nWiring all three now.\n\n"
         "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]\n\n[CONTEXT COMPACTION — REFERENCE ONLY] "
         "Earlier turns were compacted.", None, 2.0),
        ("ended", "user", "[CONTEXT SUMMARY]: Earlier.\n\n--- END OF CONTEXT SUMMARY — respond to the message below, "
         "not the summary above ---\n\nWhat about j3?", None, 3.0),
    ])
    found = unread.latest_preview(home, ["prior", "ended"])
    assert found["prior"]["text"] == "Wiring all three now."
    assert found["ended"] == {"role": "user", "text": "What about j3?", "at": 3.0}
