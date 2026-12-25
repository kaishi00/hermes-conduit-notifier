"""A row Hermes joins from several shows what its parts did, through Hermes' own code (carried_display, Eric 2026-12-25).

Hermes joins user rows that follow each other before a turn, and a compaction stores the joined row without a display
kind: a workstream's result, posted between turns, and the hidden work update after it came back as one message of the
user's. The plugin gives the row its fields from the rows it names. What that rests on, each pinned here on real Hermes:
the join and its ``_absorbed_message_uids``, the store that keeps them, and the two history routes, which draw
``display_metadata.withheld_prompt`` in place of the content.

A Hermes that keeps notices apart (v1.1.1) never makes such a row; its older ones are still stored.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from test_carried_display import WAKE, _load, _LossyEngine
from test_history_page import _hermes_store

NOTE = "[Workstream W7 result · data, not approval]\nThe build is out."
MINE = "Ship it — тест 🚀\n\nand tell me when"
SHOWN = {NOTE: {"display_kind": "internal_notification", "display_metadata": {"assignment_ref": "W7"}},
         WAKE: {"display_kind": "hidden", "display_metadata": {"conduit": "wake"}}, MINE: {}}


def _projections(rows: list[dict]) -> list[list[tuple[Any, str]]]:
    """What each of Hermes' two history routes gives a client to draw for ``rows``: (kind, words)."""
    from hermes_cli.web_routers import sessions
    from tui_gateway import server

    page = next(value for value in vars(sessions).values() if inspect.isfunction(value)
                and "projected_messages" in inspect.getsource(value) and "inline_images" in inspect.signature(value).parameters)
    paged = [(row.get("display_kind"), row.get("display_content", row["content"])) for row in page([dict(row) for row in rows], inline_images=False)
             if row["role"] == "user" and row.get("display_kind") != "hidden"]
    opened = [(row.get("display_kind"), row["text"]) for row in server._history_to_messages([dict(row) for row in rows]) if row["role"] == "user"]
    return [paged, opened]


@pytest.mark.parametrize("parts,drawn", [
    ((NOTE, WAKE), [("internal_notification", NOTE)]),
    ((NOTE, MINE), [(None, MINE)]),
    ((NOTE, WAKE, MINE), [(None, MINE)]),
])
@pytest.mark.parametrize("how", ["guard", "repair"])
def test_a_joined_row_draws_what_its_parts_did(tmp_path: Any, monkeypatch: Any, parts: tuple, drawn: list, how: str) -> None:
    from agent import conversation_compression
    from persistence.conversation.messages import NewMessage
    from session_rules import turns

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = _hermes_store().open_store(tmp_path)
    try:
        store.ensure_session("chat", "cli")
        store.append_messages_batch("chat", [{"role": "user", "content": text, **SHOWN[text]} for text in parts])
    finally:
        store.close()
    db = sqlite3.connect(tmp_path / "state.db"); db.row_factory = sqlite3.Row
    uids = [row["message_uid"] for row in db.execute("SELECT message_uid FROM messages ORDER BY id")]
    assert len(set(uids)) == len(parts) and all(uids)

    # As Hermes joined them, whether or not this one still does: the first row's uid, the others named in order.
    rows = [{"role": "user", "content": text, "message_uid": uid, **SHOWN[text]} for text, uid in zip(parts, uids)]
    merged, _ = turns._merge_consecutive_users([dict(row) for row in rows])
    composite = {"role": "user", "content": "\n\n".join(parts), "message_uid": uids[0], turns.ABSORBED_MESSAGE_UIDS: uids[1:]}
    if len(merged) == 1:
        assert {key: merged[0][key] for key in composite} == composite
    else:
        assert [(row["content"], row.get("display_kind")) for row in merged] == [(row["content"], row.get("display_kind")) for row in rows]

    module = _load()
    if how == "guard":
        try:
            assert module.install()
            monkeypatch.setattr(module, "_store_of", lambda agent: (tmp_path / "state.db", "chat"))
            compress, options = conversation_compression._resolve_compress_call(
                SimpleNamespace(context_compressor=_LossyEngine(), session_id="chat"), approx_tokens=900, focus_topic=None, force=False,
                memory_context="", bypass_cooldown=False)
            kept = compress([{"role": "user", "content": "old ask", "message_uid": "u0"}, composite], **options)[1]
        finally:
            module.uninstall()
        written = NewMessage.from_live(kept)
        assert (written.message_uid, list(written.absorbed_message_uids), written.content) == (uids[0], uids[1:], composite["content"])
        kind, metadata = written.display_kind, written.display_metadata
    else:
        store = _hermes_store().open_store(tmp_path)  # stored as a compaction does, without a kind
        try:
            store.append_messages_batch("chat", [composite])
        finally:
            store.close()
        row = db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 1").fetchone()
        assert json.loads(row["absorbed_message_uids"]) == uids[1:] and row["display_kind"] is None
        assert module.repair(tmp_path / "state.db") == 1 and module.repair(tmp_path / "state.db") == 0
        row = db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 1").fetchone()
        assert row["content"] == composite["content"]
        kind, metadata = row["display_kind"], json.loads(row["display_metadata"])
    db.close()
    assert _projections([{**composite, "display_kind": kind, "display_metadata": metadata, "id": 9, "timestamp": 1.0}]) == [drawn, drawn]
