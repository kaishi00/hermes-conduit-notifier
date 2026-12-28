"""Which of Pulse's cards count as urgent or due, for the app icon's number
under Conduit's "Urgent and due only" (notifier issue 2086).

A card counts while it's up on the Pulse screen, until the user (or Pulse)
marks it done, puts it away, rates it not useful or taps Do it, when either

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
from typing import Any, Collection, Mapping, Optional, Sequence

from . import pulse_candidates as candidates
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


def _item(pulse_store: Any, item_id: Any, subject: Any = "") -> Optional[dict]:
    """The remembered thing a card is about, by its id or, on a card with
    none, its subject, as it stands now: itself, or what replaced it, one
    already reminded about included (the calendar can still move it)."""
    if item_id is None and str(subject or "").startswith(pulse_picks.ITEM_SUBJECT):
        item_id = pulse_picks.ref_id(str(subject)[len(pulse_picks.ITEM_SUBJECT):])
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


def _counts(pulse_store: Any, card: Mapping[str, Any], zone: tzinfo, now: float) -> tuple[bool, Optional[int]]:
    """Whether a card counts, and the remembered thing it's about."""
    subject = str(card.get("subject") or "")
    item = _item(pulse_store, card.get("item_id"), subject)
    if item is None:
        # What it's about says so first, whatever kind the model called it.
        kind = followup.FOLLOWUP if card.get("kind") == followup.FOLLOWUP else card.get("topic")
        to_do = subject.startswith(candidates.REMINDER) or (
            kind in TO_DO and not subject.startswith(pulse_picks.CALENDAR_CARD_SUBJECT))
        return to_do and card.get("band") in prefs.TIMELY, None
    if item_due(item, zone, now):
        return True, item["id"]
    # Only news the user was told: a check still ahead, or on its way, is about the next card.
    row = pulse_store.followup(item["id"])
    return (row is not None and row["decision"] in TOLD and row["next_check_at"] is None
            and cant_wait(followup.followup_timing(row))), item["id"]


def _up(pulse_store: Any, cards: Sequence[dict], brought: Collection[int] = ()) -> list[dict]:
    """Those of ``cards`` that are up and not handled yet."""
    up = [card for card in cards
          if card["kind"] in (followup.FOLLOWUP, store.NOTICED) and card["dismissed_at"] is None
          and (card["level"] != "brief" or card["briefed_at"] is not None or card["id"] in brought)
          # Rated not useful: closed to Pulse too (store.open_cards_for_item).
          and not (card["rating"] == "down" and card["reason"] != store.WRONG_TIME)]
    ids = [card["id"] for card in up]
    settled = {**pulse_store.done_marks(ids), **pulse_store.acted_at(ids)}
    return [card for card in up if card["id"] not in settled]


def due_cards(pulse_store: Any, zone: tzinfo, now: float, *, cards: Optional[Sequence[dict]] = None) -> list[int]:
    """The ids of the cards that count. ``cards``: the feed's, when it has read them."""
    if cards is None:
        cards = pulse_store.cards(learning.CARDS, without=(proposals.PROPOSAL,))
    return [card["id"] for card in _up(pulse_store, cards) if _counts(pulse_store, card, zone, now)[0]]


def count_with(pulse_store: Any, zone: tzinfo, now: float, *, item: Optional[dict] = None,
               timing: Optional[dict[str, Any]] = None, picks: Sequence[dict] = (), closing: Collection[int] = (),
               place: Optional[dict] = None, brought: Collection[int] = ()) -> int:
    """How many count once the push being sent has landed: its card is only
    made, changed or closed after it's delivered, so this counts the cards
    as they'll be then. ``item`` and ``timing``: a follow-up's. ``picks``: a
    report's (candidate rows), and ``closing`` the cards its list closes.
    ``place``: the card a place brings up. ``brought``: the held cards the
    morning brief going out brings."""
    cards = pulse_store.cards(learning.CARDS, without=(proposals.PROPOSAL,))
    up = {card["id"]: card for card in _up(pulse_store, cards, brought) if card["id"] not in closing}
    new: list[Mapping[str, Any]] = []
    for row in picks:
        card = _picked(pulse_store, row, up, now, closing)
        if card is not None:
            new.append(card)
    if place is not None and place["level"] == store.MOMENT:
        new += _up(pulse_store, [place])
    found = [_counts(pulse_store, card, zone, now) for card in [*up.values(), *new]]
    if item is not None:
        current = _item(pulse_store, item["id"]) or item
        # Told about something replaced meanwhile, its card is about what replaced it.
        urgent = current["id"] == item["id"] and cant_wait(timing or {})
        found.append((urgent or item_due(current, zone, now), current["id"]))
    # A remembered thing has one card (pulse_learning.fold_item_cards).
    return (sum(counts for counts, about in found if about is None)
            + len({about for counts, about in found if counts and about is not None}))


def _picked(pulse_store: Any, row: dict, up: dict[int, dict], now: float,
            closing: Collection[int]) -> Optional[dict[str, Any]]:
    """The card a report's pick makes, None for none: it's held, or it
    changes one that's there, in ``up`` too (as
    pulse_learning.add_noticed_cards does)."""
    item_id = row.get("item_id")
    item_id = pulse_store.current_item(item_id) if item_id is not None else None  # none once it closed
    pick = pulse_picks.loads(row.get("pick"))
    subject = str(row.get("subject") or "")
    if not subject and item_id is not None:
        subject = f"{pulse_picks.ITEM_SUBJECT}{item_id}"
    if pick is None and item_id is None:
        # A plain line about nothing remembered is always a card, one that keeps no subject.
        action, target, subject = pulse_picks.NEW, None, ""
    else:
        action, target, _ = pulse_picks.resolve(pulse_store, pick or {}, subject, now, closing)
        if pick is None and action == pulse_picks.UPDATE and not pulse_store.acted_at([target]):
            action = pulse_picks.NEW  # a plain line comes up beside its older card, which folds into it
    if action == pulse_picks.UPDATE:
        card = up.get(target)
        if card is not None:
            card = {**card, **(pulse_picks.updated_card(card, pick, subject) if pick is not None else {})}
            if card["item_id"] is None and str(card["subject"] or "").startswith(pulse_picks.ITEM_SUBJECT):
                card["item_id"] = item_id
            up[target] = card
        return None
    if action != pulse_picks.NEW or row.get("level") == "brief":
        return None
    return {"kind": store.NOTICED, "topic": row.get("kind"), "item_id": item_id, "band": row.get("band"),
            "subject": subject}
