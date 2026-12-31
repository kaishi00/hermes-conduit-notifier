"""Pulse's chat stays small: its own old turns are set aside before they fill it.

Every Pulse turn goes into one hidden chat for good, and Hermes sends a
chat's whole transcript with each turn. That leaned on Hermes' compaction to
keep it small, which needs a model that can read the chat. Once it can't (a
local model, a summary that fails or times out) the chat only grows, and in
the end no turn gets through: no report, no brief, for as long as the chat
lives (notifier issue 2170: 188k tokens, 18 failed compactions).

A Pulse turn needs none of it. What Pulse remembers, brought up and was told
is in its own store, and each turn's message carries what the turn needs. So
before a turn goes, once Pulse's earlier turns take more than MAX_BYTES, all
but the newest are archived the way Hermes' own compaction archives rows
(kept, searchable, out of what the model reads), with no model call. The
chat keeps its id. What the user wrote there, and Hermes' answers to it,
stay: a chat the user fills is Hermes' to compact, like any other.
"""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any, Sequence

from . import hermes_store, room_memory
from . import pulse_hermes as hermes

logger = logging.getLogger(__name__)

# Past this, Pulse's turns are set aside: about 15,000 tokens of English, or
# 20,000 of Chinese (hence bytes), a quarter of the smallest window Hermes runs on.
MAX_BYTES = 60_000
# The newest turns that stay, so "tell me more about the second one" still
# reads. Well under MAX_BYTES, so most turns set nothing aside.
KEEP_TURNS = 4
KEEP_BYTES = 24_000

# Hermes' own heading (agent.context_compressor.SUMMARY_PREFIX), for one that can't be read.
NOTE_HEAD = "[CONTEXT COMPACTION \u2014 REFERENCE ONLY] Earlier turns were compacted into the summary below."
NOTE_REPLY = "Understood."
# How a row that holds Hermes' summary begins, in this release and before: with the summary, or with what
# Hermes puts over the row's own words when the summary goes after them.
SUMMARY_HEADS = ("[CONTEXT COMPACTION", "[CONTEXT SUMMARY]:", hermes._MERGED_PRIOR_HEADER)


def set_aside(home: Path, chat_id: str) -> int:
    """Archives Pulse's older turns in ``chat_id`` once they take too much
    room; how many rows went. The caller has checked that no turn runs there.
    Raises when Hermes' store can't be read or written."""
    if not any(old_rows(hermes.live_rows(home, session)) for session in hermes.chain_ids(home, chat_id)):
        return 0  # nearly every time, without opening Hermes' store to write
    if not (hermes_store.can("get_compression_tip") and hermes_store.can("archive_and_compact")):
        return 0  # a Hermes that can't: its own compaction is all there is
    with hermes_store.open_store(home) as db:
        # A Hermes that compacts into a new session goes on in the newest one.
        tip = db.get_compression_tip(chat_id) or chat_id
        ids = old_rows(hermes.live_rows(home, tip))
        if not ids:
            return 0
        # Marked as a summary, so a session host with the chat open reads it again
        # (tui_gateway/prompt_turn.py, _adopt_out_of_band_turns). The answer keeps the roles alternating.
        note = [{"role": "user", "content": f"{_note_head()}\n{room_memory.PULSE_ASIDE}", "display_kind": "hidden",
                 "_compressed_summary": True},
                {"role": "assistant", "content": NOTE_REPLY, "display_kind": "hidden"}]
        db.archive_and_compact(tip, note, covered_ids=ids)
    logger.info("conduit_push: Pulse set %d of its older messages in its chat aside", len(ids))
    return len(ids)


def old_rows(rows: Sequence[Any]) -> list[int]:
    """The ids of the rows to set aside: Pulse's turns (its ask and what
    followed, up to the next user row) but the newest few, and the note of
    the last time; [] while they still fit."""
    turns: list[list[Any]] = []
    for row in rows:
        if row["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(row)
    ours = [turn for turn in turns if _is_ask(turn[0])]
    sizes = [sum(int(row["bytes"] or 0) for row in turn) for turn in ours]
    if sum(sizes) <= MAX_BYTES:
        return []
    kept = room = 0
    for size in reversed(sizes):
        if kept and (kept == KEEP_TURNS or room + size > KEEP_BYTES):
            break  # the newest stays however long it is
        kept, room = kept + 1, room + size
    if kept == len(ours):
        return []
    notes = [turn for turn in turns if _is_note(turn[0])]
    return sorted(int(row["id"]) for turn in ours[:len(ours) - kept] + notes for row in turn)


def _is_ask(row: Any) -> bool:
    """A turn Pulse sent: Pulse's tag in a message nobody typed. The user
    quoting one isn't hidden. One that Hermes put its own summary in
    (compacting, it can join the two) stays: that may be all that's left of
    what the user wrote before."""
    text = row["content"]
    return (row["role"] == "user" and row["display_kind"] == "hidden" and isinstance(text, str)
            and room_memory.PULSE_NAME in text and room_memory.PULSE_TAG.search(text) is not None
            and not text.startswith(SUMMARY_HEADS))


def _is_note(row: Any) -> bool:
    return (row["role"] == "user" and row["display_kind"] == "hidden" and isinstance(row["content"], str)
            and row["content"].endswith(room_memory.PULSE_ASIDE))


def _note_head() -> str:
    try:
        head = importlib.import_module("agent.context_compressor").SUMMARY_PREFIX
    except Exception:  # noqa: BLE001 — not in Hermes' process, or a Hermes that moved it
        return NOTE_HEAD
    return head if isinstance(head, str) and head else NOTE_HEAD
