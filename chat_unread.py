"""Unread chats: when each chat last got a row the chat shows.

Conduit counts a chat unread when Hermes' listing reports more messages than
it had when the user last had the chat open. That count takes every stored
row, rows no chat draws included: a workstream's wake and the bare silence
marker answering it, a background turn's tool calls and tool results, a
compaction's summary. So any background turn in a Bot Chat lit the unread
dot with nothing new to read (hermes-conduit#3594). ``last_visible`` says
when each chat last got a row a person reads there: a user or assistant row
with words in it, not hidden (``display_kind`` "hidden"), not a compaction's
summary and not only a silence marker. A cron job's note counts. Conduit
then keeps the chat read when that time is no newer than when it was seen.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Optional

from . import events
from . import pulse_hermes as hermes

# The most chats one read answers: a listing page.
MAX_IDS = 200
# A chat's newest rows looked at for one that isn't only a silence marker. A
# Bot Chat's background turns each end in one, so this goes far back; past it
# the chat is left out of the answer (not known), never answered None.
NEWEST_ROWS = 1000


def _visible_rows() -> str:
    """SQL: a user or assistant row the chat draws, by its stored fields."""
    return ("role IN ('user', 'assistant') AND active = 1 AND COALESCE(display_kind, '') != 'hidden' "
            "AND trim(COALESCE(content, ''), ' ' || char(9, 10, 13)) != '' AND " + hermes._not_summary())


def last_visible(home: Path, ids: Iterable[Any]) -> dict[str, Optional[float]]:
    """Per chat id, the time of its newest row the chat shows, or None when it
    has none. A chat this can't tell for is left out, and Conduit keeps its dot
    by count: ids past MAX_IDS, a chat whose newest NEWEST_ROWS shown rows are
    all silence markers, and one whose newest shown row's time isn't a number.
    Ids that aren't text are left out. Raises pulse_hermes.HermesUnreadable
    when state.db can't be read."""
    wanted = list(dict.fromkeys(i.strip() for i in ids if isinstance(i, str) and i.strip()))[:MAX_IDS]
    found: dict[str, Optional[float]] = {}
    if not wanted:
        return found
    conn = hermes._connect(home)
    try:
        query = (f"SELECT content, timestamp FROM messages WHERE session_id = ? AND {_visible_rows()} "
                 "ORDER BY id DESC LIMIT ?")
        for chat_id in wanted:
            rows = 0
            for row in conn.execute(query, (chat_id, NEWEST_ROWS)):
                rows += 1
                if not events.is_silent_response(row["content"]):
                    at = _seconds(row["timestamp"])
                    if at is not None:
                        found[chat_id] = at
                    break
            else:
                if rows < NEWEST_ROWS:
                    found[chat_id] = None
    except Exception as error:  # noqa: BLE001 - a store shaped differently reads as unreadable
        raise hermes.HermesUnreadable(str(error)) from error
    finally:
        conn.close()
    return found


def _seconds(value: Any) -> Optional[float]:
    """A stored row time as seconds, or None for one that isn't a number (an
    odd row shouldn't fail the whole answer)."""
    try:
        at = float(value)
    except (TypeError, ValueError):
        return None
    return at if at == at and at not in (float("inf"), float("-inf")) else None
