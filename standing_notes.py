"""Standing guidance is told once while the chat still holds it (notifier#1476).

Some of what ``pre_llm_call`` adds to a turn is the same every turn: how
progress-only replies work (notify_tool), what the phone shares here
(conduit_first), the computers the bot may drive (pc_control_tool), when to
draw a board (show_tool), how to use the shared browser (turn_surface) and the
workstream coordination rules (work_coord). Hermes keeps each turn's injected
context: it stamps the exact bytes it sent on the user row as ``api_content``
and replays them on every later request, so the provider's prompt cache stays
warm (agent/turn_context.py on Hermes 0.21.1 and later; conversation_loop.py on
0.21.0). Told again every turn, the same paragraph piles up once per turn for
the rest of the session.

So a standing note is left out while the newest earlier user row Hermes
replays that carries a note of its kind carries it word for word. The history Hermes hands the hook is the
proof: a compaction that summarised the turn away, a session that started
over, or a note whose text changed (another phone share, another computer
online, another drawing rule) finds no copy, and the note is told again. A
Hermes that doesn't replay injected context stamps no ``api_content``, so it
gets every note every turn, as before.

A note's kind is its slot: the words every version of it opens with (by
default its first SLOT_CHARS characters), or any other words they all hold
that no other note does (show_tool.BOARD_RULE_SLOT). Only the newest copy of a slot
counts, so a setting changed and changed back (Coordination: Ask, then Auto,
then Ask again) is told again: the newest copy the chat holds is Auto's, and
an older copy of Ask's further back proves nothing.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

# Earlier messages read for a copy, newest first: a chat longer than this has
# been compacted many times over, and a note told that far back is told again.
SCAN_MESSAGES = 400

# A note's default slot (see the module's docstring): long enough to tell
# one note's kind from another's, short enough that its versions share it.
# Two kinds that share it only tell their notes again more often.
SLOT_CHARS = 32

Told = Callable[..., bool]


def replayed(history: Any) -> list[str]:
    """The ``api_content`` of the earlier user rows in *history* (the
    ``conversation_history`` Hermes hands ``pre_llm_call``): what it replays
    of their injected context. Newest first; empty when there is none."""
    if not isinstance(history, list):
        return []
    texts = []
    for message in reversed(history[-SCAN_MESSAGES:]):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        sent = message.get("api_content")
        if isinstance(sent, str) and sent:
            texts.append(sent)
    return texts


# Hermes joins the message and each injected block with a blank line, and the
# hook joins its notes the same way (agent/turn_context.py).
SEPARATOR = "\n\n"


def whole_in(note: str, text: str) -> bool:
    """Whether *note* is in *text* as a block of its own: between blank lines
    or the text's ends, not as the start or the end of a longer block. A note
    that shrank (the board rule once the last saved card template is deleted)
    is a prefix of its older copy, and must still be told again."""
    start = text.find(note)
    while start != -1:
        end = start + len(note)
        if ((start == 0 or text.endswith(SEPARATOR, 0, start))
                and (end == len(text) or text.startswith(SEPARATOR, end))):
            return True
        start = text.find(note, start + 1)
    return False


class _Told:
    """Whether a text is already in the replayed context, word for word, in
    the newest row that holds its *slot* (the words every version of it opens
    with; by default its first SLOT_CHARS characters): called, anywhere in
    that row (a part of a note, such as the browser how-to); ``whole``, as a
    block of its own (a note the hook adds whole)."""

    def __init__(self, texts: Iterable[str]):
        # Newest first, as replayed() reads them.
        self._texts = [text for text in texts if text]

    def _newest(self, text: str, slot: Optional[str]) -> Optional[str]:
        mark = slot or text[:SLOT_CHARS]
        return next((kept for kept in self._texts if mark in kept), None)

    def __call__(self, text: str, slot: Optional[str] = None) -> bool:
        kept = self._newest(text, slot) if text else None
        return kept is not None and text in kept

    def whole(self, note: str, slot: Optional[str] = None) -> bool:
        kept = self._newest(note, slot) if note else None
        return kept is not None and whole_in(note, kept)


def told_by(texts: Iterable[str]) -> Told:
    """Whether a text is already in one of *texts*, word for word (see _Told)."""
    return _Told(texts)


def never_told(_note: str, slot: Optional[str] = None) -> bool:
    return False


def unless_told(note: Optional[str], told: Told, slot: Optional[str] = None) -> Optional[str]:
    """*note*, or None while the chat already holds it. *slot* names the note's
    kind when its versions differ within their first SLOT_CHARS characters: any
    words all of them hold."""
    if not note:
        return note
    try:
        # A whole note is told only as a block of its own, so one that shrank
        # to a prefix of its older copy is told again.
        return None if getattr(told, "whole", told)(note, slot=slot) else note
    except Exception:  # noqa: BLE001 — a note told twice is the safe side
        return note
