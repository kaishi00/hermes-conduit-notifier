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

So a standing note is left out while an earlier user row Hermes replays
already carries it word for word. The history Hermes hands the hook is the
proof: a compaction that summarised the turn away, a session that started
over, or a note whose text changed (another phone share, another computer
online, another drawing rule) finds no copy, and the note is told again. A
Hermes that doesn't replay injected context stamps no ``api_content``, so it
gets every note every turn, as before.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

# The pre_llm_call steps whose note is standing guidance, not news of this turn.
STANDING_STEPS = frozenset({"progress", "conduit_first", "computer", "board"})
# Earlier messages read for a copy, newest first: a chat longer than this has
# been compacted many times over, and a note told that far back is told again.
SCAN_MESSAGES = 400

Told = Callable[[str], bool]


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


def told_by(texts: Iterable[str]) -> Told:
    """Whether a note is already in one of *texts*, word for word."""
    kept = [text for text in texts if text]

    def told(note: str) -> bool:
        return bool(note) and any(note in text for text in kept)

    return told


def never_told(_note: str) -> bool:
    return False


def unless_told(note: Optional[str], told: Told) -> Optional[str]:
    """*note*, or None while the chat already holds it."""
    if not note:
        return note
    try:
        return None if told(note) else note
    except Exception:  # noqa: BLE001 — a note told twice is the safe side
        return note
