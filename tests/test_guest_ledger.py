"""The guest turn ledger: turns, chats, batches, tools, request dedupe and usage on disk."""
import importlib.util
import os
import pathlib
import stat
import sys
import types
from datetime import datetime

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


for _name in ("sealing", "room_identity", "room_envelope", "room_mailbox", "guest_protocol", "room_links"):
    _load(f"conduit_push.{_name}", ROOT / f"{_name}.py")
_load("conduit_push.sqlite_journal", ROOT / "sqlite_journal.py")
lane = _load("conduit_push.guest_lane", ROOT / "guest_lane.py")
ledger_module = _load("conduit_push.guest_ledger", ROOT / "guest_ledger.py")
Ledger = ledger_module.Ledger
Chat = ledger_module.Chat


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def ledger(tmp_path, clock):
    return Ledger(tmp_path, clock=clock)


@pytest.fixture(autouse=True)
def _fresh_hook_cache():
    ledger_module._hook_cache.clear()
    yield
    ledger_module._hook_cache.clear()


def test_begin_twice_returns_the_same_turn(ledger):
    first, created = ledger.begin("t1", "g1", "chat1", "rei")
    ledger.waiting("t1")
    again, created_again = ledger.begin("t1", "g1", "chat1", "rei")
    assert created is True and first.state == "running"
    assert created_again is False and again.id == "t1"
    assert again.state == "waiting"


def test_the_file_is_owner_only(ledger):
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600
    assert ledger.path.parent.name == lane.DIRECTORY


def test_batches_after_returns_only_later_ones_and_end_drops_them(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    for n in (1, 2, 3):
        ledger.batch("t1", n, "delta", {"text": f"b{n}"})
    assert ledger.batches_after("t1", 1) == [(2, "delta", {"text": "b2"}), (3, "delta", {"text": "b3"})]
    ledger.end("t1", "done", text="hi", usage={"input_tokens": 3}, last_n=3)
    assert ledger.batches_after("t1", 0) == []
    turn = ledger.get("t1")
    assert (turn.state, turn.text, turn.last_n, turn.ended_at) == ("done", "hi", 3, int(ledger.clock()))
    assert turn.usage == {"input_tokens": 3}


def test_restart_marks_orphaned_turns_lost(tmp_path, clock):
    first = Ledger(tmp_path, clock=clock)
    first.begin("t1", "g1", "c1", "rei")
    first.begin("t2", "g1", "c2", "rei")
    first.waiting("t2")
    first.begin("t3", "g1", "c3", "rei")
    first.end("t3", "done", text="x", last_n=1)
    fresh = Ledger(tmp_path, clock=clock)
    assert {t.id for t in fresh.orphaned(set())} == {"t1", "t2"}
    assert [t.id for t in fresh.orphaned({"t1"})] == ["t2"]
    for turn in fresh.orphaned(set()):
        fresh.end(turn.id, "lost", failure="restarted", last_n=0)
    assert fresh.orphaned(set()) == []
    assert fresh.get("t1").state == "lost"


def test_tools_are_recorded_call_by_call(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    ledger.tool("t1", "a", "search", "started")
    ledger.tool("t1", "b", "search", "started")
    ledger.tool("t1", "a", "search", "done")
    assert ledger.get("t1").tools == (("a", "search", "done"), ("b", "search", "started"))


def test_a_tool_without_an_id_is_keyed_by_index_and_ended_oldest_first(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    ledger.tool("t1", None, "web", "started")
    ledger.tool("t1", None, "file", "started")
    ledger.tool("t1", None, "web", "started")
    ledger.tool("t1", None, "web", "failed")
    ledger.tool("t1", None, "web", "done")
    assert ledger.get("t1").tools == (("0", "web", "failed"), ("1", "file", "started"), ("2", "web", "done"))


def test_the_hook_read_sees_a_running_guest_turn_and_not_an_ended_one(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t1", "g1", "sess1", "rei")
    seen = ledger_module.guest_turn_for_session(tmp_path, "sess1", clock=clock)
    assert seen is not None and seen.id == "t1" and seen.guest_id == "g1"
    assert ledger_module.guest_turn_for_session(tmp_path, "other", clock=clock) is None
    ledger.end("t1", "done", text="x", last_n=1)
    clock.now += 2.5
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1", clock=clock) is None


def test_the_hook_read_is_cached_for_two_seconds(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t1", "g1", "sess1", "rei")
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1", clock=clock).id == "t1"
    ledger.end("t1", "done", text="x", last_n=1)
    clock.now += 1.9
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1", clock=clock).id == "t1"  # cached
    clock.now += 0.2
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1", clock=clock) is None


def test_the_hook_read_never_creates_the_database(tmp_path, clock):
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1", clock=clock) is None
    assert not (tmp_path / lane.DIRECTORY).exists()


def test_the_hook_read_of_a_profile_home_reads_the_root_ledger(tmp_path, clock):
    Ledger(tmp_path, clock=clock).begin("t1", "g1", "sess1", "rei")
    home = tmp_path / "profiles" / "rei"
    home.mkdir(parents=True)
    assert ledger_module.guest_turn_for_session(home, "sess1", clock=clock).id == "t1"


def test_chats(ledger):
    ledger.add_chat(Chat("c1", "rei", "g1", "private", 1))
    ledger.add_chat(Chat("c2", "rei", "g1", "shared", 2))
    ledger.add_chat(Chat("c3", "rei", "owner", "shared", 3))
    assert ledger.chat("c1").mode == "private"
    assert ledger.chat("nope") is None
    assert [c.id for c in ledger.chats_of("g1")] == ["c1", "c2"]
    assert ledger.private_chat_ids() == frozenset({"c1"})


def test_replies_are_remembered_per_guest(ledger):
    ledger.remember_reply("A", "r1", {"ok": "a"})
    assert ledger.reply("A", "r1") == {"ok": "a"}
    assert ledger.reply("B", "r1") is None
    ledger.remember_reply("B", "r1", {"ok": "b"})
    assert ledger.reply("A", "r1") == {"ok": "a"} and ledger.reply("B", "r1") == {"ok": "b"}


def test_usage_counts_turns_and_tokens_by_day(tmp_path, clock):
    clock.now = datetime(2026, 12, 10, 12, 0).timestamp()
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("old", "g1", "c", "rei")
    ledger.end("old", "done", usage={"input_tokens": 100, "output_tokens": 10}, last_n=1)
    clock.now = datetime(2026, 12, 18, 9, 0).timestamp()
    ledger.begin("a", "g1", "c", "rei")
    ledger.end("a", "done", usage={"input_tokens": 5, "output_tokens": 7}, last_n=1)
    ledger.begin("b", "g1", "c", "rei")
    ledger.end("b", "done", usage={"prompt_tokens": 2, "completion_tokens": 3}, last_n=1)
    ledger.begin("c", "g1", "c", "rei")  # still running: counts as a turn, no tokens
    ledger.begin("x", "g2", "c", "rei")
    assert ledger.usage_today("g1") == {"turns": 3, "input_tokens": 7, "output_tokens": 10}
    assert ledger.usage_month("g1") == {"turns": 4, "input_tokens": 107, "output_tokens": 20}
    assert ledger.usage_today("nobody") == {"turns": 0, "input_tokens": 0, "output_tokens": 0}


def test_ended_turns_and_old_replies_are_pruned_on_open(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t1", "g1", "c", "rei")
    ledger.tool("t1", "a", "web", "started")
    ledger.end("t1", "done", text="x", last_n=1)
    ledger.begin("t2", "g1", "c", "rei")
    ledger.remember_reply("g1", "r1", {"a": 1})
    clock.now += 8 * 86400
    ledger = Ledger(tmp_path, clock=clock)
    assert ledger.reply("g1", "r1") is None
    assert ledger.get("t1") is not None
    clock.now += 23 * 86400
    ledger = Ledger(tmp_path, clock=clock)
    assert ledger.get("t1") is None
    assert ledger.get("t2") is not None  # still running: never pruned


def test_forget_guest(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    ledger.begin("t2", "g2", "c2", "rei")
    ledger.add_chat(Chat("c1", "rei", "g1", "private", 1))
    ledger.remember_reply("g1", "r", {})
    ledger.forget_guest("g1", chats=False)
    assert ledger.get("t1") is None and ledger.get("t2") is not None
    assert ledger.chat("c1") is not None and ledger.reply("g1", "r") is None
    ledger.forget_guest("g1", chats=True)
    assert ledger.chat("c1") is None


def test_user_version_is_set(ledger):
    import sqlite3
    with sqlite3.connect(ledger.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == ledger_module.SCHEMA_VERSION
