"""One chat's tokens and cost (hermes-conduit#2699): its row, its compression
continuations and its subagent runs, read from Hermes' sessions table."""

import importlib.util
import json
import os
import pathlib
import sqlite3
import sys
import time
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"
SCHEMA = (ROOT / "tests" / "hermes_state_schema.sql").read_text(encoding="utf-8")

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_session_usage",
                                                  ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


def _add(conn, sid, *, source="conduit", parent=None, started=1.0, ended=None, end_reason=None, model="m", model_config=None,
         calls=1, input_tokens=100, output_tokens=10, cache_read=0, reasoning=0, tools=0,
         estimated=None, actual=None, status=None):
    conn.execute(
        "INSERT INTO sessions (id, source, parent_session_id, started_at, ended_at, end_reason, model, "
        "model_config, api_call_count, input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, "
        "tool_call_count, estimated_cost_usd, actual_cost_usd, cost_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (sid, source, parent, started, ended, end_reason, model, model_config, calls, input_tokens, output_tokens,
         cache_read, reasoning, tools, estimated, actual, status))
    # The route reads its own connection, so a row it must see has to be committed here.
    conn.commit()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path, raising=False)
    # No per-profile plugin gate: a real Hermes' would refuse made-up profiles.
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_dashboard", None)
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.executescript(SCHEMA)
    yield conn
    conn.close()


def _get(query):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app).get(f"{BASE}/sessions/usage{query}")


def test_a_compressed_chat_counts_every_row_it_continued_into(db):
    _add(db, "a", started=1, ended=5, end_reason="compression", input_tokens=1000, output_tokens=100,
         estimated=0.10, status="estimated")
    _add(db, "b", parent="a", started=6, ended=9, end_reason="compression", input_tokens=500, output_tokens=50,
         estimated=0.05, status="estimated")
    _add(db, "c", parent="b", started=10, model="newest", input_tokens=200, output_tokens=20,
         estimated=0.02, status="estimated")
    db.commit()
    # Asked by any row of the chain, the answer is the whole chat's.
    for sid in ("a", "b", "c"):
        body = _get(f"?session_id={sid}").json()
        assert body["input_tokens"] == 1700 and body["output_tokens"] == 170
        assert body["compressions"] == 2
        assert body["cost_usd"] == pytest.approx(0.17)
        assert body["cost_status"] == "estimated"
        assert body["model"] == "newest" and body["newest_session_id"] == "c"
        assert body["started_at"] == 1


def test_subagents_count_and_branches_do_not(db):
    _add(db, "chat", started=1, ended=20, end_reason="branched", input_tokens=100, actual=1.0, status="actual")
    _add(db, "sub", parent="chat", started=2, input_tokens=40, actual=0.5, status="actual")
    _add(db, "subsub", parent="sub", started=3, input_tokens=10, actual=0.25, status="actual")
    _add(db, "branch", parent="chat", started=21, input_tokens=9999, actual=9.0, status="actual")
    _add(db, "marked", parent="chat", started=4, model_config='{"_branched_from": "chat"}', input_tokens=8888)
    db.commit()
    body = _get("?session_id=chat").json()
    assert body["input_tokens"] == 150
    assert body["subagent_runs"] == 2
    assert body["cost_usd"] == pytest.approx(1.75)
    assert body["cost_status"] == "actual"


def test_an_unpriced_chat_has_no_cost_rather_than_zero(db):
    # Hermes stores an unknown price as 0; the status says it wasn't priced.
    _add(db, "local", estimated=0.0, status="unknown")
    db.commit()
    body = _get("?session_id=local").json()
    assert body["cost_usd"] is None and body["cost_status"] == "unknown"


def test_a_plan_without_per_token_billing_is_included(db):
    _add(db, "plan", estimated=0.0, status="included")
    db.commit()
    body = _get("?session_id=plan").json()
    assert body["cost_usd"] == 0 and body["cost_status"] == "included"


def test_some_calls_unpriced_make_the_cost_a_floor(db):
    _add(db, "mixed", started=1, ended=5, end_reason="compression", estimated=0.3, status="estimated")
    _add(db, "tail", parent="mixed", started=6, estimated=0.0, status="unknown")
    db.commit()
    body = _get("?session_id=mixed").json()
    assert body["cost_usd"] == pytest.approx(0.3) and body["cost_status"] == "partial"


def test_a_row_that_never_ran_says_nothing_about_cost(db):
    _add(db, "fresh", calls=0, input_tokens=0, output_tokens=0)
    db.commit()
    body = _get("?session_id=fresh").json()
    assert body["input_tokens"] == 0 and body["cost_usd"] is None and body["cost_status"] == "unknown"


def test_a_subagent_that_compressed_is_one_run(db):
    _add(db, "chat", started=1, input_tokens=100)
    _add(db, "sub", parent="chat", started=2, ended=4, end_reason="compression", input_tokens=40)
    _add(db, "sub-tail", parent="sub", started=5, input_tokens=10)
    db.commit()
    body = _get("?session_id=chat").json()
    assert body["input_tokens"] == 150
    assert body["subagent_runs"] == 1 and body["compressions"] == 0


def test_a_branch_that_compressed_keeps_its_continuation(db):
    # The continuation inherits the branch's model_config, marker and all.
    marker = '{"_branched_from": "root"}'
    _add(db, "root", started=1, input_tokens=1000)
    _add(db, "branch", parent="root", started=2, ended=5, end_reason="compression", model_config=marker,
         input_tokens=100)
    _add(db, "branch-tail", parent="branch", started=6, model_config=marker, model="newest", input_tokens=10)
    db.commit()
    for sid in ("branch", "branch-tail"):
        body = _get(f"?session_id={sid}").json()
        assert body["input_tokens"] == 110 and body["compressions"] == 1
        assert body["newest_session_id"] == "branch-tail" and body["model"] == "newest"
    # The root doesn't count its branch.
    assert _get("?session_id=root").json()["input_tokens"] == 1000


def test_a_reset_and_a_tools_session_are_told_apart(db):
    _add(db, "chat", started=1, ended=5, end_reason="compression", input_tokens=100)
    _add(db, "reset", parent="chat", started=6, model_config='{"_reset_from": "chat"}', input_tokens=7777)
    _add(db, "tool", source="tool", parent="chat", started=2, input_tokens=5)
    _add(db, "delegate", parent="chat", started=7, model_config='{"_delegate_from": "chat"}', input_tokens=20)
    db.commit()
    body = _get("?session_id=chat").json()
    # The delegate started after the compression but is a run, not the continuation.
    assert body["compressions"] == 0
    assert body["input_tokens"] == 125
    assert body["subagent_runs"] == 1


def test_a_chat_row_continued_twice_counts_no_run(db):
    _add(db, "chat", started=1, ended=5, end_reason="compression", input_tokens=100)
    _add(db, "first", parent="chat", started=6, input_tokens=10)
    _add(db, "second", parent="chat", started=7, input_tokens=20)
    db.commit()
    for sid in ("chat", "first", "second"):
        body = _get(f"?session_id={sid}").json()
        assert body["newest_session_id"] == "second" and body["compressions"] == 1
        assert body["input_tokens"] == 130 and body["subagent_runs"] == 0


def test_a_hermes_without_the_cost_columns_says_so(db):
    db.execute("ALTER TABLE sessions DROP COLUMN cost_status")
    _add_old = "INSERT INTO sessions (id, source, started_at) VALUES ('old', 'cli', 1)"
    db.execute(_add_old)
    db.commit()
    response = _get("?session_id=old")
    assert response.status_code == 501
    assert response.headers["cache-control"] == "no-store"


def test_refusals(db):
    missing = _get("?session_id=nope")
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "no-store"
    response = _get("")
    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"


def test_the_capability_is_listed():
    assert "session-usage" in api.capabilities.ROUTE_CAPABILITIES


# --- Whether the chat's prompt cache is warm (warm / cold) --------------------


def _clock_event(*, session="a", model_config=None, seconds=250, estimated=None, tier="5m", confidence="proven",
                 route=None):
    """A saved prompt-cache clock as Hermes writes it: the route it was sent on,
    one deadline per covered tier, and the two ends."""
    now = time.time()
    route = route or ["anthropic", "https://api.anthropic.com", "m"]
    return json.dumps({
        "route": route, "destination": route, "route_class": "anthropic_spec", "requested_ttl": tier,
        "sent_at": now, "read_tokens": 100, "write_tokens": 0, "tier": tier, "confidence": confidence,
        "reason": "read", "coverage": {tier: now + seconds}, "guaranteed_until": now + seconds,
        "estimated_until": now + (estimated if estimated is not None else seconds + 60),
        "session_id": session, "generation": 0,
    })


def _set_clock(db, session, raw):
    db.execute("UPDATE sessions SET prompt_cache_clock = ? WHERE id = ?", (raw, session))
    db.commit()


def test_a_chat_whose_cache_is_certainly_warm_says_warm(db):
    _add(db, "a", model_config='{"provider": "anthropic", "base_url": "https://api.anthropic.com"}')
    _set_clock(db, "a", _clock_event())
    body = _get("?session_id=a").json()
    assert body["prompt_cache"]["state"] == "warm"
    assert body["prompt_cache"]["tier"] == "5m"
    assert body["prompt_cache"]["session_id"] == "a"
    assert body["prompt_cache"]["confidence"] == "proven"


def test_a_chat_past_its_estimated_end_says_cold(db):
    _add(db, "a", model_config='{"provider": "anthropic", "base_url": "https://api.anthropic.com"}')
    _set_clock(db, "a", _clock_event(seconds=-500, estimated=-100))
    assert _get("?session_id=a").json()["prompt_cache"]["state"] == "cold"


def test_between_the_two_ends_nothing_is_claimed(db):
    # Guarantee over, expiry estimate not reached: the cache MAY still be warm, which is neither word.
    _add(db, "a", model_config='{"provider": "anthropic", "base_url": "https://api.anthropic.com"}')
    _set_clock(db, "a", _clock_event(seconds=-10, estimated=100))
    assert _get("?session_id=a").json()["prompt_cache"]["state"] == "unknown"


def test_a_chat_whose_model_changed_has_no_window(db):
    # Hermes drops a saved clock saved on another route: the new one never saw this prefix.
    _add(db, "a", model="switched", model_config='{"provider": "anthropic", "base_url": "https://api.anthropic.com"}')
    _set_clock(db, "a", _clock_event())
    assert _get("?session_id=a").json()["prompt_cache"] is None


def test_a_compressed_chat_reports_its_newest_rows_window(db):
    # A compression continues the chat into a new row; that row's clock is the chat's.
    _add(db, "old", started=1, ended=5, end_reason="compression",
         model_config='{"provider": "anthropic", "base_url": "https://api.anthropic.com"}')
    _add(db, "new", parent="old", started=6,
         model_config='{"provider": "anthropic", "base_url": "https://api.anthropic.com"}')
    _set_clock(db, "old", _clock_event(session="old", seconds=-900, estimated=-800))
    _set_clock(db, "new", _clock_event(session="new"))
    body = _get("?session_id=old").json()
    assert body["prompt_cache"]["state"] == "warm" and body["prompt_cache"]["session_id"] == "new"


def test_a_chat_that_never_touched_a_cache_has_no_window(db):
    _add(db, "a")
    assert _get("?session_id=a").json()["prompt_cache"] is None


def test_a_hermes_without_the_cache_columns_still_answers_usage(db):
    # The clock column came after the cost columns: its absence costs the cache line, not the route.
    db.execute("ALTER TABLE sessions DROP COLUMN prompt_cache_clock")
    _add(db, "a", input_tokens=42)
    body = _get("?session_id=a").json()
    assert body["input_tokens"] == 42
    assert body["prompt_cache"] is None
