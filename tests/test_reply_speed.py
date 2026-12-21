"""Each reply's speed (reply_speed.py): the plugin adds up a turn's model calls
from Hermes' post_api_request hook, and the route ties each turn to the reply
it ended on."""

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
SCHEMA = (ROOT / "tests" / "hermes_state_schema.sql").read_text(encoding="utf-8")

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "tools" not in sys.modules:
    _tools = types.ModuleType("tools")
    _tools.__path__ = []
    sys.modules["tools"] = _tools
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


speeds = _load("conduit_push.reply_speed", ROOT / "reply_speed.py")
plugin = _load("conduit_push.__init__", ROOT / "__init__.py")
api = _load("conduit_plugin_api_reply_speed", ROOT / "dashboard" / "plugin_api.py")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path, raising=False)
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_dashboard", None)
    return tmp_path


@pytest.fixture
def db(home):
    conn = sqlite3.connect(home / "state.db")
    conn.executescript(SCHEMA)
    yield conn
    conn.close()


def _session(conn, sid, *, parent=None, started=1.0, ended=None, end_reason=None):
    conn.execute("INSERT INTO sessions (id, source, parent_session_id, started_at, ended_at, end_reason) "
                 "VALUES (?, 'conduit', ?, ?, ?, ?)", (sid, parent, started, ended, end_reason))


def _message(conn, sid, role, content, at):
    return conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                        (sid, role, content, at)).lastrowid


def _get(query):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app).get(f"{BASE}/sessions/reply-speeds{query}")


def test_a_call_is_timed_from_its_first_chunk():
    assert speeds.call_measure(100.0, 104.0, 102.0, {"output_tokens": 100}) == (100, 2.0)


def test_hidden_thinking_and_unstreamed_calls_are_timed_from_the_request():
    # Reasoning tokens may have been written before the first chunk: timed from
    # the request, a speed reads low but never high.
    assert speeds.call_measure(100.0, 104.0, 102.0, {"output_tokens": 100, "reasoning_tokens": 60}) == (100, 4.0)
    assert speeds.call_measure(100.0, 104.0, None, {"output_tokens": 100}) == (100, 4.0)
    # A first chunk outside the call is no first chunk.
    assert speeds.call_measure(100.0, 104.0, 99.0, {"output_tokens": 100}) == (100, 4.0)


def test_a_call_without_tokens_or_times_gives_no_speed():
    assert speeds.call_measure(100.0, 104.0, 102.0, None) is None
    assert speeds.call_measure(100.0, 104.0, 102.0, {"output_tokens": 0}) is None
    assert speeds.call_measure(100.0, 104.0, 102.0, {"output_tokens": float("nan")}) is None
    assert speeds.call_measure(104.0, 100.0, None, {"output_tokens": 10}) is None
    assert speeds.call_measure("x", 100.0, None, {"output_tokens": 10}) is None


def test_the_hook_adds_a_turns_calls_together(home):
    # A tool step, then the answer: one turn, its tokens over its writing time.
    plugin._post_api_request(session_id="s", turn_id="t", started_at=10.0, ended_at=12.0, first_chunk_at=11.0,
                             usage={"output_tokens": 20, "prompt_tokens": 5}, context_length=1000)
    plugin._post_api_request(session_id="s", turn_id="t", started_at=13.0, ended_at=17.0, first_chunk_at=14.0,
                             usage={"output_tokens": 280}, context_length=1000)
    [turn] = speeds.ReplySpeedStore(home).turns(["s"])
    assert (turn["started_at"], turn["ended_at"], turn["output_tokens"], turn["calls"]) == (10.0, 17.0, 300, 2)
    assert speeds.speed(turn) == 75.0


def test_the_hook_keeps_who_served_each_call(home):
    # OpenRouter picks a provider per request: the turn keeps each, in the order they first served it.
    for start, served in ((10.0, "DeepInfra"), (13.0, " Together "), (16.0, "DeepInfra"), (19.0, None)):
        plugin._post_api_request(session_id="s", turn_id="t", started_at=start, ended_at=start + 2,
                                 usage={"output_tokens": 20},
                                 response={"model": "m", "upstream_provider": served})
    [turn] = speeds.ReplySpeedStore(home).turns(["s"])
    assert turn["providers"] == ["DeepInfra", "Together"] and turn["calls"] == 4


def test_a_call_without_token_counts_still_names_its_provider(home):
    store = speeds.ReplySpeedStore(home)
    assert store.add_call("s", "t", 10.0, 12.0, None, None, "Fireworks")
    # Neither a speed nor a provider: nothing kept.
    assert not store.add_call("s", "u", 20.0, 22.0, None, None, None)
    [turn] = store.turns(["s"])
    assert turn["providers"] == ["Fireworks"] and speeds.speed(turn) is None
    [reply] = speeds.replies(store.turns(["s"]), [(7, 11.0)])
    assert reply["row_id"] == 7 and reply["tokens_per_s"] is None and reply["providers"] == ["Fireworks"]


def test_provider_names_are_bounded():
    assert speeds.provider_name("x" * 65) == ""
    assert speeds.provider_name("Deep\nInfra") == "Deep Infra"
    assert speeds.provider_name(42) == "" and speeds.provider_name("  ") == ""
    kept = ""
    for name in ("a", "b", "c", "d", "e"):
        kept = speeds._with_provider(kept, name)
    assert speeds._providers(kept) == ["a", "b", "c", "d"]


def test_a_file_from_before_providers_gains_them(home):
    store = speeds.ReplySpeedStore(home)
    with sqlite3.connect(store.path) as db:
        db.execute("CREATE TABLE turns (session_id TEXT NOT NULL, turn_id TEXT NOT NULL, started_at REAL NOT NULL, "
                   "ended_at REAL NOT NULL, output_tokens INTEGER NOT NULL, seconds REAL NOT NULL, "
                   "calls INTEGER NOT NULL, PRIMARY KEY (session_id, turn_id))")
        db.execute("INSERT INTO turns VALUES ('s', 'old', 1.0, 3.0, 10, 1.0, 1)")
    # Read before any write: the old file shows its speeds without providers.
    assert [turn["providers"] for turn in store.turns(["s"])] == [[]]
    assert store.add_call("s", "new", 10.0, 12.0, None, {"output_tokens": 10}, "Groq")
    assert [turn["providers"] for turn in store.turns(["s"])] == [[], ["Groq"]]


def test_another_process_adding_the_column_first_loses_no_call(home, monkeypatch):
    store = speeds.ReplySpeedStore(home)
    with sqlite3.connect(store.path) as db:
        db.execute("CREATE TABLE turns (session_id TEXT NOT NULL, turn_id TEXT NOT NULL, started_at REAL NOT NULL, "
                   "ended_at REAL NOT NULL, output_tokens INTEGER NOT NULL, seconds REAL NOT NULL, "
                   "calls INTEGER NOT NULL, PRIMARY KEY (session_id, turn_id))")
    real_connect = sqlite3.connect

    class Racing:
        """Sees no providers column, as both processes do before either adds it."""
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args):
            if sql.startswith("ALTER TABLE turns ADD COLUMN providers"):
                self._real.execute(sql)  # the other process's
            return self._real.execute(sql, *args)

        def close(self):
            return self._real.close()

    monkeypatch.setattr(speeds, "_schema_ready", {})
    monkeypatch.setattr(speeds.sqlite3, "connect", lambda *a, **k: Racing(real_connect(*a, **k)))
    assert store.add_call("s", "t", 10.0, 12.0, None, {"output_tokens": 10}, "Groq")
    monkeypatch.setattr(speeds.sqlite3, "connect", real_connect)
    assert [turn["providers"] for turn in store.turns(["s"])] == [["Groq"]]


def test_a_subagents_or_forks_calls_are_not_the_chats(home, monkeypatch):
    monkeypatch.setattr(plugin, "_is_child", lambda session_id: True)
    plugin._post_api_request(session_id="s", turn_id="t", started_at=10.0, ended_at=12.0,
                             usage={"output_tokens": 20})
    assert speeds.ReplySpeedStore(home).turns(["s"]) == []


def test_the_oldest_turns_go_first(home, monkeypatch):
    monkeypatch.setattr(speeds, "MAX_TURNS", 3)
    monkeypatch.setattr(speeds, "PRUNE_EVERY", 1)
    store = speeds.ReplySpeedStore(home)
    for n in range(5):
        store.add_call("s", f"t{n}", 10.0 * n, 10.0 * n + 2, None, {"output_tokens": 10})
    assert [turn["started_at"] for turn in store.turns(["s"])] == [20.0, 30.0, 40.0]


def test_each_turn_lands_on_the_reply_it_ended_on(db, home):
    _session(db, "a", started=1, ended=50, end_reason="compression")
    _session(db, "b", parent="a", started=51)
    _message(db, "a", "user", "hi", 9.0)
    _message(db, "a", "assistant", "", 12.0)  # the tool call, no words
    first = _message(db, "a", "assistant", "Here you go.", 17.5)
    _message(db, "b", "user", "more", 60.0)
    second = _message(db, "b", "assistant", "More.", 63.0)
    db.commit()
    store = speeds.ReplySpeedStore(home)
    store.add_call("a", "t1", 10.0, 17.0, 11.0, {"output_tokens": 300})
    store.add_call("b", "t2", 60.0, 62.5, 61.0, {"output_tokens": 30})
    # A turn still running: its reply isn't saved yet.
    store.add_call("b", "t3", 70.0, 71.0, None, {"output_tokens": 50})
    for asked in ("a", "b"):
        body = _get(f"?session_id={asked}")
        assert body.status_code == 200 and body.headers["cache-control"] == "no-store"
        replies = body.json()["replies"]
        assert [(reply["row_id"], reply["tokens_per_s"]) for reply in replies] == [
            (first, 50.0), (second, 20.0), (None, 50.0)]
        assert replies[0]["output_tokens"] == 300 and replies[0]["seconds"] == 6.0
        assert all(reply["providers"] == [] for reply in replies)


def test_a_reply_belongs_to_one_turn():
    turns = [{"started_at": 10.0, "ended_at": 20.0, "output_tokens": 100, "seconds": 5.0},
             {"started_at": 30.0, "ended_at": 40.0, "output_tokens": 100, "seconds": 2.0}]
    # Saved in the second before the next turn started: both windows hold it, the older turn keeps it.
    assert [reply["row_id"] for reply in speeds.replies(turns, [(7, 29.5)])] == [7, None]


def test_turns_given_out_of_order_are_read_oldest_first():
    turns = [{"started_at": 30.0, "ended_at": 40.0, "output_tokens": 100, "seconds": 2.0},
             {"started_at": 10.0, "ended_at": 20.0, "output_tokens": 100, "seconds": 5.0}]
    replies = speeds.replies(turns, [(7, 19.0), (8, 39.0)])
    assert [(reply["row_id"], reply["tokens_per_s"]) for reply in replies] == [(7, 20.0), (8, 50.0)]


def test_the_trim_has_an_index_on_the_turns_end(home):
    store = speeds.ReplySpeedStore(home)
    store.add_call("s", "a", 10.0, 12.0, None, {"output_tokens": 10})
    with sqlite3.connect(store.path) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "turns_by_end" in names


def test_the_turns_that_ended_longest_ago_go_first(home, monkeypatch):
    monkeypatch.setattr(speeds, "MAX_TURNS", 2)
    monkeypatch.setattr(speeds, "PRUNE_EVERY", 1)
    store = speeds.ReplySpeedStore(home)
    store.add_call("s", "long", 0.0, 2.0, None, {"output_tokens": 10})
    store.add_call("s", "a", 10.0, 12.0, None, {"output_tokens": 10})
    store.add_call("s", "long", 13.0, 15.0, None, {"output_tokens": 10})  # still running: keeps its totals
    store.add_call("s", "b", 20.0, 22.0, None, {"output_tokens": 10})
    assert [(turn["started_at"], turn["calls"]) for turn in store.turns(["s"])] == [(0.0, 2), (20.0, 1)]


def test_a_file_from_before_the_context_columns_gains_them(home):
    store = speeds.ReplySpeedStore(home)
    with sqlite3.connect(store.path) as db:
        db.execute("CREATE TABLE turns (session_id TEXT NOT NULL, turn_id TEXT NOT NULL, started_at REAL NOT NULL, "
                   "ended_at REAL NOT NULL, output_tokens INTEGER NOT NULL, seconds REAL NOT NULL, "
                   "calls INTEGER NOT NULL, providers TEXT NOT NULL DEFAULT '', PRIMARY KEY (session_id, turn_id))")
        db.execute("INSERT INTO turns VALUES ('s', 'old', 1.0, 3.0, 10, 1.0, 1, '')")
    [turn] = store.turns(["s"])
    assert (turn["input_tokens"], turn["cache_read_tokens"], turn["cache_write_tokens"], turn["first_chunk_at"]) == (0, 0, 0, None)
    assert store.add_call("s", "new", 10.0, 12.0, 10.5,
                          {"output_tokens": 10, "input_tokens": 90, "cache_read_tokens": 800, "cache_write_tokens": 10})
    [turn] = store.turns(["s"])[1:]
    assert (turn["input_tokens"], turn["cache_read_tokens"], turn["cache_write_tokens"]) == (90, 800, 10)
    assert turn["first_chunk_at"] == 10.5
    assert speeds.last_turn(store.turns(["s"]))["ttft_s"] == 0.5


def test_call_context_reads_what_the_provider_reported():
    assert speeds.call_context(10.0, 10.5, {"input_tokens": 90, "cache_read_tokens": 800,
                                           "cache_write_tokens": 10}) == (90, 800, 10, 0.5)
    assert speeds.call_context(10.0, None, None) == (0, 0, 0, None)
    assert speeds.call_context(10.0, 9.0, {"input_tokens": 5}) == (5, 0, 0, None)
    assert speeds.call_context(10.0, 11.0, {"input_tokens": -5, "cache_read_tokens": True}) == (0, 0, 0, 1.0)


def test_first_chunk_does_not_require_token_usage(home):
    store = speeds.ReplySpeedStore(home)
    assert store.add_call("s", "t", 1, 2, 1.25, None)
    last = speeds.last_turn(store.turns(["s"]))
    assert last["ttft_s"] == 0.25 and last["tokens_per_s"] is None
    assert store.add_call("s", "u", 3, 4, 6, {"output_tokens": 9})
    store.add_call("s", "u", 8, 9, 8.1, {"reasoning_tokens": 2, "output_tokens": 10})
    last = speeds.last_turn(store.turns(["s"]))
    assert last["ttft_s"] is None and last["reasoning_tokens"] == 2


def test_a_short_call_counts_output_but_not_speed(home):
    store = speeds.ReplySpeedStore(home)
    assert store.add_call("s", "t", 1, 1.01, None, {"output_tokens": 5})
    last = speeds.last_turn(store.turns(["s"]))
    assert last["output_tokens"] == 5 and last["tokens_per_s"] is None
    store.add_call("s", "t", 2, 3, None, {"output_tokens": 10})
    last = speeds.last_turn(store.turns(["s"]))
    assert last["output_tokens"] == 15 and last["tokens_per_s"] == 10
    assert speeds.replies(store.turns(["s"]), [(1, 3)])[0]["output_tokens"] == 10


def test_a_turn_keeps_its_prompt_cache_and_first_token(home):
    store = speeds.ReplySpeedStore(home)
    store.add_call("s", "t", 10.0, 12.0, 10.25,
                   {"output_tokens": 100, "input_tokens": 90, "cache_read_tokens": 1900, "cache_write_tokens": 10})
    store.add_call("s", "t", 13.0, 15.0, 14.0,
                   {"output_tokens": 100, "input_tokens": 100, "cache_read_tokens": 2000, "cache_write_tokens": 0})
    [turn] = store.turns(["s"])
    assert (turn["input_tokens"], turn["cache_read_tokens"], turn["cache_write_tokens"]) == (190, 3900, 10)
    # The first call's wait stands; a later call's doesn't move it.
    assert turn["first_chunk_at"] == 10.25
    last = speeds.last_turn(store.turns(["s"]))
    assert last["ttft_s"] == 0.25 and last["tokens_per_s"] == 72.7 and last["output_tokens"] == 200
    assert speeds.last_turn([]) is None


def test_an_old_hermes_without_cost_columns_is_told_so(home):
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT)")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL)")
    conn.execute("INSERT INTO sessions (id) VALUES ('a')")
    conn.commit()
    conn.close()
    assert _get("?session_id=a").status_code == 501


def test_a_chat_without_kept_speeds_has_none(db):
    _session(db, "a")
    db.commit()
    assert _get("?session_id=a").json() == {"session_id": "a", "replies": []}


def test_refusals(db):
    assert _get("?session_id=nope").status_code == 404
    response = _get("")
    assert response.status_code == 400 and response.headers["cache-control"] == "no-store"


def test_the_capability_is_listed():
    assert "reply-speeds" in api.capabilities.ROUTE_CAPABILITIES


def test_reply_speed_uses_journal_schema_cache_and_periodic_prune(home, monkeypatch):
    monkeypatch.setattr(speeds, "_schema_ready", {})
    monkeypatch.setattr(speeds, "_write_counts", {})
    monkeypatch.setattr(speeds, "MAX_TURNS", 2)
    monkeypatch.setattr(speeds, "PRUNE_EVERY", 4)
    journal_calls = []
    real_apply = speeds.sqlite_journal.apply

    def spy_apply(conn, path, **kwargs):
        journal_calls.append(path)
        return real_apply(conn, path, **kwargs)

    monkeypatch.setattr(speeds.sqlite_journal, "apply", spy_apply)
    store = speeds.ReplySpeedStore(home)
    # Write 1 prunes (count % PRUNE_EVERY == 1, bounding short-lived CLI runs);
    # writes 2, 3, 4 skip pruning even once rows exceed MAX_TURNS.
    for n in range(4):
        assert store.add_call("s", f"t{n}", 10.0 * n, 10.0 * n + 2, None, {"output_tokens": 10})
    assert len(store.turns(["s"])) == 4, "writes 2..4 should not prune on every call"
    assert len(journal_calls) == 4

    # 5th write hits count % PRUNE_EVERY == 1 again and prunes down to MAX_TURNS.
    assert store.add_call("s", "t4", 40.0, 42.0, None, {"output_tokens": 10})
    assert [t["started_at"] for t in store.turns(["s"])] == [30.0, 40.0]

    # Schema init is cached per (realpath, st_dev, st_ino) + schema_version and uses isolation_level=None + BEGIN IMMEDIATE.
    seen_sql = []
    real_connect = sqlite3.connect

    class SpyConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args):
            seen_sql.append(sql)
            return self._real.execute(sql, *args)

        def close(self):
            return self._real.close()

    connect_kwargs = []

    def spy_connect(*args, **kwargs):
        connect_kwargs.append(kwargs)
        return SpyConn(real_connect(*args, **kwargs))

    monkeypatch.setattr(speeds.sqlite3, "connect", spy_connect)
    assert store.add_call("s", "t5", 50.0, 52.0, None, {"output_tokens": 10})
    assert connect_kwargs[-1].get("isolation_level") is None
    assert "BEGIN IMMEDIATE" in seen_sql
    assert not any("CREATE TABLE" in sql for sql in seen_sql), "cached schema must not re-run DDL"

    # Dropping the table in place bumps PRAGMA schema_version and re-initializes cleanly.
    monkeypatch.setattr(speeds.sqlite3, "connect", real_connect)
    with real_connect(store.path) as con:
        con.execute("DROP TABLE turns")
    assert store.add_call("s", "t6", 60.0, 62.0, None, {"output_tokens": 10})
    assert [t["started_at"] for t in store.turns(["s"])] == [60.0]
