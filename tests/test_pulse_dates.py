"""Dates that come back every year (pulse_dates) and the daily look ahead
(pulse_ahead): designs/pulse-dates.md."""

import re
import sqlite3
import sys
import threading
import time
import types
from datetime import date, datetime, timedelta, timezone

import pytest

from test_pulse import SID, ROOT, _load, cli, control, memory, pulse, report, store
from test_pulse_followup import followup, live  # noqa: F401
from test_pulse_hours import phone_home
from test_phone import _batch, _event, _sharing

dates = _load("conduit_push.pulse_dates", ROOT / "pulse_dates.py")
ahead = _load("conduit_push.pulse_ahead", ROOT / "pulse_ahead.py")
candidates = _load("conduit_push.pulse_candidates", ROOT / "pulse_candidates.py")
learning = _load("conduit_push.pulse_learning", ROOT / "pulse_learning.py")
UTC = report.zone_for("UTC")
SAM = {"id": "p_sam", "name": "Sam Taylor", "nickname": "Sam", "relation": "wife", "birthday": "1986-10-28"}
ALEX = {"id": "p_alex", "name": "Alex Kim", "relation": "boss"}


def at(day, hour=0, minute=0, month=10):
    return datetime(2026, month, day, hour, minute, tzinfo=timezone.utc).timestamp()


def picked(home, *people, events=None):
    """A phone synced on 14 October sharing ``people`` (Settings > Calendar &
    phone > People) and test_phone's calendar, plus ``events``."""
    batch = _batch()
    extra = {"events": {**batch["events"], "upsert": batch["events"]["upsert"] + list(events or [])}}
    return phone_home(home, sharing=_sharing(contacts=True), contacts=list(people), **extra)


def said(live, item, when, chat="work"):
    """``item`` as memory keeps it from the next line of ``chat``; its id."""
    mark = live.store.watermark("", chat)
    after = mark["message_id"] if mark else 0
    ids = live.store.advance("", chat, message_id=after + 1, at=when, after_id=after, items=[{
        "explicit": 1, "due": "", "due_at": None, "message_id": after + 1, "mentioned_at": when, **item}])
    return ids[0] if ids else None


def fact(live, text, evidence, every_year, occasion, *, said_at=None):
    return said(live, {"kind": "fact", "text": text, "evidence": evidence, "every_year": every_year,
                       "occasion": occasion}, at(1, 12, month=9) if said_at is None else said_at)


def looking(live):
    live.store.set("time_zone", "UTC")
    live.store.set("brief_time", "07:00")
    live.store.set("look_ahead", True)


class Model:
    """The look ahead's model: the queued replies in turn (an exception is
    raised), keeping what it was asked."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.asked = []

    def __call__(self, instructions, text, schema=None):
        self.asked.append((instructions, text))
        reply = self.replies.pop(0) if self.replies else {"dates": [], "ahead": []}
        if isinstance(reply, Exception):
            raise reply
        return reply, 50


def look(live, now, model=None, *, budget=100_000):
    done = {}
    ahead.run(live.store, live.home, model or Model(RuntimeError("no model")), zone=UTC, now=now,
              still_leader=lambda: True, budget=budget, done=done)
    return done


def last_run(live):
    return live.store.run_candidates(live.store.get(ahead.LAST)["run"])


# The dates ---------------------------------------------------------------------

def test_a_yearly_date_comes_round_every_year_with_its_lead_times():
    assert dates.parse("03-08") == dates.parse("--03-08") == (None, 3, 8)
    assert dates.parse("1986-03-08") == (1986, 3, 8)
    assert dates.parse("1987-02-29") == (None, 2, 29)  # no 29 February that year: the year goes, the day stays
    assert dates.parse("1850-03-08") == (None, 3, 8)
    for bad in ("02-30", "13-01", "3-8", "", None, 38, "2026-10-14T00:00"):
        assert dates.parse(bad) is None
    today = date(2026, 10, 14)
    assert dates.next_on(10, 14, today) == today and dates.next_on(10, 13, today) == date(2027, 10, 13)
    assert dates.next_on(2, 29, today) == date(2027, 2, 28)  # the 28th in other years
    assert dates.next_on(2, 29, date(2027, 3, 1)) == date(2028, 2, 29)
    sam = dates.Yearly("person:p_sam", dates.BIRTHDAY, 10, 28, 1986, who="Sam", relation="wife")
    trip = dates.Yearly("fact:4", dates.OTHER, 10, 28, None, item={"text": "The user's annual trip to Kyoto.",
                                                                  "evidence": "we go to Kyoto every 28 October"})
    due = lambda found, day: [(entry.days, entry.stage) for entry in dates.coming([found], date(2026, 10, day))]
    assert due(sam, 13) == []  # over two weeks out
    assert [due(sam, day) for day in (14, 26, 27, 28)] == [[(14, "ahead")], [(2, "ahead")], [(1, "eve")], [(0, "day")]]
    assert [due(trip, day) for day in (14, 26, 27, 28)] == [[(14, "")], [(2, "")], [(1, "eve")], [(0, "day")]]
    [entry] = dates.coming([sam], date(2026, 10, 14))
    assert entry.years == 40 and entry.ref == "date:person:p_sam:2026-10-28:ahead"
    assert dates.line(entry) == "Sam's birthday is coming up on Wednesday 28 October (turning 40)."
    assert dates.why(entry) == ("Sam (wife) is one of the people you picked in Settings. Pulse brings up birthdays "
                                "and anniversaries two weeks ahead, the day before and on the day.")
    [eve] = dates.coming([sam], date(2026, 10, 27))
    assert dates.line(eve) == "Sam's birthday is tomorrow, Wednesday 28 October (turning 40)."
    [day] = dates.coming([trip], date(2026, 10, 28))
    assert dates.line(day) == "Coming up today, as you said: “we go to Kyoto every 28 October”"
    assert dates.why(day, "1 September 2026") == ("You said it on 1 September 2026. Pulse brings up dates that come "
                                                  "back every year the day before and on the day.")
    wedding = dates.Yearly("fact:5", dates.ANNIVERSARY, 11, 3, 2025, item={"text": "x", "evidence": "y"})
    assert dates.years_words(dates.coming([wedding], date(2026, 11, 2))[0]) == " (1 year)"
    assert dates.words("2016-06-03") == "3 June, since 2016" and dates.words("06-03") == "3 June"


def test_the_next_lead_time_skips_the_ones_already_decided():
    sam = dates.Yearly("person:p_sam", dates.BIRTHDAY, 10, 28, None, who="Sam")
    today = date(2026, 10, 14)
    refs = dates.refs_round(sam, today)
    assert dates.next_due(sam, today) == (today, dates.AHEAD)
    assert dates.next_due(sam, date(2026, 10, 1)) == (today, dates.AHEAD)
    assert dates.next_due(sam, today, refs[:1]) == (date(2026, 10, 27), dates.EVE)
    assert dates.next_due(sam, date(2026, 10, 27), refs[:2]) == (date(2026, 10, 28), dates.DAY)
    assert dates.next_due(sam, date(2026, 10, 28), refs) == (date(2027, 10, 14), dates.AHEAD)


def test_a_birthday_said_in_a_chat_and_a_picked_persons_count_once(live):
    picked(live.home, SAM, ALEX)
    birthday = fact(live, "Sam's birthday is 28 October.", "Sam's birthday is the 28th of October", "10-28", "birthday")
    wedding = fact(live, "The user's wedding anniversary is 3 November.", "we married on 3 November 2016",
                   "2016-11-03", "anniversary")
    found = dates.yearly(live.store, live.home)
    assert [(entry.key, entry.occasion, entry.year) for entry in found] == [
        ("person:p_sam", "birthday", 1986), (f"fact:{wedding}", "anniversary", 2016)]
    assert found[0].what == "Sam's birthday" and found[0].relation == "wife"
    assert f"fact:{birthday}" not in [entry.key for entry in found]
    assert dates.people(live.home / "nothing") == []  # no phone synced
    # A date kept from a profile Pulse doesn't read is left out (issue 3241).
    with sqlite3.connect(live.store.path) as conn:
        conn.execute("UPDATE items SET profile='work' WHERE id=?", (wedding,))
    assert len(dates.yearly(live.store, live.home)) == 2
    live.store.set("report_excluded", ["work"])
    assert [entry.key for entry in dates.yearly(live.store, live.home)] == ["person:p_sam"]
    live.store.set("report_excluded", ["side"])
    assert len(dates.yearly(live.store, live.home)) == 2
    live.store.set("report_profiles", "this")
    assert [entry.key for entry in dates.yearly(live.store, live.home)] == ["person:p_sam"]


def lunar(*days, **more):
    return {"kind": "birthday", "calendar": "chinese", "month": 11, "day": 25, "occurrences": list(days), **more}


LUKE = {"id": "p_luke", "name": "Luke Zhu", "birthday": "1993-01-07",
        "dates": [lunar("2027-01-02", "2027-12-22", year=1992),
                  {"kind": "anniversary", "calendar": "gregorian", "month": 2, "day": 29, "year": 2016}]}


def test_a_picked_persons_shared_dates_come_round(live):
    picked(live.home, LUKE)
    birthday, chinese, wedding = dates.people(live.home)
    assert birthday.what == "Luke Zhu's birthday" and birthday.key == "person:p_luke"
    # The days the phone worked out, never the Chinese month and day read as Gregorian ones.
    [entry] = dates.coming([chinese], date(2026, 12, 19))
    assert (entry.on, entry.stage) == (date(2027, 1, 2), "ahead")
    # Named with its calendar, and with no age: its year isn't a Gregorian one.
    assert dates.line(entry) == "Luke Zhu's birthday in the Chinese calendar is coming up on Saturday 2 January."
    assert dates.next_due(chinese, date(2026, 12, 19)) == (date(2026, 12, 19), dates.AHEAD)
    # Past the days the phone sent, nothing is guessed.
    assert dates.when_next(chinese, date(2027, 12, 23)) is None and dates.coming([chinese], date(2027, 12, 23)) == []
    assert dates.refs_round(chinese, date(2027, 12, 23)) == []
    decided = dates.refs_round(chinese, date(2027, 12, 22))
    assert dates.next_due(chinese, date(2027, 12, 22), decided) is None
    # A Gregorian anniversary counts its years, on 28 February out of a leap year.
    [entry] = dates.coming([wedding], date(2027, 2, 28))
    assert dates.line(entry) == "Luke Zhu's anniversary is today (11 years)."


def test_shared_dates_never_come_up_twice_on_a_day(live):
    same = {**LUKE, "dates": [lunar("2027-01-07", "2027-12-22")]}
    alone = {"id": "p_mei", "name": "Mei", "dates": [lunar("2027-01-07")]}
    picked(live.home, same, alone)
    # Luke's two birthdays share 7 January 2027: one card for him, and Mei's own.
    found = dates.coming(dates.yearly(live.store, live.home), date(2027, 1, 7), days=0)
    assert [entry.date.key for entry in found] == ["person:p_luke", "person:p_mei:birthday:chinese:11-25"]
    [other] = [entry for entry in dates.people(live.home) if entry.who == "Luke Zhu" and entry.calendar]
    assert dates.when_next(other, date(2027, 1, 7)) == date(2027, 12, 22)


def test_every_day_shared_with_the_gregorian_birthday_leaves_nothing_to_guess(live):
    picked(live.home, {**LUKE, "dates": [lunar("2027-01-07")]})
    chinese = dates.people(live.home)[1]
    assert dates.when_next(chinese, date(2026, 11, 1)) is None


def test_an_anniversary_said_in_a_chat_and_a_picked_persons_count_once(live):
    picked(live.home, LUKE)
    fact(live, "Luke's wedding anniversary is 29 February", "my brother Luke's anniversary is 29 Feb", "02-29",
         "anniversary")
    other = fact(live, "Our anniversary is 25 November", "our anniversary is 25 November", "11-25", "anniversary")
    # The Chinese 11th month, 25th day isn't 25 November.
    assert [entry.key for entry in dates.yearly(live.store, live.home)][3:] == [f"fact:{other}"]


def test_the_dates_command_lists_a_date_over_a_year_out(live, capsys, monkeypatch):
    picked(live.home, {"id": "p_luke", "name": "Luke Zhu", "dates": [lunar("2028-02-09")]})
    monkeypatch.setattr(dates, "local_today", lambda zone, now: date(2026, 10, 14))
    assert cli._pulse_dates(live.store, live.home) == 0
    assert "Luke Zhu's birthday in the Chinese calendar (picked in Conduit): Wednesday 9 February 2028" in capsys.readouterr().out


def test_an_anniversary_that_isnt_the_picked_persons_stays(live):
    picked(live.home, {**LUKE, "relation": "brother"})
    ours = fact(live, "Our wedding anniversary is 29 February", "our anniversary is 29 Feb", "02-29", "anniversary")
    fact(live, "My brother's wedding anniversary is 29 February", "my brother's anniversary is 29 Feb", "02-29",
         "anniversary")
    assert [entry.key for entry in dates.yearly(live.store, live.home)][3:] == [f"fact:{ours}"]


WIFE = {"id": "p_mei", "name": "Mei Zhu", "relation": "wife",
        "dates": [{"kind": "anniversary", "calendar": "gregorian", "month": 6, "day": 12}]}


@pytest.mark.parametrize("text", [
    "My wife's sister's wedding anniversary is 12 June", "Mei Zhu’s two best friends’ anniversary is 12 June",
    "Mei's parents' anniversary is 12 June", "Our anniversary is 12 June",
    "My wife's sister-in-law's anniversary is 12 June", "The anniversary of my wife's sister is 12 June"])
def test_the_anniversary_of_someone_of_theirs_stays(live, text):
    picked(live.home, WIFE)
    kept = fact(live, text, text, "06-12", "anniversary")
    assert [entry.key for entry in dates.yearly(live.store, live.home)][1:] == [f"fact:{kept}"]


@pytest.mark.parametrize("text", [
    "My wife's anniversary is 12 June", "My wife's and my wedding anniversary is 12 June",
    "The user's wedding anniversary with Mei is 12 June", "Mei Zhu's work anniversary is 12 June",
    "My wife's sister's friend told Mei her anniversary is 12 June"])
def test_the_picked_persons_own_anniversary_counts_once(live, text):
    picked(live.home, WIFE)
    fact(live, text, text, "06-12", "anniversary")
    assert len(dates.yearly(live.store, live.home)) == 1


def test_an_accented_name_ends_where_a_word_does(live):
    picked(live.home, {**WIFE, "name": "Sofía Ruiz"})
    fact(live, "Sofía's anniversary is 12 June", "hers", "06-12", "anniversary")
    hers = fact(live, "Sofía's sister's anniversary is 12 June", "her sister's", "06-12", "anniversary")
    assert [entry.key for entry in dates.yearly(live.store, live.home)][1:] == [f"fact:{hers}"]


def test_a_birthday_left_out_for_someone_elses_still_comes_in_its_own_calendar(live):
    picked(live.home, {"id": "p_alice", "name": "Alice", "dates": [lunar("2027-06-12")]},
           {"id": "p_bob", "name": "Bob", "birthday": "--06-12"})
    fact(live, "Alice's birthday is 12 June", "Alice's birthday", "06-12", "birthday")
    alice = next(entry for entry in dates.yearly(live.store, live.home) if entry.who == "Alice")
    assert alice.occurrences == (date(2027, 6, 12),)


def test_an_anniversary_in_another_calendar_isnt_said_twice_the_year_it_falls_on_the_days_that_was_said(live):
    shared = {**lunar("2027-06-12", "2028-06-30"), "kind": "anniversary"}
    picked(live.home, {**WIFE, "dates": [shared]})
    said_so = fact(live, "My wife's anniversary is 12 June", "my wife's anniversary", "06-12", "anniversary")
    # Another's on the day of the next one takes nothing from hers.
    other = fact(live, "My wife's sister's anniversary is 30 June", "her sister's", "06-30", "anniversary")
    found = dates.yearly(live.store, live.home)
    assert [entry.date.key for entry in dates.coming(found, date(2027, 6, 12), days=0)] == [f"fact:{said_so}"]
    assert dates.when_next(found[0], date(2027, 6, 1)) == date(2028, 6, 30)
    assert {entry.key for entry in found[1:]} == {f"fact:{said_so}", f"fact:{other}"}


def test_two_anniversaries_on_a_day_are_two_and_one_that_cant_be_read_is_none(live):
    day = {"kind": "anniversary", "calendar": "gregorian", "month": 6, "day": 12}
    picked(live.home, {"id": "p_luke", "name": "Luke Zhu", "dates": [{**day, "year": 2015}, {**day, "year": 2020},
                                                                     {**day, "year": 1413}]})
    found = dates.coming(dates.people(live.home), date(2027, 6, 12), days=0)
    assert len({entry.ref for entry in found}) == 3
    assert sorted(dates.years_words(entry) for entry in found) == ["", " (12 years)", " (7 years)"]
    person = {"id": "p_luke", "dates": [{"kind": "birthday"}, "x", lunar("not a day"), {**day, "year": 2015}]}
    assert [entry.year for entry in dates._shared_dates(person, "Luke", "", None)] == [2015]


@pytest.mark.parametrize("name, words", [
    ("", ""), ("hebrew", " in the Hebrew calendar"), ("islamic-umalqura", " in the Islamic calendar"),
    ("tamil", " in another calendar")])
def test_a_calendar_in_words(name, words):
    assert dates.calendar_words(name) == words


# Memory ------------------------------------------------------------------------

def test_a_fact_about_a_yearly_date_stays_open_and_said_again_picks_up_its_date(live):
    now = time.time()
    old = said(live, {"kind": "fact", "text": "The user's mum's birthday is 3 March.",
                      "evidence": "Mum's birthday is 3 March", "due": "2027-03-03", "due_at": now - 10 * 86400},
               now - 90 * 86400)
    # Said again with its yearly date: it no longer has a due date, so it never expires.
    said(live, {"kind": "fact", "text": "x", "evidence": "y", "same_as": old, "every_year": "03-03",
                "occasion": "birthday"}, now)
    item = live.store.item(old)
    assert (item["every_year"], item["occasion"], item["due"], item["due_at"]) == ("03-03", "birthday", "", None)
    live.store.expire_items(due_before=now + 400 * 86400, now=now)
    assert live.store.item(old)["status"] == "open"
    assert [entry["id"] for entry in live.store.yearly_facts()] == [old]
    # A repeat that gives it a date once ("the party's on the 6th") leaves it yearly, with no date to expire on.
    said(live, {"kind": "fact", "text": "x", "evidence": "y", "same_as": old, "due": "2027-03-06",
                "due_at": now + 30 * 86400}, now + 1)
    item = live.store.item(old)
    assert (item["every_year"], item["due"], item["due_at"], item["mentioned_at"]) == ("03-03", "", None, now + 1)
    live.store.expire_items(due_before=now + 400 * 86400, now=now)
    assert live.store.item(old)["status"] == "open"
    # Done on a card drawn from it marks the card: the date comes round again.
    [card] = live.store.add_cards([{"kind": learning.NOTICED, "level": "screen", "item_id": old, "news": "n",
                                    "created_at": now}])
    assert live.store.mark_done(card, old, closed_by=learning.DONE_BY, now=now)
    assert live.store.item(old)["status"] == "open" and live.store.done_marks([card])
    assert f"#{old} [fact] The user's mum's birthday is 3 March. (every year on 3 March) " \
        in report.remembered(live.store, UTC, now)
    # `pulse memory` and What Pulse remembers in the app say so too.
    assert memory.describe(live.store.item(old), UTC).startswith(
        f"#{old} The user's mum's birthday is 3 March. (every year on 3 March)\n")
    [listed] = [entry for entry in control.items(live.store) if entry["id"] == old]
    assert (listed["every_year"], listed["occasion"], listed["due"]) == ("03-03", "birthday", "")


# The look ahead ----------------------------------------------------------------

def test_it_runs_once_a_day_from_an_hour_before_the_brief_and_not_while_quiet(live):
    looking(live)
    assert not ahead.due(live.store, UTC, at(14, 5, 59)) and ahead.due(live.store, UTC, at(14, 6))
    live.store.set(ahead.DAY_KEY, "2026-10-14")
    assert not ahead.due(live.store, UTC, at(14, 9)) and ahead.due(live.store, UTC, at(15, 6))
    assert ahead.due(live.store, UTC, at(14, 9), asked=True)  # `pulse ahead now`
    live.store.set("quiet_days", [3])  # Thursdays
    assert not ahead.due(live.store, UTC, at(15, 6)) and ahead.due(live.store, UTC, at(16, 6))
    assert ahead.due(live.store, UTC, at(15, 6), asked=True)  # asked, it goes while quiet, as an asked report does
    live.store.set("look_ahead", False)
    assert not ahead.due(live.store, UTC, at(16, 6)) and not ahead.due(live.store, UTC, at(16, 6), asked=True)


def test_a_birthday_two_weeks_out_comes_up_in_codes_words_without_a_model(live):
    looking(live)
    picked(live.home, SAM, ALEX)
    done = look(live, at(14, 6, 30))
    [card] = live.store.cards()
    assert (card["kind"], card["level"], card["topic"], card["item_id"], card["chat_id"]) == (
        learning.NOTICED, "brief", "date", None, "")
    assert card["news"] == "Sam's birthday is coming up on Wednesday 28 October (turning 40)."
    assert card["title"] == card["news"] and card["why"].startswith("Sam (wife) is one of the people you picked")
    [row] = last_run(live)
    assert (row["origin"], row["decision"], row["floor"], row["card_id"], row["ref"]) == (
        candidates.DATE, candidates.SURFACED, 1, card["id"], "date:person:p_sam:2026-10-28:ahead")
    last = live.store.get(ahead.LAST)
    assert (last["dates"], last["picked"], last["held"], last["error"]) == (1, 1, True, "RuntimeError")
    assert done["failed"] == 1 and done["tokens"] > 0
    # Just made: the held check reads it hours on, not in the same run.
    assert followup._times(live.store.get(followup.HELD_CHECKED)) == {str(card["id"]): at(14, 6, 30)}
    assert live.store.get(ahead.DAY_KEY) == "2026-10-14"
    # Each lead time comes up once: not again the next day, then the day before and on the day.
    look(live, at(15, 6, 30))
    assert len(live.store.cards()) == 1
    look(live, at(27, 6, 30))
    look(live, at(28, 6, 30))
    news = [card["news"] for card in live.store.cards()]
    assert news[:2] == ["Sam's birthday is today (turning 40).",
                        "Sam's birthday is tomorrow, Wednesday 28 October (turning 40)."]


def test_a_birthday_in_another_calendar_gets_one_card_per_lead_time_with_its_calendar_named(live):
    looking(live)
    picked(live.home, {**ALEX, "dates": [lunar("2026-10-28", "2027-10-18")]})
    model = Model(RuntimeError("no model"))
    look(live, at(14, 6, 30), model)
    assert "D1 [birthday] Alex Kim's birthday in the Chinese calendar (boss, one of the people" in model.asked[0][1]
    for day in (15, 27, 28, 29):
        look(live, at(day, 6, 30))
    assert [card["news"] for card in live.store.cards()] == [
        "Alex Kim's birthday in the Chinese calendar is today.",
        "Alex Kim's birthday in the Chinese calendar is tomorrow, Wednesday 28 October.",
        "Alex Kim's birthday in the Chinese calendar is coming up on Wednesday 28 October."]
    [row] = [row for row in last_run(live) if row["ref"]] or [{"ref": None}]
    assert row["ref"] is None  # nothing left to say the day after


def test_a_date_the_model_answers_without_words_comes_up_in_codes(live):
    looking(live)
    picked(live.home, SAM)
    look(live, at(14, 6, 30), Model({"dates": [{"ref": "D1", "bring_up": True, "line": 42},
                                               {"ref": "D1", "line": "Twice."}], "ahead": "none"}))
    [card] = live.store.cards()
    assert card["news"] == "Sam's birthday is coming up on Wednesday 28 October (turning 40)."
    [row] = last_run(live)
    assert (row["decision"], row["value"], row["text"]) == (candidates.SURFACED, 4, card["news"])
    assert live.store.get(ahead.LAST)["error"] == ""


def test_the_model_words_the_dates_and_adds_what_needs_getting_ready_for(live):
    looking(live)
    kyoto = _event("e_kyoto", title="Kyoto", all_day=True, start="2026-10-24T00:00:00+01:00",
                   end="2026-11-01T00:00:00+00:00", location=None, lat=None, lon=None, notes=None, attendees=[])
    picked(live.home, SAM, events=[kyoto])
    wedding = fact(live, "The user's wedding anniversary is 21 October.", "we married on 21 October 2016",
                   "2016-10-21", "anniversary")
    now = at(14, 6, 30)
    suit = said(live, {"kind": "commitment", "text": "The user will pick up the suit before the trip.",
                       "evidence": "pick up the suit before Kyoto", "due": "2026-10-23", "due_at": at(23, 23, 59)},
                now - 3600)
    model = Model({"dates": [
        {"ref": "D2", "bring_up": True, "value": 5, "skip": "minor", "line": "Sam turns 40 on Wednesday 28 October."},
        {"ref": "D1", "bring_up": False, "skip": "done", "line": "Your anniversary is next Wednesday."}],
        "ahead": [
        {"kind": "date", "bring_up": True, "value": 4, "line": "Kyoto starts Saturday 24 October: time to pack.",
         "why": "Your calendar has Kyoto from Saturday.", "due": "2026-10-24", "source": "calendar", "area": "travel",
         "shape": "date", "facts": {"day": "2026-10-24", "what": "Kyoto"}},
        {"kind": "commitment", "bring_up": True, "value": 4, "line": "Pick up the suit before Kyoto.",
         "why": "You said you would.", "ref": f"#{suit}", "shape": "due", "facts": {"due": "2026-10-23"}},
        {"kind": "other", "bring_up": True, "value": 4, "line": ""}]})
    done = look(live, now, model)
    [(instructions, text)] = model.asked
    assert '"dates"' in instructions and text.startswith("Pulse look ahead.")
    assert ('D1 [anniversary] The user\'s wedding anniversary is 21 October. (the user said: "we married on 21 '
            'October 2016", 1 Sep 2026): Wednesday 21 October, in 7 days (10 years).') in text
    assert ("D2 [birthday] Sam's birthday (wife, one of the people the user picked in Conduit): Wednesday 28 "
            "October, in 14 days (turning 40). Bring it up today: two weeks ahead.") in text
    assert re.search(r"\n- v\d+ Sat 24 Oct, all day, to Sat 31 Oct: Kyoto \(\w+ calendar\)\n", text)
    # 15:00 London time, told in the look ahead's own zone (UTC here), as its header and its days are.
    assert re.search(r"\n- v\d+ Fri 16 Oct 14:00 \(event set in Europe/London\): Dentist \(\w+ calendar\)\n", text)
    # 09:00 London, told in the look ahead's zone (UTC) and where it was set (notifier#1159).
    assert "- r1 Buy milk (due Thu 15 Oct 08:00, set in UTC+01:00)" in text and "File taxes" not in text  # due after the two weeks
    assert f"#{suit} [commitment] The user will pick up the suit before the trip. (due 2026-10-23)" in text
    assert f"#{wedding} " not in text.split("## What Pulse remembers")[-1]  # the dates' own section has it
    assert done == {"tokens": 50, "checks": 1}
    cards = {card["news"]: card for card in live.store.cards()}
    # "minor" isn't a reason to leave a birthday out: it's still a floor, in the model's words.
    assert set(cards) == {"Sam turns 40 on Wednesday 28 October.", "Kyoto starts Saturday 24 October: time to pack.",
                          "Pick up the suit before Kyoto."}
    birthday = cards["Sam turns 40 on Wednesday 28 October."]
    assert birthday["level"] == "brief" and birthday["why"].startswith("Sam (wife) is one of the people")
    trip = cards["Kyoto starts Saturday 24 October: time to pack."]
    assert (trip["item_id"], trip["topic"], trip["why"]) == (None, "date", "Your calendar has Kyoto from Saturday.")
    reminder = cards["Pick up the suit before Kyoto."]
    assert (reminder["item_id"], reminder["chat_id"], reminder["topic"]) == (suit, "work", "commitment")
    rows = {row["text"]: row for row in last_run(live)}
    assert rows["Your anniversary is next Wednesday."]["decision"] == candidates.SKIPPED
    assert rows["Your anniversary is next Wednesday."]["ref"] == f"date:fact:{wedding}:2026-10-21:ahead"
    # What it left out is listed as the look ahead's, and comes up with Bring it up.
    [left] = [entry for entry in control.left_out(live.store, live.home, now=now)
              if entry["text"] == "Your anniversary is next Wednesday."]
    assert left["from"] == control.LOOK_AHEAD and left["decision"] == candidates.SKIPPED
    card = control.bring_up(live.store, left["id"], live.home, now=now)
    assert card["chat_id"] == "" and card["news"] == "Your anniversary is next Wednesday."


def test_a_fact_dates_card_points_at_the_chat_it_was_said_in_without_the_fact(live):
    looking(live)
    wedding = fact(live, "The user's wedding anniversary is 15 October.", "our anniversary is 15 October",
                   "10-15", "anniversary")
    look(live, at(14, 6, 30))
    [card] = live.store.cards()
    assert card["news"] == "Coming up tomorrow, Thursday 15 October, as you said: “our anniversary is 15 October”"
    assert (card["item_id"], card["chat_id"], card["message_id"], card["quote"]) == (
        None, "work", None, "our anniversary is 15 October")
    assert card["why"] == ("You said it on 1 September 2026. Pulse brings up birthdays and anniversaries two weeks "
                           "ahead, the day before and on the day.")
    # Learned about as a date, by its area, not by that chat.
    [row] = last_run(live)
    assert (row["chat_id"], row["place"], row["area"]) == ("", "area:personal", "personal")
    assert live.store.mark_done(card["id"], card["item_id"], closed_by=learning.DONE_BY, now=at(14, 7))
    assert live.store.item(wedding)["status"] == "open"


def test_after_the_brief_went_what_it_brings_up_goes_on_the_screen(live, monkeypatch):
    looking(live)
    # Today at noon: before 01:00 an hour back is yesterday, and today's brief still to come.
    now = datetime.combine(datetime.now(timezone.utc).date(), datetime.min.time(), timezone.utc).timestamp() + 12 * 3600
    monkeypatch.setattr(time, "time", lambda: now)
    live.store.set("brief_time", datetime.fromtimestamp(now - 3600, timezone.utc).strftime("%H:%M"))
    assert ahead.brief_ahead(live.store, UTC, now)  # within the brief's window, none sent yet
    live.store.add_attempt(attempt_id="b:1", item_id="b", attempt=1, kind=pulse.BRIEF, tag="t", text="x",
                           session_key=SID)
    assert not ahead.brief_ahead(live.store, UTC, now)  # one on its way
    live.store.update_attempt("b:1", state=store.DELIVERED)
    assert not ahead.brief_ahead(live.store, UTC, now)
    live.store.set("quiet_until", now + 86400)
    live.store.set("brief_time", datetime.fromtimestamp(now + 3600, timezone.utc).strftime("%H:%M"))
    assert not ahead.brief_ahead(live.store, UTC, now)  # quiet at its time: no brief today
    live.store.set("quiet_until", None)
    assert ahead.brief_ahead(live.store, UTC, now) or datetime.fromtimestamp(now + 3600, timezone.utc).day != \
        datetime.fromtimestamp(now, timezone.utc).day
    live.store.set("brief_time", datetime.fromtimestamp(now - 3600, timezone.utc).strftime("%H:%M"))
    today = datetime.fromtimestamp(now, timezone.utc).date()
    fact(live, "The user's anniversary.", "our anniversary is tomorrow", (today + timedelta(days=1)).strftime("%m-%d"),
         "anniversary")
    look(live, now)
    [card] = live.store.cards()
    assert card["level"] == "screen" and live.store.get(ahead.LAST)["held"] is False


def test_with_the_budget_spent_the_dates_still_come_up_and_nothing_is_asked(live):
    looking(live)
    picked(live.home, SAM)
    model = Model()
    done = look(live, at(27, 6, 30), model, budget=0)
    assert model.asked == [] and done == {}
    [card] = live.store.cards()
    assert card["news"] == "Sam's birthday is tomorrow, Wednesday 28 October (turning 40)."
    assert live.store.get(ahead.LAST)["error"] == "budget"


def test_nothing_ahead_asks_nothing_and_a_run_that_stops_leading_gives_the_day_back(live):
    looking(live)
    model = Model()
    look(live, at(14, 6, 30), model)
    assert model.asked == [] and live.store.cards() == [] and live.store.get(ahead.LAST)["run"] == ""
    picked(live.home, SAM)
    live.store.set(ahead.DAY_KEY, "2026-10-13")
    ahead.run(live.store, live.home, model, zone=UTC, now=at(14, 6, 30), still_leader=lambda: False, budget=1e9,
              done={})
    assert model.asked == [] and live.store.cards() == [] and live.store.get(ahead.DAY_KEY) == "2026-10-13"


def test_a_held_look_ahead_card_no_brief_took_goes_to_the_screen_at_midnight(live):
    looking(live)
    now = time.time()
    # Yesterday at 10:00, an hour before its brief: now less a day would put
    # a look after 23:00 before a brief on the next day, with none ahead.
    yesterday = datetime.combine(datetime.fromtimestamp(now, timezone.utc).date() - timedelta(days=1),
                                 datetime.min.time(), timezone.utc) + timedelta(hours=10)
    live.store.set("brief_time", (yesterday + timedelta(hours=1)).strftime("%H:%M"))
    fact(live, "The user's anniversary.", "our anniversary is tomorrow",
         (yesterday + timedelta(days=1)).strftime("%m-%d"), "anniversary")
    look(live, yesterday.timestamp())
    [card] = live.store.cards()
    held = live.store.add_cards([{"kind": "followup", "level": "brief", "news": "held",
                                  "created_at": yesterday.timestamp()}])
    assert card["level"] == "brief"
    live.store.set("brief_time", datetime.fromtimestamp(now + 10 * 3600, timezone.utc).strftime("%H:%M"))
    pulse.tick()
    assert live.store.card(card["id"])["level"] == "screen"
    assert live.store.card(held[0])["level"] == "brief"  # not the look ahead's: it waits for a brief


def test_the_memory_run_looks_ahead_once_a_day_on_the_follow_up_budget(live, monkeypatch):
    looking(live)
    live.store.set("memory", True)
    live.store.set("followups", False)
    now = time.time()
    live.store.set("brief_time", datetime.fromtimestamp(now + 1800, timezone.utc).strftime("%H:%M"))
    today = datetime.fromtimestamp(now, timezone.utc).date()
    fact(live, "The user's anniversary.", "our anniversary", (today + timedelta(days=1)).strftime("%m-%d"),
         "anniversary")
    asked = []
    monkeypatch.setattr(pulse.memory, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(pulse, "_memory_llm", lambda instructions, text, purpose="", route=None, schema=None: (
        asked.append(purpose), ({"dates": [], "ahead": []}, 70))[1])
    monkeypatch.setattr(pulse, "_leads", lambda pulse_store: True)
    if datetime.fromtimestamp(now + 1800, timezone.utc).date() != today:
        pytest.skip("the brief's time is tomorrow: the look ahead isn't due until an hour before it")
    pulse._memory_run(live.home, SID, now, threading.Event())
    assert asked == ["pulse look ahead"] and len(live.store.cards()) == 1
    day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
    assert live.store.get("followup_today") == {"day": day, "tokens": 70}
    assert live.store.get("followup_usage") == {"checks": 1, "tokens": 70, "failed": 0}
    pulse._memory_run(live.home, SID, now + 300, threading.Event())
    assert asked == ["pulse look ahead"]  # once a day
    live.store.set(ahead.REQUESTED, True)
    pulse._memory_run(live.home, SID, now + 600, threading.Event())
    assert asked == ["pulse look ahead"] * 2 and len(live.store.cards()) == 1  # asked again: the date came up already


# Settings and commands ---------------------------------------------------------

def test_the_look_ahead_is_a_setting_and_its_state(live):
    assert control.state(live.store, live.home)["look_ahead"] is False  # the tests keep it off the clock
    control.update(live.store, {"look_ahead": True}, live.home)
    assert live.store.get("look_ahead") is True and control.state(live.store, live.home)["look_ahead"] is True
    with pytest.raises(control.Refused):
        control.update(live.store, {"look_ahead": "yes"}, live.home)
    assert store.DEFAULTS["look_ahead"] is True


def test_the_commands_list_the_dates_and_run_the_look_ahead(live, capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_constants", types.SimpleNamespace(get_hermes_home=lambda: live.home))
    looking(live)
    live.store.set("memory", True)
    run = lambda action, value="": cli._pulse(types.SimpleNamespace(pulse_action=action, value=value, extra=""))
    assert run("dates") == 0
    assert "Pulse knows no dates that come back every year yet" in capsys.readouterr().out
    today = datetime.fromtimestamp(time.time(), UTC).date()
    soon = today + timedelta(days=20)
    item_id = fact(live, "The user's wedding anniversary.", "we married in 2016", f"2016-{soon:%m-%d}", "anniversary")
    assert run("dates") == 0
    out = capsys.readouterr().out
    years = soon.year - 2016
    assert (f"- The user's wedding anniversary. (remembered #{item_id}): {dates.day_words(soon)} {soon.year} "
            f"({years} years); comes up {dates.day_words(soon - timedelta(days=14))}, two weeks ahead") in out
    assert run("ahead", "off") == 0 and live.store.get("look_ahead") is False
    assert "The look ahead is off" in capsys.readouterr().out
    assert run("ahead", "now") == 1 and "Off: the look ahead" in capsys.readouterr().out
    assert run("dates") == 0 and "They come up with the look ahead. Look ahead: off" in capsys.readouterr().out
    assert run("ahead", "on") == 0 and live.store.get("look_ahead") is True
    assert run("ahead", "now") == 0
    assert live.store.get(ahead.REQUESTED) is True and live.store.get("memory_requested") is True
    capsys.readouterr()
    assert run("ahead") == 0 and "Look ahead: on; it hasn't run yet" in capsys.readouterr().out
    look(live, time.time())
    assert run("ahead") == 0
    out = capsys.readouterr().out
    assert "Look ahead: on; last ran " in out and "nothing brought up" in out
    assert run("ahead", "soon") == 2
    run("status")
    assert "Look ahead: on; last ran " in capsys.readouterr().out


def test_a_calendar_card_is_a_reminder_and_a_meeting_offers_join(tmp_path):
    """Eric, 2026-12-03: a meeting card's Do it had nothing to do, while a
    named step ("Check statement") on a date card is a real one."""
    teams = "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0?context=x"
    home = picked(tmp_path / "home", events=[
        _event("e_nal", title="NAL Combined Working Group", url="", location="Microsoft Teams Meeting",
               notes=f"Join the meeting now\n<{teams}>\nMeeting ID: 1"),
        _event("e_plain", title="Statement issued", url="", location="", notes="")])
    pulse_store = store.open_store(home)
    now = time.time()
    look = lambda actions: ('{"shape": "date", "facts": {"day": "2026-10-16"}, "line": "x", "actions": '
                            + actions + '}')
    meeting = pulse_store.add_card({"kind": "noticed", "level": "screen", "news": "NAL meeting is tomorrow.",
                                    "created_at": now, "subject": "event:e_nal:2026-10-16", "look": look("[]")})
    step = pulse_store.add_card({"kind": "noticed", "level": "screen", "news": "Statement is ready.",
                                 "created_at": now + 1, "subject": "event:e_plain:2026-10-16",
                                 "look": look('[{"label": "Check statement", "does": "ask", "say": "Check it"}]')})
    other = pulse_store.add_card({"kind": "noticed", "level": "screen", "news": "Something else.",
                                  "created_at": now + 2, "look": look("[]")})
    cards = {card["id"]: card for card in control.feed(pulse_store, home, looks=True)["cards"]}
    assert cards[meeting]["look"]["reminder"] is True
    assert cards[meeting]["look"]["actions"] == [{"label": "Join", "does": "open", "url": teams}]
    assert "reminder" not in cards[step]["look"]  # a named step stays
    assert [action["label"] for action in cards[step]["look"]["actions"]] == ["Check statement"]
    assert "reminder" not in cards[other]["look"]  # not from the calendar


def test_meeting_links_are_found_in_a_calendar_entry():
    picks = _load("conduit_push.pulse_picks", ROOT / "pulse_picks.py")
    assert picks.calendar_event_id("event:abc:def:2026-12-03") == "abc:def"
    assert picks.calendar_event_id("item:4") == ""
    assert picks.meeting_link({"location": "https://zoom.us/j/123456?pwd=x."}) == "https://zoom.us/j/123456?pwd=x"
    assert picks.meeting_link({"notes": "dial in: meet.google.com/abc-defg-hij or https://meet.google.com/abc-defg-hij"}) \
        == "https://meet.google.com/abc-defg-hij"
    assert picks.meeting_link({"url": "https://example.com/booking", "notes": "Room 4"}) == ""
