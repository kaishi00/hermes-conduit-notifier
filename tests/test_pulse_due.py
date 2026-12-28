"""Which of Pulse's cards count as urgent or due (pulse_due), for the app
icon's number (notifier issue 2086)."""

import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

from test_pulse import SID, ROOT, _load, control, pulse
from test_pulse_followup import check_now, commitment, followup, live, llm_saying, promise  # noqa: F401

due = _load("conduit_push.pulse_due", ROOT / "pulse_due.py")
UTC = pulse.report.zone_for("UTC")
NOW = datetime(2026, 10, 27, 15, tzinfo=timezone.utc).timestamp()


def card(live, **fields):
    return live.store.add_card({"kind": "noticed", "level": "screen", "topic": "commitment", "news": "News",
                                "created_at": NOW, **fields})


def about(live, day, **fields):
    at = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()
    item = commitment(live, f"The user will do it by {day}.", due=day, due_at=at, words=f"I'll do it by {day}")
    return card(live, item_id=item, **fields)


def counted(live, now=NOW):
    return set(due.due_cards(live.store, UTC, now))


def test_a_card_about_something_due_today_or_overdue_counts(live):
    today, late = about(live, "2026-10-27"), about(live, "2026-10-20")
    timed, ahead = about(live, "2026-10-27T18:00"), about(live, "2026-10-28")
    assert counted(live) == {today, late, timed}
    assert counted(live, NOW + 86400) == {today, late, timed, ahead}  # its day came


def test_the_day_is_the_users(live):
    ahead = about(live, "2026-10-28")
    tokyo = pulse.report.zone_for("Asia/Tokyo")  # already the 28th there
    assert set(due.due_cards(live.store, tokyo, NOW)) == {ahead}


def test_routine_cards_dont_count(live):
    card(live, item_id=commitment(live))  # remembered, with no day
    card(live, topic="interest", band="soon")
    card(live, topic="date", band="soon")  # an event on the calendar
    card(live, topic="other", band="overdue")
    card(live, topic="reminder", band="days")
    card(live, kind="report", topic="", band="soon")
    card(live, kind="brief", topic="")
    assert counted(live) == set()
    reminder = card(live, topic="reminder", band="soon")
    assert counted(live) == {reminder}


def test_a_card_stops_counting_once_its_handled_or_while_its_held(live):
    done, away, acted = (about(live, "2026-10-27") for _ in range(3))
    held = about(live, "2026-10-27", level="brief")
    assert counted(live) == {done, away, acted}
    assert due.count_with(live.store, UTC, NOW, brought=[held]) == 4
    pulse.learning.done(live.store, done, True, now=NOW)
    pulse.learning.dismiss(live.store, away, True, now=NOW)
    live.store.act_on_card(acted, now=NOW + 1, check_at=NOW + 600)
    assert counted(live) == set()


@pytest.mark.parametrize("urgent", [True, False])
def test_an_urgent_follow_up_counts_from_its_push_until_its_done(live, monkeypatch, urgent):
    monkeypatch.setattr(pulse.hours, "busy", lambda home, now: None)
    now = time.time()
    item_id = promise(live)
    check_now(live, llm_saying(decision="tell", news="It's done.", why="the chat says so", when="any", urgent=urgent),
              now=now + followup.FIRST_CHECK_S + 1)
    row = live.store.followup(item_id)
    assert (followup.followup_timing(row).get("urgent") is True) is urgent
    # The push says so before its card is made...
    assert pulse._push_due({"kind": pulse.FOLLOWUP, "item_id": f"0000beef-f{item_id}"}) == {"pulse_due": int(urgent)}
    # ...and the card once it's told says the same, never a second one.
    followup._told(live.store, live.store.item(item_id), row, now, "push", live.home)
    assert len(due.due_cards(live.store, UTC, now)) == int(urgent)
    assert pulse._push_due({"kind": pulse.FOLLOWUP, "item_id": f"0000beef-f{item_id}"}) == {"pulse_due": int(urgent)}
    assert control.feed(live.store, live.home)["due"] == int(urgent)


def test_a_reports_push_counts_what_it_brings_up_once(live):
    known = about(live, "2026-10-27")
    item = live.store.card(known)["item_id"]
    picks = [{"item_id": item, "kind": "commitment", "band": "soon", "level": "push"},  # its card is up already
             {"item_id": None, "kind": "reminder", "band": "today", "level": "screen"},
             {"item_id": None, "kind": "reminder", "band": "today", "level": "brief"},  # held
             {"item_id": None, "kind": "interest", "band": "undated", "level": "push"}]
    assert due.count_with(live.store, UTC, NOW, picks=picks) == 2
    assert due.count_with(live.store, UTC, NOW, picks=picks[1:], closing=[known]) == 1  # the list closes it


def test_a_reports_push_doesnt_count_an_update_as_a_second_card(live):
    now = time.time()
    card(live, topic="reminder", band="today", subject="reminder:r1", created_at=now)
    pick = {"item_id": None, "kind": "reminder", "band": "today", "level": "push", "subject": "reminder:r1",
            "pick": pulse.pulse_picks.dumps({"shape": "note"})}
    assert due.count_with(live.store, UTC, now, picks=[pick]) == 1
    assert due.count_with(live.store, UTC, now, picks=[{**pick, "subject": "reminder:r2"}]) == 2


def test_a_reports_update_counts_the_card_as_it_leaves_it(live):
    now = time.time()
    today = commitment(live, "The user will do it today.", due=datetime.now(timezone.utc).date().isoformat(), due_at=now,
                       words="I'll do it today")
    plain = card(live, topic="other", band="undated", created_at=now)
    reminder = card(live, topic="reminder", band="today", created_at=now)
    assert counted(live, now) == {reminder}

    def update(target, subject):
        look = {"shape": "note", "incident": {"card": pulse.pulse_picks.card_id_text(target)}}
        return {"item_id": None, "kind": "other", "band": "undated", "level": "screen", "subject": subject,
                "pick": pulse.pulse_picks.dumps(look)}

    # A card with no subject takes the pick's: something due now...
    assert due.count_with(live.store, UTC, now, picks=[update(plain, f"item:{today}")]) == 2
    # ...or an event on the calendar.
    assert due.count_with(live.store, UTC, now, picks=[update(reminder, "event:e1:2026-10-27")]) == 0


def test_a_reports_plain_line_counts_as_the_card_it_makes(live):
    now = time.time()
    today = datetime.now(timezone.utc).date().isoformat()
    resting = about(live, today, created_at=now - 3 * 86400)
    item = live.store.card(resting)["item_id"]
    line = {"item_id": item, "kind": "commitment", "band": "today", "level": "screen"}
    assert due.count_with(live.store, UTC, now, picks=[line]) == 1  # one thing, one card
    pulse.learning.dismiss(live.store, resting, True, now=now, rest_until=now + 86400)
    assert due.count_with(live.store, UTC, now) == 0
    assert due.count_with(live.store, UTC, now, picks=[line]) == 1  # new, whatever rests
    card(live, topic="reminder", band="today", subject="reminder:r1", created_at=now)
    found = {"item_id": None, "kind": "reminder", "band": "today", "level": "screen", "subject": "reminder:r1"}
    assert due.count_with(live.store, UTC, now, picks=[found]) == 2
    # Its card keeps no subject, so its kind says what it is.
    assert due.count_with(live.store, UTC, now, picks=[{**found, "kind": "other"}]) == 1
    # One about something closed since is about nothing remembered.
    live.store.close_item(item, status="done", closed_by="test")
    assert due.count_with(live.store, UTC, now, picks=[{**line, "band": "days"}]) == 1


def test_a_card_rated_not_useful_stops_counting(live):
    rated, early = about(live, "2026-10-27"), about(live, "2026-10-27")
    pulse.learning.rate(live.store, rated, "down", "too_late", now=NOW)
    pulse.learning.rate(live.store, early, "down", pulse.store.WRONG_TIME, now=NOW)
    assert counted(live) == {early}
    item = live.store.item(live.store.card(rated)["item_id"])
    assert due.count_with(live.store, UTC, NOW, item=item, timing={}) == 2  # its follow-up's card counts again


def test_what_a_card_is_about_says_whether_it_counts(live):
    item = commitment(live, "The user will do it.", due="2026-10-27", due_at=NOW, words="I'll do it")
    tied = card(live, topic="other", band="undated", subject=f"item:{item}")
    reminder = card(live, topic="other", band="today", subject="reminder:r1")
    assert counted(live) == {tied, reminder}


def test_a_follow_up_about_something_moved_meanwhile_goes_by_its_new_day(live):
    old = live.store.item(live.store.card(about(live, "2026-10-27"))["item_id"])
    live.store.move_item(old["id"], due="2026-11-03", due_at=NOW + 7 * 86400, text="Later", now=NOW)
    assert due.count_with(live.store, UTC, NOW, item=old, timing={"urgent": True}) == 0


def test_a_place_reached_for_a_card_done_meanwhile_adds_nothing(live):
    held = card(live, topic="reminder", band="soon", level=pulse.store.MOMENT)
    pulse.learning.done(live.store, held, True, now=NOW)
    assert due.count_with(live.store, UTC, NOW, place=live.store.card(held)) == 0


def test_a_places_push_counts_the_reminder_it_brings_up(live):
    held = card(live, topic="reminder", band="soon", level=pulse.store.MOMENT)
    assert counted(live) == set()
    assert due.count_with(live.store, UTC, NOW, place=live.store.card(held)) == 1


def test_a_calendar_event_never_counts_whatever_its_kind(live):
    card(live, topic="reminder", band="soon", subject="event:e1:2026-10-27")
    step = card(live, topic="next", band="soon", subject="after:event:e1")
    assert counted(live) == {step}


def test_a_thing_the_calendar_moved_stops_counting(live):
    moved = about(live, "2026-10-27")
    item = live.store.card(moved)["item_id"]
    live.store.close_item(item, status="reminded", closed_by="test")
    assert counted(live) == {moved}
    live.store.move_item(item, due="2026-11-03", due_at=NOW + 7 * 86400, text="Later", now=NOW)
    assert counted(live) == set()


def test_a_follow_up_still_on_its_way_doesnt_make_an_older_card_urgent(live):
    item = commitment(live)
    card(live, item_id=item)
    live.store.decide_followup(item, decision="tell", news="n", why="", checks=1, next_check_at=NOW + 60, now=NOW,
                               timing={"urgent": True})
    assert counted(live) == set()


def test_the_morning_briefs_push_counts_the_held_cards_it_brings(live):
    today = datetime.now(timezone.utc)
    held = about(live, today.date().isoformat(), level="brief")
    about(live, (today - timedelta(days=1)).date().isoformat(), level="brief")
    live.store.set("time_zone", "UTC")
    live.store.set(pulse.brief.PENDING, {"item_id": "b1", "ids": [held]})
    assert pulse._push_due({"kind": pulse.BRIEF, "item_id": "b1"}) == {"pulse_due": 1}
    assert pulse._push_due({"kind": pulse.BRIEF, "item_id": "b2"}) == {"pulse_due": 0}


def test_a_push_goes_without_the_count_when_the_store_cant_be_read(live, monkeypatch):
    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pulse, "open_store", locked)
    assert pulse._push_due({"kind": pulse.BRIEF, "item_id": "b1"}) == {}
