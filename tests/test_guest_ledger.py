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


def test_begin_twice_returns_the_same_turn(ledger):
    first, created = ledger.begin("t1", "g1", "chat1", "rei")
    ledger.waiting("t1")
    again, created_again = ledger.begin("t1", "g1", "chat1", "rei")
    assert created is True and first.state == "running"
    assert created_again is False and again.id == "t1"
    assert again.state == "waiting"


def test_the_file_is_owner_only(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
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
    seen = ledger_module.guest_turn_for_session(tmp_path, "sess1")
    assert seen is not None and seen.id == "t1" and seen.guest_id == "g1"
    assert ledger_module.guest_turn_for_session(tmp_path, "other") is None
    ledger.end("t1", "done", text="x", last_n=1)
    clock.now += 2.5
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1") is None


def test_the_hook_read_is_never_cached(tmp_path, clock):
    # Every caller reads fresh: a guest's turn that just ended never holds the owner's next one.
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t1", "g1", "sess1", "rei")
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1").id == "t1"
    ledger.end("t1", "done", text="x", last_n=1)
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1") is None
    assert not hasattr(ledger_module, "_hook_cache") and not hasattr(ledger_module, "HOOK_CACHE_S")


def test_a_none_read_is_never_cached(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1") is None
    ledger.begin("t1", "g1", "sess1", "rei")  # no clock advance
    seen = ledger_module.guest_turn_for_session(tmp_path, "sess1")
    assert seen is not None and seen.id == "t1"


def test_a_missing_file_reads_as_no_guest_turn(tmp_path, clock):
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1") is None


def test_the_hook_read_of_a_corrupt_database_raises(tmp_path, clock):
    path = tmp_path / lane.DIRECTORY / "turns.db"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is not a sqlite database" * 100)
    with pytest.raises(ledger_module.LedgerReadError):
        ledger_module.guest_turn_for_session(tmp_path, "sess1")
    with pytest.raises(ledger_module.LedgerReadError):  # an error is not cached
        ledger_module.guest_turn_for_session(tmp_path, "sess1")


def test_the_hook_read_of_a_locked_database_raises_within_a_couple_of_seconds(tmp_path, clock):
    import sqlite3
    import time

    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t1", "g1", "sess1", "rei")
    holder = sqlite3.connect(ledger.path, isolation_level=None)
    holder.execute("PRAGMA journal_mode=DELETE")  # in WAL an exclusive writer doesn't block readers
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        with pytest.raises(ledger_module.LedgerReadError):
            ledger_module.guest_turn_for_session(tmp_path, "sess1")
        assert time.monotonic() - started < 3
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_ledger_reads_of_a_corrupt_database_raise(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    ledger.path.write_bytes(b"this is not a sqlite database" * 100)
    with pytest.raises(ledger_module.LedgerReadError):
        ledger.get("t1")
    with pytest.raises(ledger_module.LedgerReadError):
        ledger.reply("g1", "r1")
    with pytest.raises(ledger_module.LedgerReadError):
        ledger.batches_after("t1", 0)


def test_ledger_reads_of_a_missing_file_are_empty(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    assert not ledger.path.exists()
    assert ledger.get("t1") is None
    assert ledger.reply("g1", "r1") is None


def test_ledger_root_uses_hermes_answer_when_it_has_one(tmp_path, monkeypatch):
    seen = {}

    def fake(home=None):
        seen["home"] = home
        return tmp_path / "the-root"

    monkeypatch.setattr(sys.modules["hermes_constants"], "get_default_hermes_root", fake, raising=False)
    home = tmp_path / "somewhere" / "rei"
    assert ledger_module.ledger_root(home) == tmp_path / "the-root"
    assert seen["home"] == home


def test_ledger_root_falls_back_to_the_profiles_suffix(tmp_path, monkeypatch):
    monkeypatch.delattr(sys.modules["hermes_constants"], "get_default_hermes_root", raising=False)
    assert ledger_module.ledger_root(tmp_path / "profiles" / "rei") == tmp_path
    assert ledger_module.ledger_root(tmp_path) == tmp_path

    def old(): return tmp_path  # an older Hermes: no home keyword
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_default_hermes_root", old, raising=False)
    assert ledger_module.ledger_root(tmp_path / "profiles" / "rei") == tmp_path


def test_a_run_twice_tool_survives_a_restart_as_done_then_started(tmp_path, clock):
    first = Ledger(tmp_path, clock=clock)
    first.begin("t1", "g1", "c1", "rei")
    first.tool("t1", "a", "web", "started")
    first.tool("t1", "a", "web", "done")
    first.tool("t1", "b", "web", "started")
    first.begin("t2", "g1", "c2", "rei")
    first.tool("t2", None, "web", "started")
    first.tool("t2", None, "web", "done")
    first.tool("t2", None, "web", "started")
    fresh = Ledger(tmp_path, clock=clock)
    tools = {t.id: t.tools for t in fresh.orphaned(set())}
    assert [s for _, _, s in tools["t1"]] == ["done", "started"]
    assert [s for _, _, s in tools["t2"]] == ["done", "started"]


def test_two_overlapping_id_less_calls_of_one_tool_stay_two_records(tmp_path, clock):
    first = Ledger(tmp_path, clock=clock)
    first.begin("t1", "g1", "c1", "rei")
    first.tool("t1", None, "web", "started")
    first.tool("t1", None, "web", "started")
    fresh = Ledger(tmp_path, clock=clock)
    tools = fresh.orphaned(set())[0].tools
    assert [(n, s) for _, n, s in tools] == [("web", "started"), ("web", "started")]


def test_a_call_started_without_an_id_and_ended_with_one_closes_that_record(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    ledger.tool("t1", None, "web", "started")
    ledger.tool("t1", "x1", "web", "done")
    assert ledger.get("t1").tools == (("0", "web", "done"),)


def test_the_hook_read_never_creates_the_database(tmp_path, clock):
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1") is None
    assert not (tmp_path / lane.DIRECTORY).exists()


def test_the_hook_read_of_a_profile_home_reads_the_root_ledger(tmp_path, clock):
    Ledger(tmp_path, clock=clock).begin("t1", "g1", "sess1", "rei")
    home = tmp_path / "profiles" / "rei"
    home.mkdir(parents=True)
    assert ledger_module.guest_turn_for_session(home, "sess1").id == "t1"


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
    ledger.add_chat(Chat("c3", "rei", "g1", "shared", 1))
    ledger.forget_guest("g1", chats=True)
    assert ledger.chat("c1") is None
    assert ledger.shared_chats() == [Chat("c3", "rei", "g1", "shared", 1)]  # still in Hermes, still theirs


def test_user_version_is_set(ledger):
    import sqlite3
    ledger.begin("t1", "g1", "c1", "rei")
    with sqlite3.connect(ledger.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == ledger_module.SCHEMA_VERSION


def test_end_only_ends_a_running_or_waiting_turn(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    ledger.batch("t1", 0, "guest.stream", {"n": 0})
    assert ledger.end("t1", "lost", last_n=1) is True
    ledger.batch("t1", 1, "guest.stream", {"n": 1})  # a worker that didn't know yet
    assert ledger.end("t1", "done", text="late", last_n=4) is False
    turn = ledger.get("t1")
    assert (turn.state, turn.text, turn.last_n) == ("lost", None, 1)
    assert ledger.end("missing", "done", last_n=0) is False


def test_begin_keeps_the_prompt_digest(ledger):
    turn, _ = ledger.begin("t1", "g1", "c1", "rei", prompt_sha="ab" * 32)
    assert turn.prompt_sha == "ab" * 32
    assert ledger.get("t1").prompt_sha == "ab" * 32
    assert ledger.begin("t2", "g1", "c2", "rei")[0].prompt_sha is None


def test_a_version_1_ledger_gains_the_prompt_digest(tmp_path, clock):
    import sqlite3
    path = tmp_path / lane.DIRECTORY / ledger_module.FILE_NAME
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        for statement in ledger_module._SCHEMA_V1.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("INSERT INTO turns (id, guest_id, chat_id, profile, state, started_at) "
                           "VALUES ('old', 'g1', 'c1', 'rei', 'running', 1)")
        connection.execute("PRAGMA user_version=1")
    ledger = Ledger(tmp_path, clock=clock)
    assert ledger.get("old").prompt_sha is None
    assert ledger.begin("t1", "g1", "c2", "rei", prompt_sha="cd" * 32)[0].prompt_sha == "cd" * 32


def test_a_batch_is_kept_only_for_a_running_or_waiting_turn(ledger):
    assert ledger.batch("missing", 0, "guest.stream", {"n": 0}) is False
    ledger.begin("t1", "g1", "c1", "rei")
    assert ledger.batch("t1", 0, "guest.stream", {"n": 0}) is True
    ledger.waiting("t1")
    assert ledger.batch("t1", 1, "guest.prompt", {"n": 1}) is True
    ledger.end("t1", "lost", last_n=2)
    assert ledger.batch("t1", 2, "guest.stream", {"n": 2}) is False
    assert ledger.batches_after("t1", -1) == []


def test_end_lost_takes_the_n_after_the_last_kept_batch(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    ledger.begin("t2", "g1", "c2", "rei")
    for n in (0, 1, 2):
        ledger.batch("t1", n, "guest.stream", {"n": n})
    assert ledger.end_lost("t1") is True and ledger.end_lost("t2") is True
    assert (ledger.get("t1").state, ledger.get("t1").last_n) == ("lost", 3)
    assert (ledger.get("t2").state, ledger.get("t2").last_n) == ("lost", 0)
    assert ledger.batches_after("t1", -1) == []
    assert ledger.end_lost("t1") is False and ledger.end_lost("missing") is False
    assert ledger.get("t1").last_n == 3


def test_a_turn_is_retried_once(ledger):
    ledger.begin("turn-0001", "g1", "c1", "laifu")
    ledger.end_lost("turn-0001")
    first, made = ledger.begin("turn-0002", "g1", "c1", "laifu", retry_of="turn-0001")
    assert made and first.retry_of == "turn-0001"
    with pytest.raises(ledger_module.AlreadyRetried):
        ledger.begin("turn-0003", "g1", "c1", "laifu", retry_of="turn-0001")
    assert ledger.get("turn-0003") is None
    again, made = ledger.begin("turn-0002", "g1", "c1", "laifu", retry_of="turn-0001")  # its redelivery
    assert not made and again == first
    ledger.end_lost("turn-0002")
    assert ledger.begin("turn-0004", "g1", "c1", "laifu", retry_of="turn-0002")[1]  # a retry of the retry


def test_always_allow_is_kept_per_guest_per_bot(ledger):
    ledger.allow("g1", "rei", "recursive delete")
    ledger.allow("g1", "rei", "recursive delete")  # once
    ledger.allow("g1", "kumo", "pipe to shell")
    assert [row["pattern"] for row in ledger.allowed("g1", "rei")] == ["recursive delete"]
    assert ledger.allowed("g2", "rei") == [] and ledger.allowed("g1", "other") == []
    assert ledger.is_allowed("g1", "rei", ["recursive delete"])
    assert not ledger.is_allowed("g1", "rei", ["recursive delete", "pipe to shell"])
    assert not ledger.is_allowed("g1", "rei", [])
    assert not ledger.is_allowed("g2", "rei", ["recursive delete"])
    ledger.disallow("g1", "rei", "recursive delete")
    assert ledger.allowed("g1", "rei") == []
    assert [row["pattern"] for row in ledger.allowed("g1", "kumo")] == ["pipe to shell"]


def test_forget_guest_drops_their_always_allows(ledger):
    ledger.allow("g1", "rei", "recursive delete")
    ledger.allow("g2", "rei", "recursive delete")
    ledger.forget_guest("g1", chats=False)
    assert ledger.allowed("g1", "rei") == [] and len(ledger.allowed("g2", "rei")) == 1


def test_a_prompt_is_open_until_answered_or_the_turn_ends(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    ledger.open_prompt("t1", "p1", "approval", ["recursive delete"], ["once", "always", "deny"])
    ledger.waiting("t1")
    assert ledger.prompt("t1", "p1") == {"prompt": "p1", "kind": "approval", "patterns": ["recursive delete"],
                                         "choices": ["once", "always", "deny"]}
    assert ledger.open_prompts("t1") == ["p1"]
    assert ledger.prompt("t1", "p2") is None
    assert ledger.close_prompt("t1", "p1") is True
    assert ledger.close_prompt("t1", "p1") is False  # one answer per prompt
    assert ledger.prompt("t1", "p1") is None and ledger.open_prompts("t1") == []
    ledger.reopen_prompt("t1", "p1")
    assert ledger.open_prompts("t1") == ["p1"]
    ledger.end("t1", "failed", failure="stopped", last_n=2)
    assert ledger.prompt("t1", "p1") is None and ledger.open_prompts("t1") == []


def test_only_the_run_that_asked_can_claim_a_prompt_and_only_while_live(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    ledger.set_run("t1", "run_1")
    ledger.open_prompt("t1", "p1", "approval", ["recursive delete"], ["once", "deny"])
    ledger.waiting("t1")
    assert ledger.close_prompt("t1", "p1", run_id="run_2") is False
    assert ledger.open_prompts("t1") == ["p1"]  # the wrong run took nothing
    assert ledger.close_prompt("t1", "p1", run_id="run_1") is True
    ledger.reopen_prompt("t1", "p1")
    ledger.end("t1", "failed", failure="stopped", last_n=2)
    assert ledger.close_prompt("t1", "p1", run_id="run_1") is False


def test_a_turn_is_found_by_every_session_it_ran_under(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t1", "g1", "sess1", "rei")
    ledger.set_run("t1", "run_1")
    ledger.add_session("t1", "sess1-child")
    ledger.add_session("t1", "sess1-child")  # once
    for session in ("sess1", "sess1-child", "run_1"):
        assert ledger.active_guest_turn(session).id == "t1"
        assert ledger_module.guest_turn_for_session(tmp_path, session).id == "t1"
    ledger.end("t1", "done", text="x", last_n=1)
    clock.now += 2.5
    assert ledger_module.guest_turn_for_session(tmp_path, "sess1-child") is None
    assert ledger.active_guest_turn("sess1-child") is None


def test_a_version_2_ledger_is_read_fail_closed_until_migrated(tmp_path, clock):
    import sqlite3
    path = tmp_path / lane.DIRECTORY / ledger_module.FILE_NAME
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        for statement in ledger_module._SCHEMA_V1.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("ALTER TABLE turns ADD COLUMN prompt_sha TEXT")
        connection.execute("INSERT INTO turns (id, guest_id, chat_id, profile, state, started_at) "
                           "VALUES ('old', 'g1', 'c1', 'rei', 'running', 1)")
        connection.execute("PRAGMA user_version=2")
    with pytest.raises(ledger_module.LedgerReadError):  # never "no guest turn"
        ledger_module.guest_turn_for_session(tmp_path, "c1")
    ledger = Ledger(tmp_path, clock=clock)  # the dashboard's open migrates it
    assert ledger_module.guest_turn_for_session(tmp_path, "c1").id == "old"
    ledger.allow("g1", "rei", "x")
    assert len(ledger.allowed("g1", "rei")) == 1
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == ledger_module.SCHEMA_VERSION == 8


def _indexes(path):
    import sqlite3
    with sqlite3.connect(path) as connection:
        return {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='turns'")}


def test_a_version_3_ledger_gains_the_retry_index(tmp_path, clock):
    import sqlite3
    path = tmp_path / lane.DIRECTORY / ledger_module.FILE_NAME
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        for statement in (ledger_module._SCHEMA_V1 + ";" + ledger_module._SCHEMA_V3).split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("ALTER TABLE turns ADD COLUMN prompt_sha TEXT")
        connection.execute("INSERT INTO turns (id, guest_id, chat_id, profile, state, started_at) "
                           "VALUES ('old', 'g1', 'c1', 'rei', 'failed', 1)")
        connection.execute("PRAGMA user_version=3")
    assert "turns_retry" not in _indexes(path)
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t2", "g1", "c1", "rei", retry_of="old")  # the next write migrates it
    assert "turns_retry" in _indexes(path)
    with pytest.raises(ledger_module.AlreadyRetried):
        ledger.begin("t3", "g1", "c1", "rei", retry_of="old")
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == ledger_module.SCHEMA_VERSION
        plan = " ".join(str(row) for row in connection.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM turns WHERE retry_of=? LIMIT 1", ("old",)))
    assert "turns_retry" in plan


def test_a_new_ledger_has_the_retry_index(ledger):
    ledger.begin("t1", "g1", "c1", "rei")
    assert "turns_retry" in _indexes(ledger.path)


def test_a_ledger_on_an_empty_root_creates_no_file(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    assert not ledger.path.exists()
    assert ledger.get("t1") is None
    assert not ledger.path.exists()
    ledger.begin("t1", "g1", "c1", "laifu")  # the first turn makes it
    assert ledger.path.exists()


def test_a_version_4_ledger_gains_the_uploads_table(tmp_path, clock):
    import sqlite3
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t1", "g1", "c1", "rei")
    path = tmp_path / lane.DIRECTORY / ledger_module.FILE_NAME
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE uploads")
        connection.execute("DROP TABLE offers")
        connection.execute("PRAGMA user_version=4")
    again = Ledger(tmp_path, clock=clock)
    again.add_upload("20261219-" + "a" * 32, "g1", "cat.jpg", 3, "b" * 64)  # the next write migrates it
    assert again.upload("20261219-" + "a" * 32)["name"] == "cat.jpg"
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == ledger_module.SCHEMA_VERSION


def test_a_version_4_ledger_is_read_by_hooks_before_a_writer_migrates_it(tmp_path, clock):
    import sqlite3
    path = tmp_path / lane.DIRECTORY / ledger_module.FILE_NAME
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        for statement in (ledger_module._SCHEMA_V1 + ";" + ledger_module._SCHEMA_V3).split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("ALTER TABLE turns ADD COLUMN prompt_sha TEXT")
        connection.execute("CREATE INDEX turns_retry ON turns (retry_of)")
        connection.execute("INSERT INTO turns (id, guest_id, chat_id, profile, state, started_at) "
                           "VALUES ('old', 'g1', 'c1', 'rei', 'running', 1)")
        connection.execute("PRAGMA user_version=4")
    turn = ledger_module.guest_turn_for_session(tmp_path, "c1")
    assert turn is not None and turn.id == "old" and turn.extras == {}
    assert ledger_module.upload_for_hook(tmp_path, "20261219-" + "a" * 32) is None
    ledger = Ledger(tmp_path, clock=clock)
    ledger.allow("g1", "rei", "x")  # the next write migrates it
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == ledger_module.SCHEMA_VERSION == 8
    assert ledger_module.guest_turn_for_session(tmp_path, "c1").extras == {}


def test_a_version_6_hook_read_skips_the_table_info_pragma(tmp_path, clock, monkeypatch):
    ledger = Ledger(tmp_path, clock=clock)
    ledger.begin("t1", "g1", "c1", "rei")
    traced = []
    real = ledger_module._open_readonly

    def traced_open(*args, **kwargs):
        connection = real(*args, **kwargs)
        if connection is not None:
            connection.set_trace_callback(traced.append)
        return connection

    monkeypatch.setattr(ledger_module, "_open_readonly", traced_open)
    turn = ledger_module.guest_turn_for_session(tmp_path, "c1")
    assert turn is not None and turn.id == "t1"
    assert not any("table_info" in sql.lower() for sql in traced)


def test_offers_are_pruned_after_the_keep_window(tmp_path, clock):
    ledger = Ledger(tmp_path, clock=clock)
    offer = ledger.put_offer("g1", "/tmp/x.png", 3, 1, "x.png", "image/png", ino=1, dev=2)
    assert ledger.offer("g1", offer) is not None
    clock.now += ledger_module.KEEP_DAYS * ledger_module._DAY + 1
    again = Ledger(tmp_path, clock=clock)  # opening prunes
    assert again.offer("g1", offer) is None


def test_chats_reads_many_ids_in_one_query(ledger):
    for i in range(5):
        ledger.add_chat(ledger_module.Chat(f"c{i}", "rei", "owner", "shared", i))
    rows = ledger.chats(["c0", "c2", "c4", "missing"])
    assert sorted(rows) == ["c0", "c2", "c4"]
    assert rows["c2"].profile == "rei" and ledger.chats([]) == {}


def test_upload_failures_are_kept_and_cleared(ledger):
    folder = "20261219-" + "f" * 32
    ledger.fail_upload(folder, "g1", "bad_upload")
    assert ledger.upload_failure(folder)["code"] == "bad_upload"
    ledger.clear_upload_failure(folder, "g2")  # another guest's clear changes nothing
    assert ledger.upload_failure(folder)["guest"] == "g1"
    ledger.clear_upload_failure(folder, "g1")
    assert ledger.upload_failure(folder) is None
    ledger.fail_upload(folder, "g1", "bad_upload")
    ledger.forget_upload(folder)
    assert ledger.upload_failure(folder) is None
