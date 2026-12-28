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
from . import pulse_picks
from . import pulse_prefs as prefs
from . import pulse_proposals as proposals
from . import pulse_store as store

# What's something to do, on a card about nothing Pulse remembers.
TO_DO = ("commitment", "promise", "follow-up", "reminder", "intention", "deadline", "next")
# A follow-up whose news went out (pulse_followup._told).
TOLD = ("told", "shown", "held")


def _item(pulse_store: Any, item_id: Any) -> Optional[dict]:
    """The remembered thing as it stands now: itself, or what replaced it,
    one already reminded about included (the calendar can still move it)."""
    if not isinstance(item_id, int) or isinstance(item_id, bool):
        return None
    item = pulse_store.item(item_id)
    for _ in range(store.MAX_CHAIN):
        newer = pulse_store.item(item["superseded_by"]) if item and item["superseded_by"] is not None else None
        if newer is None:
            break
        item = newer
    return item


def item_due(item: dict, zone: tzinfo, now: float) -> bool:
    """Due today or overdue: by the day it was given as, never ``due_at``,
    which is that day's midnight in the zone the phone was in then."""
    day = str(item.get("due") or "")[:10]
    return bool(day) and day <= datetime.fromtimestamp(now, zone).date().isoformat()


def cant_wait(timing: dict[str, Any]) -> bool:
    """A follow-up's timing (pulse_followup.followup_timing) says it couldn't wait."""
    return timing.get("urgent") is True or timing.get("cant_wait") is True or bool(timing.get("moment"))


def _counts(pulse_store: Any, item_id: Any, kind: Any, band: Any, subject: Any, zone: tzinfo,
            now: float) -> tuple[bool, Optional[int]]:
    """Whether a card or a report's pick counts, and the thing it's about."""
    item = _item(pulse_store, item_id)
    if item is None:
        event = str(subject or "").startswith(pulse_picks.CALENDAR_CARD_SUBJECT)  # whatever kind the model called it
        return kind in TO_DO and band in prefs.TIMELY and not event, None
    if item_due(item, zone, now):
        return True, item["id"]
    # Only news the user was told: a check still ahead, or on its way, is about the next card.
    row = pulse_store.followup(item["id"])
    return (row is not None and row["decision"] in TOLD and row["next_check_at"] is None
            and cant_wait(followup.followup_timing(row))), item["id"]


def due_cards(pulse_store: Any, zone: tzinfo, now: float, *, cards: Optional[Sequence[dict]] = None,
              brought: Collection[int] = ()) -> dict[int, Optional[int]]:
    """The cards that count, each with the remembered thing it's about.
    ``cards``: the feed's, when it has read them. ``brought``: cards held for
    the brief that's going out now, which count as up."""
    if cards is None:
        cards = pulse_store.cards(learning.CARDS, without=(proposals.PROPOSAL,))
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
        counts, about = _counts(pulse_store, card["item_id"], kind, card["band"], card["subject"], zone, now)
        if counts:
            found[card["id"]] = about
    return found


def count_with(pulse_store: Any, zone: tzinfo, now: float, *, item: Optional[dict] = None,
               timing: Optional[dict[str, Any]] = None, picks: Sequence[dict] = (), closing: Collection[int] = (),
               place: Optional[dict] = None, brought: Collection[int] = ()) -> int:
    """How many count once the push being sent has landed: its card is only
    made, changed or closed after it's delivered. ``item`` and ``timing``: a
    follow-up's. ``picks``: a report's (candidate rows), those held for the
    brief left out, and ``closing`` the cards its list closes; one that
    updates a card leaves it counting as it did (pulse_picks.resolve).
    ``place``: the card a place brings up."""
    up = {card: about for card, about in due_cards(pulse_store, zone, now, brought=brought).items()
          if card not in closing}
    about = {item_id for item_id in up.values() if item_id is not None}
    count = len(up)
    if item is not None and item["id"] not in about and (item_due(item, zone, now) or cant_wait(timing or {})):
        count += 1
    new = [pick for pick in picks if pick.get("level") != "brief" and _makes_card(pulse_store, pick, now, closing)]
    if place is not None and place["level"] == store.MOMENT:
        new.append({**place, "kind": place["topic"]})
    for row in new:
        counts, item_id = _counts(pulse_store, row.get("item_id"), row.get("kind"), row.get("band"),
                                  row.get("subject"), zone, now)
        if counts and (item_id is None or item_id not in about):
            count += 1
            about.add(item_id)
    return count


def _makes_card(pulse_store: Any, row: dict, now: float, closing: Collection[int]) -> bool:
    """Whether a report's pick becomes a card of its own, rather than a
    change to one that's there (pulse_learning.add_noticed_cards)."""
    subject = str(row.get("subject") or "")
    if not subject and row.get("item_id") is not None:
        subject = f"{pulse_picks.ITEM_SUBJECT}{row['item_id']}"
    pick = pulse_picks.loads(row.get("pick"))
    return pulse_picks.resolve(pulse_store, pick or {}, subject, now, closing)[0] == pulse_picks.NEW
