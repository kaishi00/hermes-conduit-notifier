"""Which of Pulse's cards count as urgent or due, for the app icon's number
under Conduit's "Urgent and due only" (notifier issue 2086).

A card counts while it's up on the Pulse screen, until the user (or Pulse)
marks it done, puts it away or taps Do it, when either

- the remembered thing it's about is due today or overdue, in the user's
  time zone,
- its follow-up couldn't wait (its check said it's urgent, a time the user
  asked for came, or the user got to its place), or
- it's something to do that Pulse found on its own (a phone reminder, say),
  due within a day as it came up (pulse_prefs.TIMELY).

The rest doesn't: the morning brief, a report's news, a birthday or an event
on the calendar, and a card held for the brief. Code decides, never the
model. The feed gives the count ("due"), and so does each Pulse push
(``count_with``), sealed, so the number moves while Conduit isn't running.
"""

from __future__ import annotations

from datetime import datetime, tzinfo
from typing import Any, Collection, Optional, Sequence

from . import pulse_followup as followup
from . import pulse_learning as learning
from . import pulse_prefs as prefs
from . import pulse_store as store

# What's something to do, on a card about nothing Pulse remembers.
TO_DO = ("commitment", "promise", "follow-up", "reminder", "intention", "deadline")


def _item(pulse_store: Any, item_id: Any) -> Optional[dict]:
    """The remembered thing, or the open one that replaced it."""
    if not isinstance(item_id, int) or isinstance(item_id, bool):
        return None
    current = pulse_store.current_item(item_id)
    return pulse_store.item(item_id if current is None else current)


def item_due(item: dict, zone: tzinfo, now: float) -> bool:
    """Due today or overdue: by the day it was given as, never ``due_at``,
    which is that day's midnight in the zone the phone was in then."""
    day = str(item.get("due") or "")[:10]
    return bool(day) and day <= datetime.fromtimestamp(now, zone).date().isoformat()


def cant_wait(timing: dict[str, Any]) -> bool:
    """A follow-up's timing (pulse_followup.followup_timing) says it couldn't wait."""
    return timing.get("urgent") is True or timing.get("cant_wait") is True or bool(timing.get("moment"))


def _counts(pulse_store: Any, item_id: Any, kind: Any, band: Any, zone: tzinfo, now: float) -> tuple[bool, Optional[int]]:
    """Whether a card or a report's pick counts, and the thing it's about."""
    item = _item(pulse_store, item_id)
    if item is None:
        return kind in TO_DO and band in prefs.TIMELY, None
    if item_due(item, zone, now):
        return True, item["id"]
    row = pulse_store.followup(item["id"])
    return row is not None and cant_wait(followup.followup_timing(row)), item["id"]


def due_cards(pulse_store: Any, zone: tzinfo, now: float, *, cards: Optional[Sequence[dict]] = None,
              brought: Collection[int] = ()) -> dict[int, Optional[int]]:
    """The cards that count, each with the remembered thing it's about.
    ``cards``: the feed's, when it has read them. ``brought``: cards held for
    the brief that's going out now, which count as up."""
    if cards is None:
        cards = pulse_store.cards(learning.CARDS)
    up = [card for card in cards
          if card["kind"] in (followup.FOLLOWUP, store.NOTICED) and card["dismissed_at"] is None
          and (card["level"] != "brief" or card["briefed_at"] is not None or card["id"] in brought)]
    ids = [card["id"] for card in up]
    settled = {**pulse_store.done_marks(ids), **pulse_store.acted_at(ids)}
    found = {}
    for card in up:
        if card["id"] in settled:
            continue
        kind = followup.FOLLOWUP if card["kind"] == followup.FOLLOWUP else card["topic"]
        counts, about = _counts(pulse_store, card["item_id"], kind, card["band"], zone, now)
        if counts:
            found[card["id"]] = about
    return found


def count_with(pulse_store: Any, zone: tzinfo, now: float, *, item: Optional[dict] = None,
               timing: Optional[dict[str, Any]] = None, picks: Sequence[dict] = (),
               brought: Collection[int] = ()) -> int:
    """How many count once the push being sent has landed: its card is only
    made after it's delivered. ``item`` and ``timing``: a follow-up's.
    ``picks``: a report's (candidate rows), those held for the brief left out."""
    up = due_cards(pulse_store, zone, now, brought=brought)
    about = {item_id for item_id in up.values() if item_id is not None}
    count = len(up)
    if item is not None and item["id"] not in about and (item_due(item, zone, now) or cant_wait(timing or {})):
        count += 1
    for pick in picks:
        if pick.get("level") == "brief":
            continue
        counts, item_id = _counts(pulse_store, pick.get("item_id"), pick.get("kind"), pick.get("band"), zone, now)
        if counts and (item_id is None or item_id not in about):
            count += 1
            about.add(item_id)
    return count
