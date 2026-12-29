"""A context engine's kept messages are stored once (carried_rows, Eric 2026-12-26).

Runs Hermes' own compaction commit on a real store, with an engine's answer that marks no row as kept, as
LCM-X's doesn't, several times over: what the chat shows stays the same, in the same order, and the archive
holds each message once.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import types
from typing import Any

import pytest

from conftest import ROOT

SID = "chat"
SUMMARY = "[Recent Summary (d0, node 1)]"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("conduit_carried_rows", ROOT / "carried_rows.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db(tmp_path):
    try:
        import persistence_assembly as assembly
        from persistence.conversation.messages import NewMessage
        from persistence.conversation.sessions import NewSession
    except ImportError:
        pytest.skip("a release before Hermes' storage interface")
    handle = assembly.open_persistence(assembly.profile_scope(home=tmp_path))
    handle.sessions.create(NewSession(session_id=SID, source="cli"))
    handle.messages.append_batch(SID, [NewMessage.from_live(row) for row in (
        {"role": "user", "content": "ask 0"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "content": "tool said", "tool_call_id": "call_1", "tool_name": "terminal"},
        *({"role": "user" if n % 2 else "assistant", "content": f"line {n}"} for n in range(12)))])
    yield handle
    handle.close()


def _held(handle: Any) -> list[dict]:
    from persistence.conversation.messages import ConversationRequest

    return [row.as_openai_message() for row in handle.messages.read_conversation(
        SID, ConversationRequest(include_row_ids=True))]


def _compact(handle: Any, change: Any = None, drop: Any = None, tail: int = 0) -> None:
    """One pass, as Hermes commits it: the engine drops a message, the oldest unless *drop* names another, and
    returns the rest behind its summary."""
    from agent import conversation_compression_archive as archive

    held = _held(handle)
    # LCM-X returns some rows without the store's own marks (_row_id), so the uid alone has to do.
    kept = [{key: value for key, value in row.items() if not key.startswith("_")}
            for row in held if row["content"] != SUMMARY]
    kept = kept[1:] if drop is None else [row for row in kept if row["content"] != drop]
    if change is not None:
        change(kept)
    covered, unresolved = archive.held_archive_coverage(held)
    archive.commit_compaction(None, handle, SID, [{"role": "user", "content": SUMMARY}, *kept], tail_count=tail,
                              carried_messages=None, covered_ids=covered, unresolved_held=unresolved)


def _shown(handle: Any) -> list[Any]:
    """What the chat shows: Hermes' own page over the live rows and the archive."""
    from persistence.conversation.messages import TranscriptRead, TranscriptView

    page = handle.messages.read_transcript(SID, TranscriptRead(view=TranscriptView.DISPLAY, limit=500, latest=True))
    return [row.as_wire_row()["content"] for row in page if row.as_wire_row()["content"] != SUMMARY]


def _archived(home: Any, content: str) -> int:
    """How many archived copies the chat's history has of a message."""
    connection = sqlite3.connect(home / "state.db")
    try:
        return connection.execute("SELECT count(*) FROM messages WHERE session_id = ? AND content = ? "
                                  "AND active = 0 AND compacted = 1", (SID, content)).fetchone()[0]
    finally:
        connection.close()


def test_a_kept_message_is_not_archived_again(db, tmp_path) -> None:
    module = _load()
    before = _shown(db)
    assert len(before) == 15
    assert module.install()
    try:
        for _ in range(3):
            _compact(db)
    finally:
        module.uninstall()
    assert _shown(db) == before
    # In the archive once, whether every pass kept it or one summarized it.
    assert _archived(tmp_path, "line 11") == 1
    assert _archived(tmp_path, "ask 0") == 1
    assert [row["content"] for row in _held(db)] == [SUMMARY, *(f"line {n}" for n in range(12))]


def test_a_message_dropped_from_the_middle_keeps_its_place(db, tmp_path) -> None:
    """LCM-X keeps the user's older ask and drops what came after it: the chat still reads in its order."""
    module = _load()
    before = _shown(db)
    assert module.install()
    try:
        _compact(db, drop="line 3")
        _compact(db, drop="line 7")
    finally:
        module.uninstall()
    assert _shown(db) == before
    assert _archived(tmp_path, "line 11") == 1


def test_a_tail_hermes_counts_and_the_rows_before_it(db, tmp_path) -> None:
    """``/compress here N`` counts the messages it protects behind what the engine kept."""
    module = _load()
    before = _shown(db)
    assert module.install()
    try:
        for _ in range(3):
            _compact(db, tail=2)
    finally:
        module.uninstall()
    assert _shown(db) == before
    assert (_archived(tmp_path, "line 5"), _archived(tmp_path, "line 11")) == (1, 0)


def test_a_message_the_engine_changed_keeps_its_archived_copy(db, tmp_path) -> None:
    module = _load()

    def shorten(kept: list[dict]) -> None:
        next(row for row in kept if row["content"] == "line 5")["content"] = "line 5, cut"

    assert module.install()
    try:
        _compact(db)
        _compact(db, shorten)
    finally:
        module.uninstall()
    assert _archived(tmp_path, "line 5") == 2
    assert _archived(tmp_path, "line 6") == 1


def _compress(handle: Any, home: Any) -> None:
    """A chat's own /compress: its answer is published inside the receipt's transaction."""
    from persistence.sqlite.authority import _mutation_publish as publish

    kept = [row.as_openai_message() for row in handle.messages.read_conversation(SID)]
    kept = [row for row in kept if row["content"] != SUMMARY][1:]
    connection = sqlite3.connect(home / "state.db", isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        publish.compress_in_transaction(types.SimpleNamespace(), connection, SID, {}, {
            "in_place": True, "messages": [{"role": "user", "content": SUMMARY}, *kept]})
        connection.execute("COMMIT")
    finally:
        connection.close()


def test_a_chats_own_compress_archives_what_it_keeps_once(db, tmp_path, monkeypatch) -> None:
    from persistence.sqlite.authority import _mutation_publish as publish

    # The receipt's own checks (no turn, the right generation) aren't what this is about.
    monkeypatch.setattr(publish, "validate_prepared", lambda *a: {"target": SID, "receipt": {"policy": {}}})
    module = _load()
    before = _shown(db)
    assert module.install()
    try:
        for _ in range(3):
            _compress(db, tmp_path)
    finally:
        module.uninstall()
    assert _shown(db) == before
    assert _archived(tmp_path, "line 11") == 1
    assert _archived(tmp_path, "ask 0") == 1
    assert [row["content"] for row in _held(db)] == [SUMMARY, *(f"line {n}" for n in range(12))]


def test_hermes_stores_what_an_engine_keeps_once(db, tmp_path, known_failure: Any) -> None:
    """When this passes, Hermes tells kept rows by itself and the guard can go."""
    for _ in range(3):
        _compact(db)
    copies = _archived(tmp_path, "line 11")
    known_failure(copies <= 1, "kept rows archived again", f"{copies} archived copies after 3 compactions")


@pytest.mark.parametrize("how", ["compaction", "/compress"])
def test_a_joined_row_is_stored_with_the_words_it_draws(db, tmp_path, monkeypatch, how: str) -> None:
    """Hermes joins a hidden update and the user's next message before a turn, and an engine that changed nothing it was
    given was not looked at, so the row was stored as all the user's own, for good (notifier#2113)."""
    import json

    from persistence.conversation.messages import NewMessage
    from session_rules import turns

    update, mine = "[Conduit update: W7 finished]", "Ship it"
    db.messages.append_batch(SID, [NewMessage.from_live({"role": "assistant", "content": "ready"}), NewMessage.from_live(
        {"role": "user", "content": update, "display_kind": "hidden"}), NewMessage.from_live({"role": "user", "content": mine})])
    module = _load()
    assert module.install()
    try:
        for turn in range(3):
            # As the gateway rebuilds the history: no display fields (gateway.run._build_replay_entry).
            held, _ = turns._merge_consecutive_users([{key: value for key, value in row.items() if not key.startswith("display_")}
                                                      for row in _held(db)])
            joined = next(row for row in held if row["content"] == f"{update}\n\n{mine}")
            assert joined[turns.ABSORBED_MESSAGE_UIDS]
            if how == "compaction":
                module._installed[0][1].commit_compaction(None, db, SID, held)
            else:
                from persistence.sqlite.authority import _mutation_publish as publish

                monkeypatch.setattr(publish, "validate_prepared", lambda *a: {"target": SID, "receipt": {"policy": {}}})
                connection = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN IMMEDIATE")
                publish.compress_in_transaction(types.SimpleNamespace(), connection, SID, {}, {"in_place": True, "messages": held})
                connection.execute("COMMIT")
                connection.close()
            with sqlite3.connect(tmp_path / "state.db") as conn:
                stored = conn.execute("SELECT display_kind, display_metadata FROM messages WHERE session_id = ? AND active = 1 "
                                      "AND content = ?", (SID, f"{update}\n\n{mine}")).fetchall()
            conn.close()
            assert len(stored) == 1 and stored[0][0] is None, stored
            assert json.loads(stored[0][1])["withheld_prompt"] == mine, turn
    finally:
        module.uninstall()
