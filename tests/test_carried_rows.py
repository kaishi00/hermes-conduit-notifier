"""What a context engine keeps through a compaction is named as kept, so Hermes stores it once (carried_rows).

upstream/test_carried_rows.py checks what Hermes' own commit then does with it.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SUMMARY = {"role": "user", "content": "[Recent Summary]"}
KEPT = [{"role": "user", "content": "ask", "message_uid": "u1"}, {"role": "assistant", "content": "ok", "message_uid": "u2"}]


def _load():
    spec = importlib.util.spec_from_file_location("conduit_push_carried_rows_test", ROOT / "carried_rows.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def archive(monkeypatch):
    """A stand-in for Hermes' archive module, whose commit notes what it was given."""
    module = types.ModuleType("agent.conversation_compression_archive")
    module.seen = []

    def commit_compaction(session_db, persistence, session_id, compacted_messages, **kwargs):
        module.seen.append((session_db, persistence, session_id, compacted_messages, kwargs))
        return "committed"

    module.commit_compaction = module.own = commit_compaction
    package = types.ModuleType("agent")
    package.conversation_compression_archive = module
    monkeypatch.setitem(sys.modules, "agent", package)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delitem(sys.modules, "conduit_push_carried_rows_guards", raising=False)
    return module


@pytest.fixture
def guard(archive):
    module = _load()
    assert module.install()
    yield module
    module.uninstall()


def test_the_rows_an_engine_kept_are_named(guard, archive):
    rows = [SUMMARY, *KEPT]
    assert archive.commit_compaction("db", "store", "chat", rows, tail_count=0, carried_messages=None, watermark=7) == "committed"
    assert archive.seen == [("db", "store", "chat", rows, {"tail_count": 0, "carried_messages": KEPT, "watermark": 7})]


def test_hermes_own_compressor_is_left_alone(guard, archive):
    archive.commit_compaction("db", "store", "chat", [SUMMARY, *KEPT], tail_count=2, carried_messages=None)
    assert archive.seen[0][4] == {"tail_count": 2, "carried_messages": None}


def test_rows_already_named_stay_and_none_is_named_twice(guard, archive):
    named = [dict(KEPT[0])]
    archive.commit_compaction("db", "store", "chat", [SUMMARY, *KEPT], carried_messages=named)
    assert archive.seen[0][4]["carried_messages"] == [named[0], KEPT[1]]
    assert named == [KEPT[0]]  # the caller's own list isn't added to


@pytest.mark.parametrize("rows", [[SUMMARY], [], [{"role": "user", "content": "x", "message_uid": ""}], "odd", ["odd"]])
def test_an_answer_with_no_stored_row_changes_nothing(guard, archive, rows):
    archive.commit_compaction("db", "store", "chat", rows, tail_count=0)
    assert archive.seen[0][3:] == (rows, {"tail_count": 0})


def test_a_refused_commit_is_still_refused(archive):
    def refuse(*args, **kwargs):
        raise ValueError("the chat moved on")

    archive.commit_compaction = refuse
    module = _load()
    assert module.install()
    try:
        with pytest.raises(ValueError, match="moved on"):
            archive.commit_compaction("db", "store", "chat", KEPT)
    finally:
        module.uninstall()


def test_a_second_load_takes_over_and_unloading_gives_hermes_its_own_back(archive):
    first, second = _load(), _load()
    assert first.install() and first.install()
    assert second.install()
    assert archive.commit_compaction.__wrapped__ is archive.own  # one guard deep, not two
    first.uninstall()
    archive.commit_compaction("db", "store", "chat", KEPT)
    assert archive.seen[0][4]["carried_messages"] == KEPT
    second.uninstall()
    assert archive.commit_compaction is archive.own


def test_a_hermes_without_the_commit_is_left_as_it_is(archive):
    del archive.commit_compaction
    module = _load()
    assert not module.install()
    module.uninstall()
    assert not hasattr(archive, "commit_compaction")
