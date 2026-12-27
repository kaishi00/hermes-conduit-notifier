"""What a context engine keeps through a compaction is named as kept, so Hermes stores it once (carried_rows).

upstream/test_carried_rows.py checks what Hermes' own commit then does with it.
"""
import importlib.util
import sqlite3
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
def store(tmp_path):
    """The chat's store: u1 and u2 live, each with a copy in the archive."""
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute("CREATE TABLE messages (session_id, message_uid, display_identity, active, compacted)")
        conn.executemany("INSERT INTO messages VALUES (?,?,?,?,?)", [
            ("chat", uid, uid, *state) for uid in ("u1", "u2") for state in ((0, 1), (0, 1), (1, 0))])
    conn.close()
    return types.SimpleNamespace(scope=types.SimpleNamespace(profile_dir=tmp_path))


def _mark(store, sql):
    with sqlite3.connect(store.scope.profile_dir / "state.db") as conn:
        conn.execute(sql)
    conn.close()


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


def test_the_rows_an_engine_kept_are_named(guard, archive, store):
    rows = [SUMMARY, *KEPT]
    assert archive.commit_compaction("db", store, "chat", rows, tail_count=0, carried_messages=None, watermark=7) == "committed"
    assert archive.seen == [("db", store, "chat", rows, {"tail_count": 0, "carried_messages": KEPT, "watermark": 7})]


@pytest.mark.parametrize("change", [
    "DELETE FROM messages WHERE message_uid = 'u1' AND active = 0",  # its first compaction
    "UPDATE messages SET compacted = 0 WHERE message_uid = 'u1' AND active = 0",  # set aside or taken back
    "UPDATE messages SET display_identity = 'edited' WHERE message_uid = 'u1' AND active = 0",  # another version
    "UPDATE messages SET session_id = 'other' WHERE message_uid = 'u1' AND active = 0",
])
def test_a_row_with_no_copy_in_the_archive_goes_there(guard, archive, store, change):
    _mark(store, change)
    archive.commit_compaction("db", store, "chat", [SUMMARY, *KEPT])
    assert archive.seen[0][4]["carried_messages"] == [KEPT[1]]


def test_a_store_that_cant_be_read_leaves_the_commit_to_hermes(guard, archive, store):
    (store.scope.profile_dir / "state.db").unlink()
    archive.commit_compaction("db", store, "chat", KEPT)
    archive.commit_compaction("db", None, "chat", KEPT)
    assert [seen[4] for seen in archive.seen] == [{}, {}]


def test_the_tail_hermes_counts_is_left_to_it(guard, archive, store):
    archive.commit_compaction("db", store, "chat", [SUMMARY, *KEPT], tail_count=2, carried_messages=None)
    archive.commit_compaction("db", store, "chat", KEPT, tail_count=3)  # one row of it stands for two
    archive.commit_compaction("db", store, "chat", [SUMMARY, *KEPT], tail_count=1, carried_messages=None)
    assert [seen[4].get("carried_messages") for seen in archive.seen] == [None, None, [KEPT[0]]]


def test_rows_already_named_stay_and_none_is_named_twice(guard, archive, store):
    named = [dict(KEPT[0])]
    archive.commit_compaction("db", store, "chat", [SUMMARY, *KEPT], carried_messages=named)
    assert archive.seen[0][4]["carried_messages"] == [named[0], KEPT[1]]
    assert named == [KEPT[0]]  # the caller's own list isn't added to


@pytest.mark.parametrize("rows", [[SUMMARY], [], [{"role": "user", "content": "x", "message_uid": ""}], "odd", ["odd"]])
def test_an_answer_with_no_stored_row_changes_nothing(guard, archive, rows, store):
    archive.commit_compaction("db", store, "chat", rows, tail_count=0)
    assert archive.seen[0][3:] == (rows, {"tail_count": 0})


def test_a_refused_commit_is_still_refused(archive, store):
    def refuse(*args, **kwargs):
        raise ValueError("the chat moved on")

    archive.commit_compaction = refuse
    module = _load()
    assert module.install()
    try:
        with pytest.raises(ValueError, match="moved on"):
            archive.commit_compaction("db", store, "chat", KEPT)
    finally:
        module.uninstall()


def test_a_second_load_takes_over_and_unloading_gives_hermes_its_own_back(archive, store):
    first, second = _load(), _load()
    assert first.install() and first.install()
    assert second.install()
    assert archive.commit_compaction.__wrapped__ is archive.own  # one guard deep, not two
    first.uninstall()
    archive.commit_compaction("db", store, "chat", KEPT)
    assert archive.seen[0][4]["carried_messages"] == KEPT
    second.uninstall()
    assert archive.commit_compaction is archive.own


def test_a_hermes_without_the_commit_is_left_as_it_is(archive):
    del archive.commit_compaction
    module = _load()
    assert not module.install()
    module.uninstall()
    assert not hasattr(archive, "commit_compaction")


@pytest.fixture
def publishing(monkeypatch):
    """A stand-in for the module a chat's own /compress commits through."""
    module = types.ModuleType("persistence.sqlite.workers._compression")
    module.seen = []

    def archive_on_connection(holder, conn, session_id, compacted_messages, *args, **options):
        module.seen.append((session_id, compacted_messages, args, options))
        return 3

    module.archive_on_connection = module.own = archive_on_connection
    for name in ("persistence", "persistence.sqlite", "persistence.sqlite.workers"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delitem(sys.modules, "conduit_push_carried_rows_publish_guards", raising=False)
    return module


def test_a_chats_own_compress_names_them_on_its_transaction(publishing, guard, store):
    rows = [SUMMARY, *KEPT]
    with sqlite3.connect(store.scope.profile_dir / "state.db") as conn:
        assert publishing.archive_on_connection(None, conn, "chat", rows) == 3
        # A worker's compaction named its rows where it began, or found none to name.
        publishing.archive_on_connection(None, conn, "chat", rows, carried_messages=[])
    conn.close()
    publishing.archive_on_connection(None, None, "chat", rows)  # no transaction to ask: Hermes' own way
    assert [seen[3] for seen in publishing.seen] == [{"carried_messages": KEPT}, {"carried_messages": []}, {}]
    guard.uninstall()
    assert publishing.archive_on_connection is publishing.own


def test_one_commit_is_guarded_without_the_other(publishing, archive):
    del archive.commit_compaction
    module = _load()
    assert module.install()
    module.uninstall()
    assert publishing.archive_on_connection is publishing.own
