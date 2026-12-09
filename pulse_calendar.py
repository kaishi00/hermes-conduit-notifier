"""Pulse following the phone's calendar (notifier issue 1334).

Memory keeps a dated thing as the chat said it: "I have an appointment
Dec 7 at 9am". When the user then moves that appointment in the phone's
Calendar, the phone syncs the entry at its new time, and nothing told the
item: its card went on saying "Monday at 9 a.m." A card's words and its
look are fixed when it's made, so a corrected item didn't fix a card that
was already up either.

Each pass (``reconcile``, from the tick, at most every ``EVERY_S``):

- an open dated commitment with no entry yet is linked to the one entry
  that matches it (``match``): on its day, within ``NEAR_S`` of its time
  when it has one, sharing its title's words, and not a repeating one,
  which names many days. Two that match link none;
- a linked entry that starts at another time moved, and the item is
  replaced with the same one at the new time, the way a later chat line
  replaces it (``PulseStore.move_item``), so its checks and its reminder
  go by the new time. The phone's id for an entry changes when it moves
  (Conduit hashes its start into it), so a linked entry that is gone is
  looked for by its title: the one other entry with that title is where
  it went. With none of that title (renamed in the same edit), the one
  entry first found as the old one went, on its calendar, whose title still names
  what the item is about or keeps the old one's words;
- a linked entry that is cancelled or declined, or gone with no entry of
  its title anywhere, calls the item off: an open one closes;
- the cards made from the old day go to Done and cleared, marked
  ``moved`` or ``calendar`` (never done by the user, and nothing learned),
  where Undo still puts one back. The same goes for a card whose item a
  later chat line re-dated, and for a calendar card (pulse_ahead's, by its
  "event:<id>:<day>" subject) whose entry is cancelled or gone, ``moved``
  when an entry of its title stands elsewhere.

Fewer, better cards (Eric, 2026-11-10): when it can't tell, it does
nothing. An entry is only read as gone when the phone still shares its
calendar, its window covers the time the entry had, and it has stayed away
``MISSING_S``, since a sync can land in parts and a re-paired phone starts
empty. Only what the reading phone itself synced is judged.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Optional

from . import pulse_picks
from . import pulse_proposals as proposals
from . import pulse_store as store

logger = logging.getLogger("hermes.plugins.conduit_push")

# The kinds whose day is somewhere to be or something to do then.
KINDS = ("commitment",)
EVERY_S = 300.0
# How far from a timed item's time its entry may start, and how long an
# entry must stay away before it counts as gone.
NEAR_S = 2 * 3600.0
MISSING_S = 15 * 60.0
# Items whose day passed this long ago are left alone: nothing more comes of them.
PAST_S = 86400.0
MISSING_KEEP_S = 30 * 86400.0
# A day or time that differs by less than this is the same one.
SAME_S = 60.0
_MOVED_NOTE = re.compile(r"\s*\(moved on the calendar to [^()]*\)\s*$")

_lock = threading.Lock()
_last: dict[str, float] = {}


def _window(device: dict[str, Any]) -> Optional[tuple[float, float]]:
    """The days the phone shares, as epoch seconds; None when it hasn't said."""
    try:
        start = datetime.fromisoformat(str(device.get("window_from") or ""))
        end = datetime.fromisoformat(str(device.get("window_to") or ""))
    except ValueError:
        return None
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        return None
    return start.timestamp(), end.timestamp()


def _timed(item: dict) -> bool:
    return "T" in str(item.get("due") or "")


def _day_span(due_at: float, zone: tzinfo) -> tuple[float, float]:
    day = datetime.fromtimestamp(due_at, zone).replace(hour=0, minute=0, second=0, microsecond=0)
    return day.timestamp(), (day + timedelta(days=1)).timestamp()


def _fold(text: Any) -> str:
    return " ".join(str(text or "").casefold().split())


def same_thing(item: dict, title: Any) -> bool:
    """Whether a calendar entry's title names what the item is about: the
    entry's words (the first two of them, when it has more) are among the
    item's, or, for a title with no such words (another script, a short
    name), the item's words hold the whole title."""
    about = " ".join(str(item.get(key) or "") for key in ("calendar", "text", "evidence"))
    titled = proposals._words(title)
    if titled:
        return len(titled & proposals._words(about)) >= min(2, len(titled))
    folded = _fold(title)
    return len(folded) >= 2 and folded in _fold(about)


def _renamed(was: Any, title: Any) -> bool:
    """Whether ``title`` is ``was`` with words added or dropped
    ("Dermatologist" to "Dermatologist (Dr Smith)")."""
    before, after = proposals._words(was), proposals._words(title)
    return bool(before and after) and (before <= after or after <= before)


def match(item: dict, events: list[dict], zone: tzinfo) -> Optional[dict]:
    """The one entry among ``events`` the item is about, None for none or
    for more than one."""
    due_at = float(item["due_at"])
    if _timed(item):
        near = lambda event: not event["all_day"] and abs(event["start"] - due_at) <= NEAR_S
    else:
        start, end = _day_span(due_at, zone)
        # An all-day entry starts at its day's midnight where the phone is.
        day = datetime.fromtimestamp(due_at, zone).date().isoformat()
        near = lambda event: (str(event["start_local"])[:10] == day if event["all_day"]
                              else start <= event["start"] < end)
    found = [event for event in events
             if not event["recurring"] and not event["off"] and near(event) and same_thing(item, event["title"])]
    return found[0] if len(found) == 1 else None


def due_of(event: dict, zone: tzinfo) -> tuple[str, float]:
    """An entry's start as an item keeps it (pulse_asks.due_for's shapes): a
    day for an all-day entry, at that day's midnight in ``zone``; else its
    time there."""
    if event["all_day"]:
        try:
            day = datetime.strptime(str(event["start_local"])[:10], "%Y-%m-%d").replace(tzinfo=zone)
        except ValueError:
            day = datetime.fromtimestamp(event["start"], zone).replace(hour=0, minute=0, second=0, microsecond=0)
        return day.strftime("%Y-%m-%d"), day.timestamp()
    return datetime.fromtimestamp(event["start"], zone).strftime("%Y-%m-%dT%H:%M"), float(event["start"])


def moved_text(text: Any, due: str) -> str:
    """The item's words with where it moved to, once: its own words may
    still say the old day."""
    base = _MOVED_NOTE.sub("", str(text or "")).rstrip()
    return f"{base} (moved on the calendar to {due.replace('T', ' ')})"[:400]


def _retire(pulse_store: store.PulseStore, cards: list[dict], by: str, now: float) -> int:
    """Puts cards away as ``by``: a mark with nothing behind it, so no item
    closes and nothing is learned."""
    return sum(1 for card in cards if pulse_store.mark_done(card["id"], None, closed_by="", now=now, by=by))


def _move(pulse_store: store.PulseStore, item: dict, event: dict, device: str, zone: tzinfo, now: float) -> bool:
    """The item at the entry's time now; False when it was there already."""
    due, due_at = due_of(event, zone)
    if event["end"] <= now and float(item["due_at"]) > now:
        # Moved to a time already over: the day it waited for won't come.
        _call_off(pulse_store, item, "moved to a time already past", now)
        return True
    if abs(due_at - float(item["due_at"])) < SAME_S and ("T" in due) == _timed(item):
        pulse_store.link_event(item["id"], device=device, event=event, now=now)
        return False
    new_id = pulse_store.move_item(item["id"], due=due, due_at=due_at, text=moved_text(item["text"], due), now=now)
    if new_id is None:
        return False
    pulse_store.unlink_events([item["id"]])
    pulse_store.link_event(new_id, device=device, event=event, now=now)
    retired = _retire(pulse_store, pulse_store.open_item_cards([item["id"]]), store.MOVED, now)
    logger.info("conduit_push: Pulse: item %s moved with its calendar entry to %s (now item %s, %d card(s) put away)",
                item["id"], due, new_id, retired)
    return True


def _call_off(pulse_store: store.PulseStore, item: dict, why: str, now: float) -> None:
    """The item's entry is cancelled or gone: an open one closes (one
    reminded of already has had its say), and its cards go."""
    pulse_store.close_item(item["id"], status="cancelled", closed_by=f"calendar: {why}")
    pulse_store.end_followups(keep=set(), now=now, only=item["id"])
    pulse_store.unlink_events([item["id"]])
    retired = _retire(pulse_store, pulse_store.open_item_cards([item["id"]]), store.OFF_CALENDAR, now)
    logger.info("conduit_push: Pulse: item %s called off, its calendar entry %s (%d card(s) put away)",
                item["id"], why, retired)


def _was_deleted(pulse_store: store.PulseStore, ref: str, shared: set[str]) -> bool:
    """Whether an entry no longer synced can be read as deleted: only one
    last seen on a calendar the phone still shares. One on a calendar the
    user stopped sharing, or never seen with its calendar, just can't be
    seen any more, and what's built on it stays as said."""
    calendar = pulse_store.seen_calendar(ref)
    return bool(calendar) and calendar in shared


def _came_as_it_went(first_seen: dict[str, float], found: dict, since: float) -> bool:
    """Whether ``found`` was first there as the entry missing ``since`` went:
    from then on, or within the wait before it, since a sync can land in
    parts and bring the new entry a pass before it takes the old one away.
    One there when the phone's list began (0) was there before."""
    first = first_seen.get(found["id"], 0)
    return first > 0 and first >= since - MISSING_S


def _items(pulse_store: store.PulseStore, phone: Any, db: Any, device: dict, window: tuple[float, float],
           zone: tzinfo, now: float, everywhere: list[dict], first_seen: dict[str, float]) -> None:
    shared = phone.event_calendar_ids(db, device["id"])
    links = pulse_store.event_links()
    items = pulse_store.dated_items(KINDS, now - PAST_S)
    taken = {link["event_id"] for link in links.values()}
    for item in items:
        link = links.get(item["id"])
        if link is None:
            start, end = _day_span(float(item["due_at"]), zone)
            found = match(item, phone.event_times(db, device["id"], start=int(start - NEAR_S), end=int(end + NEAR_S)),
                          zone)
            if found is not None and found["id"] not in taken:
                pulse_store.link_event(item["id"], device=device["id"], event=found, now=now)
                taken.add(found["id"])
            continue
        if link["device"] != device["id"]:
            continue  # another phone's entry: only what this one synced is judged
        ref = f"item:{item['id']}"
        [event] = phone.event_times(db, device["id"], ids=[link["event_id"]]) or [None]
        if event is not None:
            pulse_store.found_again([ref])
            pulse_store.seen_on({ref: event["calendar"]})
            if event["off"]:
                _call_off(pulse_store, item, "was cancelled or declined", now)
            elif event["start"] != link["start_utc"] or bool(event["all_day"]) != bool(link["all_day"]):
                _move(pulse_store, item, event, device["id"], zone, now)
            elif _fold(event["title"]) != _fold(link["title"]):
                # Renamed where it stands: a later move is looked for by its name now.
                pulse_store.link_event(item["id"], device=device["id"], event=event, now=now)
            continue
        if not window[0] <= link["start_utc"] < window[1]:
            pulse_store.unlink_events([item["id"]])  # out of what the phone shares: it can't tell
            continue
        # Gone by its id: moved (its id changed with its start), or removed.
        title = _fold(link["title"])
        # `everywhere` is the whole window, however many it holds: a moved
        # entry past a cut would read as gone.
        elsewhere = [found for found in everywhere
                     if title and _fold(found["title"]) == title and not found["recurring"] and not found["off"]
                     and found["id"] not in taken]
        if not elsewhere:
            # None with its title: renamed and moved in one edit, between two
            # passes (issue 1415). The entry it became was first found as
            # this one went or after (a full sync sends every entry again, so
            # when one last came says nothing), on the calendar the old one
            # was on, and its new title still names what the item is about,
            # or is the old one with words added or dropped.
            calendar = pulse_store.seen_calendar(ref)
            since = pulse_store.missing_since(ref, now) if calendar else now
            elsewhere = [found for found in everywhere
                         if calendar and found["calendar"] == calendar and _came_as_it_went(first_seen, found, since)
                         and not found["recurring"] and not found["off"] and found["id"] not in taken
                         and (same_thing(item, found["title"]) or _renamed(link["title"], found["title"]))]
        if len(elsewhere) == 1:
            taken.add(elsewhere[0]["id"])
            _move(pulse_store, item, elsewhere[0], device["id"], zone, now)
        elif not elsewhere and _was_deleted(pulse_store, ref, shared) \
                and now - pulse_store.missing_since(ref, now) >= MISSING_S:
            _call_off(pulse_store, item, "is gone", now)
        # Several that could be it: it can't tell which, and the item stays as said.
    pulse_store.unlink_events()


def _redated(pulse_store: store.PulseStore, now: float) -> None:
    """Cards about an item a later chat line, or a moved entry, re-dated."""
    stale = [card for card in pulse_store.redated_cards()
             if card["now_due_at"] is not None and abs(float(card["now_due_at"]) - float(card["was_due_at"])) >= SAME_S]
    if stale:
        retired = _retire(pulse_store, stale, store.MOVED, now)
        logger.info("conduit_push: Pulse: %d card(s) about a day that changed since put away", retired)


def _event_cards(pulse_store: store.PulseStore, phone: Any, db: Any, device: dict, window: tuple[float, float],
                 zone: tzinfo, now: float, everywhere: list[dict], first_seen: dict[str, float]) -> None:
    """Calendar cards whose entry is cancelled, declined or gone."""
    cards = {}
    for card in pulse_store.open_event_cards():
        subject = str(card.get("subject") or "")
        event_id = pulse_picks.calendar_event_id(subject)
        day = subject.rpartition(":")[2]
        if event_id and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            cards[card["id"]] = (card, event_id, day)
    if not cards:
        return
    ids = [event_id for _, event_id, _ in cards.values()]
    here = {event["id"]: event for event in phone.event_times(db, device["id"], ids=ids)}
    known = phone.events_known(db, ids)
    shared = phone.event_calendar_ids(db, device["id"])
    pulse_store.seen_on({f"card:{card['id']}": here[event_id]["calendar"]
                         for card, event_id, _ in cards.values() if event_id in here},
                        titles={f"card:{card['id']}": here[event_id]["title"]
                                for card, event_id, _ in cards.values() if event_id in here})
    for card, event_id, day in cards.values():
        ref = f"card:{card['id']}"
        event = here.get(event_id)
        if event is not None and event["off"]:
            _retire(pulse_store, [card], store.OFF_CALENDAR, now)
        elif event is not None or event_id in known:
            pulse_store.found_again([ref])
        else:
            start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=zone).timestamp()
            if window[0] <= start < window[1] and _was_deleted(pulse_store, ref, shared) \
                    and now - pulse_store.missing_since(ref, now) >= MISSING_S:
                # Gone by its id, which changes with its start: an entry of its
                # title first found as this one went, or after, is where it
                # moved, and the card says so, as an item's does (issue 1415).
                # One of its title that was there before is another
                # appointment. The card for the new day is pulse_ahead's to make.
                title = _fold(pulse_store.seen_title(ref))
                calendar = pulse_store.seen_calendar(ref)
                since = pulse_store.missing_since(ref, now)
                moved = bool(title) and any(_fold(found["title"]) == title and not found["recurring"]
                                            and not found["off"] and found["id"] != event_id
                                            and found["calendar"] == calendar
                                            and _came_as_it_went(first_seen, found, since)
                                            for found in everywhere)
                _retire(pulse_store, [card], store.MOVED if moved else store.OFF_CALENDAR, now)
                logger.info("conduit_push: Pulse: calendar card %s put away, its entry %s", card["id"],
                            "moved" if moved else "is gone")


def reconcile(pulse_store: store.PulseStore, home: Path, now: float, zone: tzinfo, *, force: bool = False) -> bool:
    """One pass; True when it ran (False inside ``EVERY_S`` of the last, or
    with no phone sharing its calendar and saying which days)."""
    key = str(home)
    with _lock:
        if not force and now - _last.get(key, 0.0) < EVERY_S:
            return False
        _last[key] = now
    # A chat's own re-dating needs no phone.
    _redated(pulse_store, now)
    try:
        from .phone_store import store_for as phone_store_for
    except Exception:  # noqa: BLE001 — no phone store in this build
        return False
    phone = phone_store_for(home)[0]
    if not phone.exists():
        return False
    with phone.reader("events") as opened:
        if opened is None:
            return False
        db, device = opened
        window = _window(device)
        if window is None:
            return False
        # The whole window once a pass, and when each entry was first in it.
        everywhere = phone.event_times(db, device["id"], start=int(window[0]), end=int(window[1]), limit=-1)
        first_seen = pulse_store.know_events(device["id"], [found["id"] for found in everywhere], now)
        _items(pulse_store, phone, db, device, window, zone, now, everywhere, first_seen)
        _redated(pulse_store, now)
        _event_cards(pulse_store, phone, db, device, window, zone, now, everywhere, first_seen)
    pulse_store.prune_missing(now - MISSING_KEEP_S)
    return True
