"""Pulse following the phone's calendar (pulse_calendar, notifier issue 1334):
an entry that moves takes its item with it, one that's cancelled or gone
calls it off, and the cards made from the old day are put away."""

import itertools
import types
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from test_pulse import ROOT, _load, control, pulse, store  # noqa: F401
from test_pulse_followup import CHAT, live  # noqa: F401 — the fixture
from test_phone import Phone, _batch, _event, _sharing, phone

calendar = _load("conduit_push.pulse_calendar", ROOT / "pulse_calendar.py")
followup = _load("conduit_push.pulse_followup", ROOT / "pulse_followup.py")
LONDON = ZoneInfo("Europe/London")  # the phone's (test_phone), and Pulse's here


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=LONDON).timestamp()


NOW = at("2026-11-10T12:00")


@pytest.fixture(autouse=True)
def every_pass(monkeypatch):
    monkeypatch.setattr(calendar, "_last", {})


@pytest.fixture
def handset(live):
    """The phone shares its calendar, 7 October to 13 December (test_phone's window)."""
    phone_store = phone.PhoneStore(live.home)
    device = Phone()
    device.accept(phone_store.register_key(device.key_request()))
    calls = itertools.count(1)

    def share(upsert=(), delete=(), calendars=None, **sharing):
        events = {"events": {"full": False, "upsert": list(upsert), "delete": list(delete)}} if upsert or delete else {}
        if calendars is not None:
            events["calendars"] = calendars
        phone_store.ingest(device.seal(_batch(f"batch-{next(calls):04d}", sharing=_sharing(**sharing), **events)))

    def full(upsert):
        """Every entry again, as the phone sends after it shares anew."""
        phone_store.ingest(device.seal(_batch(f"batch-{next(calls):04d}", sharing=_sharing(),
                                              events={"full": True, "from": "2026-10-07T00:00:00+01:00", "to": "2026-12-13T00:00:00+00:00",
                                                      "upsert": list(upsert), "delete": []})))

    share()
    return types.SimpleNamespace(store=phone_store, share=share, full=full)


def entry(event_id="e_appt", title="Dermatologist", start="2026-11-16T09:00", **changes):
    hour = int(start[11:13])
    return _event(event_id, title=title, start=f"{start}:00+00:00", end=f"{start[:11]}{hour + 1:02d}{start[13:]}:00+00:00",
                  location=None, lat=None, lon=None, notes=None, url=None, attendees=[], **changes)


def remembered(live, text="The user has a dermatologist appointment on Monday at 9am.", due="2026-11-16T09:00",
               evidence="I have the dermatologist Nov 16 at 9am", now=NOW - 3600, **more):
    mark = live.store.watermark("", CHAT)
    after = mark["message_id"] if mark else 0
    [item_id] = live.store.advance("", CHAT, message_id=after + 1, at=now, after_id=after, items=[{
        "kind": "commitment", "text": text, "evidence": evidence, "explicit": 1, "due": due,
        "due_at": at(due if "T" in due else due + "T00:00"), "message_id": after + 1, "mentioned_at": now, **more}])
    return item_id


def card_for(live, item_id, **more):
    return live.store.add_card({"kind": "followup", "item_id": item_id, "level": "push", "title": "Dermatologist",
                                "news": "Your appointment is Monday at 9 a.m.", "created_at": NOW - 600, **more})


def run(live, now=NOW):
    return calendar.reconcile(live.store, live.home, now, LONDON, force=True)


def done_by(live, card_id):
    return (live.store.done_marks([card_id]).get(card_id) or {}).get("done_by")


def test_an_item_links_to_the_one_entry_it_is_about(live, handset):
    handset.share([entry(), entry("e_other", "Lunch with Sam", "2026-11-16T12:00")])
    item_id = remembered(live)
    assert run(live) is True
    [link] = live.store.event_links().values()
    assert (link["item_id"], link["event_id"], link["title"], link["start_utc"]) == \
        (item_id, "e_appt", "Dermatologist", int(at("2026-11-16T09:00")))
    # Nothing moved: the item and its card stay as they are.
    card_id = card_for(live, item_id)
    run(live)
    assert live.store.current_item(item_id) == item_id and done_by(live, card_id) is None


@pytest.mark.parametrize("events", [
    [entry(start="2026-11-17T09:00")],                                      # another day
    [entry(start="2026-11-16T14:00")],                                      # the day, far from its time
    [entry(title="Standup")],                                               # nothing of its words
    [entry(recurring=True)],                                                # a repeating entry names many days
    [entry(status="canceled")],
    [entry(), entry("e_twin", "Dermatologist", "2026-11-16T10:00")],  # two it could be
])
def test_no_link_when_it_cant_tell(live, handset, events):
    handset.share(events)
    remembered(live)
    run(live)
    assert live.store.event_links() == {}


def test_only_what_memory_dated_from_a_chat_is_followed(live, handset):
    handset.share([entry()])
    live.store.add_asked_item({"profile": "", "chat_id": CHAT, "message_id": 1, "kind": "commitment",
                               "text": "See the dermatologist", "evidence": "@pulse the dermatologist monday 9",
                               "due": "2026-11-16T09:00", "due_at": at("2026-11-16T09:00"), "mentioned_at": NOW,
                               "asked": "chat"}, next_check_at=at("2026-11-16T09:00"), now=NOW)  # the user's own time
    remembered(live, place_words="clinic")   # waits for a place
    remembered(live, due="2026-11-08T09:00", evidence="the dermatologist was Nov 8")  # long past
    run(live)
    assert live.store.event_links() == {}


def test_a_day_only_item_links_to_an_all_day_entry_or_one_that_day(live, handset):
    handset.share([entry("e_rent", "Rent due", "2026-11-20T00:00", all_day=True)])
    item_id = remembered(live, "The user will pay the rent on the 20th.", "2026-11-20", "rent is due Nov 20")
    run(live)
    assert live.store.event_links()[item_id]["event_id"] == "e_rent"


def test_a_moved_entry_takes_the_item_and_puts_its_cards_away(live, handset):
    """The issue: Dec 7 at 9 moved to Dec 14 at 9:15, and the card kept the old Monday."""
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    card_id, resting = card_for(live, item_id), card_for(live, item_id)
    live.store.dismiss_card(resting, True, NOW, rest_until=NOW + 86400)  # Not now until tomorrow
    followup.schedule(live.store, NOW)
    # The phone sends the moved entry under a new id (its start is hashed into it).
    handset.share([entry("e_appt2", start="2026-11-23T09:15")], delete=["e_appt"])
    run(live)
    new_id = live.store.current_item(item_id)
    assert new_id != item_id
    moved = live.store.item(new_id)
    assert (moved["due"], moved["due_at"], moved["status"]) == ("2026-11-23T09:15", at("2026-11-23T09:15"), "open")
    assert moved["text"] == ("The user has a dermatologist appointment on Monday at 9am. "
                             "(moved on the calendar to 2026-11-23 09:15)")
    assert moved["evidence"] == "I have the dermatologist Nov 16 at 9am" and moved["chat_id"] == CHAT
    assert done_by(live, card_id) == "moved" and done_by(live, resting) == "moved"
    assert live.store.item(item_id)["status"] == "open"  # replaced, not closed
    assert live.store.followup(item_id)["next_check_at"] is None
    # Its checks go by the new time, and the link follows the entry.
    followup.schedule(live.store, NOW)
    assert live.store.followup(new_id)["next_check_at"] == followup.first_check(moved)
    assert list(live.store.event_links()) == [new_id]
    assert live.store.event_links()[new_id]["event_id"] == "e_appt2"
    # Moved again, the note about where it went is there once.
    handset.share([entry("e_appt3", start="2026-11-24T10:00")], delete=["e_appt2"])
    run(live)
    again = live.store.item(live.store.current_item(item_id))
    assert again["text"].count("moved on the calendar") == 1 and again["due"] == "2026-11-24T10:00"


def test_an_entry_that_keeps_its_id_moves_the_item_too(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    handset.share([entry(start="2026-11-16T11:30")])
    run(live)
    assert live.store.item(live.store.current_item(item_id))["due"] == "2026-11-16T11:30"


def test_an_item_reminded_of_already_gets_a_new_one_for_the_new_time(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    card_id = card_for(live, item_id)
    with live.store._connect() as conn:
        conn.execute("UPDATE items SET status='reminded', closed_by='pulse follow-up', closed_at=? WHERE id=?",
                     (NOW, item_id))
    handset.share([entry("e_appt2", start="2026-11-23T09:15")], delete=["e_appt"])
    run(live)
    [moved] = live.store.open_items("commitment")
    assert moved["due"] == "2026-11-23T09:15" and done_by(live, card_id) == "moved"


def test_a_cancelled_entry_calls_the_item_off(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    card_id = card_for(live, item_id)
    followup.schedule(live.store, NOW)
    handset.share([entry(status="canceled")])
    run(live)
    item = live.store.item(item_id)
    assert (item["status"], item["closed_by"]) == ("cancelled", "calendar: was cancelled or declined")
    assert done_by(live, card_id) == "calendar"
    assert live.store.followup(item_id)["next_check_at"] is None and live.store.event_links() == {}


def test_an_entry_gone_is_called_off_only_once_it_stayed_away(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    card_id = card_for(live, item_id)
    handset.share(delete=["e_appt"])
    run(live)
    assert live.store.item(item_id)["status"] == "open" and done_by(live, card_id) is None  # a sync can land in parts
    run(live, NOW + calendar.MISSING_S - 1)
    assert live.store.item(item_id)["status"] == "open"
    run(live, NOW + calendar.MISSING_S)
    assert live.store.item(item_id)["closed_by"] == "calendar: is gone" and done_by(live, card_id) == "calendar"


def test_an_entry_back_after_a_sync_in_parts_changes_nothing(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    handset.share(delete=["e_appt"])
    run(live)
    handset.share([entry()])
    run(live, NOW + calendar.MISSING_S + 1)
    assert live.store.item(item_id)["status"] == "open"
    handset.share(delete=["e_appt"])
    run(live, NOW + calendar.MISSING_S + 2)  # away again: counted from now, not from before
    assert live.store.item(item_id)["status"] == "open"


def test_gone_with_two_of_its_title_or_out_of_the_shared_days_changes_nothing(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    handset.share([entry("e_a", start="2026-11-23T09:00"), entry("e_b", start="2026-11-30T09:00")], delete=["e_appt"])
    run(live, NOW + calendar.MISSING_S + 1)
    run(live, NOW + 2 * calendar.MISSING_S + 2)
    assert live.store.current_item(item_id) == item_id and live.store.item(item_id)["status"] == "open"
    # The phone stops sharing its calendar: nothing is read as gone.
    handset.share(delete=["e_a", "e_b"])
    handset.share(calendar="off")
    assert run(live, NOW + 3 * calendar.MISSING_S) is False
    assert live.store.item(item_id)["status"] == "open"


FAMILY = [{"id": "c_family", "title": "Family", "kind": "event", "writable": True, "shared": True, "default": True}]


def test_an_entry_on_a_calendar_no_longer_shared_isnt_read_as_deleted(live, handset):
    handset.share([entry()])  # on Personal
    item_id = remembered(live)
    appointment = live.store.add_card({"kind": "noticed", "level": "screen", "news": "Dermatologist on Monday at 9.",
                                       "subject": "event:e_appt:2026-11-16", "created_at": NOW - 600})
    run(live)
    card_id = card_for(live, item_id)
    # Personal is unpicked on the phone: its entries go, Family's stay shared.
    handset.share(delete=["e_appt"], calendars=FAMILY)
    run(live)
    run(live, NOW + calendar.MISSING_S + 1)
    assert live.store.item(item_id)["status"] == "open"
    assert done_by(live, card_id) is None and done_by(live, appointment) is None


def test_a_moved_entry_is_found_past_the_first_five_hundred(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    filler = [entry(f"e_fill{n}", f"Filler {n}", f"2026-10-{10 + n // 30:02d}T{8 + n % 10:02d}:{(n % 30) * 2:02d}")
              for n in range(520)]
    handset.share(filler + [entry("e_appt_moved", start="2026-11-18T10:00")], delete=["e_appt"])
    run(live, NOW + calendar.MISSING_S + 1)
    run(live, NOW + 2 * calendar.MISSING_S + 2)
    moved = live.store.current_item(item_id)
    assert moved != item_id and live.store.item(moved)["due"] == "2026-11-18T10:00"
    assert live.store.item(moved)["status"] == "open"


def test_an_entry_renamed_then_moved_is_still_followed(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    handset.share([entry(title="Dr Smith")])
    run(live)
    assert live.store.event_links()[item_id]["title"] == "Dr Smith"
    handset.share([entry("e_appt2", "Dr Smith", "2026-11-18T10:00")], delete=["e_appt"])
    run(live, NOW + calendar.MISSING_S + 1)
    run(live, NOW + 2 * calendar.MISSING_S + 2)
    moved = live.store.current_item(item_id)
    assert moved != item_id and live.store.item(moved)["due"] == "2026-11-18T10:00"
    assert live.store.item(moved)["status"] == "open"


def test_an_entry_renamed_and_moved_in_one_edit_is_still_followed(live, handset):
    """Between two passes (issue 1415): nothing has its old title, and the
    one entry a sync brought since, whose title still names the item, is it."""
    handset.share([entry(), entry("e_lunch", "Lunch with Sam", "2026-11-17T12:00")])
    item_id = remembered(live)
    run(live)
    card_id = card_for(live, item_id)
    handset.share([entry("e_appt2", "Dermatologist (Dr Smith)", "2026-11-18T10:00")], delete=["e_appt"])
    run(live)
    moved = live.store.current_item(item_id)
    assert moved != item_id and live.store.item(moved)["due"] == "2026-11-18T10:00"
    assert live.store.item(moved)["status"] == "open" and done_by(live, card_id) == "moved"
    run(live, NOW + calendar.MISSING_S + 1)
    assert live.store.item(moved)["status"] == "open"


def test_an_entry_renamed_and_moved_whose_sync_landed_in_parts_is_still_followed(live, handset):
    """The new entry a pass before the old one goes."""
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    handset.share([entry("e_appt2", "Dermatologist (Dr Smith)", "2026-11-18T10:00")])
    run(live, NOW + 300)
    handset.share(delete=["e_appt"])
    run(live, NOW + 600)
    moved = live.store.current_item(item_id)
    assert moved != item_id and live.store.item(moved)["due"] == "2026-11-18T10:00"


def test_each_phones_entries_are_known_on_their_own(live):
    """Reading another phone, or a pass that lists nothing, makes none of a
    phone's long-standing entries new."""
    assert live.store.know_events("a", ["e1", "e2"], 100) == {"e1": 0, "e2": 0}
    assert live.store.know_events("b", ["x1"], 200) == {"x1": 0}
    assert live.store.know_events("a", ["e1", "e2", "e3"], 300) == {"e1": 0, "e2": 0, "e3": 300}
    assert live.store.know_events("a", [], 400) == {}
    assert live.store.know_events("a", ["e1", "e3"], 500) == {"e1": 0, "e3": 300}
    assert live.store.know_events("a", ["e2"], 550) == {"e2": 550}  # forgotten once others were listed without it
    assert live.store.know_events("b", ["x1", "x2"], 600) == {"x1": 0, "x2": 600}
    # A phone's list begins with the first pass that lists something.
    assert live.store.know_events("c", [], 700) == {}
    assert live.store.know_events("c", ["y1"], 800) == {"y1": 0}
    assert live.store.know_events("c", ["y1", "y2"], 900) == {"y1": 0, "y2": 900}


def test_gone_with_two_that_could_be_it_changes_nothing(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    handset.share([entry("e_a", "Dermatologist follow-up", "2026-11-18T10:00"),
                   entry("e_b", "Dermatologist check", "2026-11-19T10:00")], delete=["e_appt"])
    run(live)
    run(live, NOW + calendar.MISSING_S + 1)
    assert live.store.current_item(item_id) == item_id and live.store.item(item_id)["status"] == "open"

def test_gone_beside_one_of_its_words_that_was_there_before_is_still_gone(live, handset):
    """Only an entry first found as the old one went can be where it went,
    and a full sync, which sends every entry again, makes none of them new."""
    handset.share([entry("e_dentist", "Dentist", "2026-11-23T09:00"), entry("e_checkup", "Dentist check-up", "2026-11-27T10:00")])
    item_id = remembered(live, "The user has the dentist on the 23rd at 9am.", "2026-11-23T09:00", "dentist on the 23rd at 9")
    run(live)
    assert live.store.event_links()[item_id]["event_id"] == "e_dentist"
    handset.full([entry("e_checkup", "Dentist check-up", "2026-11-27T10:00")])
    run(live)
    run(live, NOW + calendar.MISSING_S + 1)
    assert live.store.item(item_id)["closed_by"] == "calendar: is gone"


def test_a_calendar_card_whose_entry_is_gone_beside_an_older_one_of_its_title_is_off_the_calendar(live, handset):
    handset.share([entry("e_gym", "Gym", "2026-11-16T09:00"), entry("e_gym2", "Gym", "2026-11-20T09:00")])
    card = live.store.add_card({"kind": "noticed", "level": "screen", "news": "Gym on Monday at 9.",
                                "subject": "event:e_gym:2026-11-16", "created_at": NOW - 600})
    run(live)
    handset.share(delete=["e_gym"])
    run(live)
    run(live, NOW + calendar.MISSING_S)
    assert done_by(live, card) == "calendar"


def test_a_calendar_card_whose_entry_moved_says_the_day_changed(live, handset):
    handset.share([entry()])
    card = live.store.add_card({"kind": "noticed", "level": "screen", "news": "Dermatologist on Monday at 9.",
                                "subject": "event:e_appt:2026-11-16", "created_at": NOW - 600})
    run(live)
    handset.share([entry("e_appt2", "Dermatologist", "2026-11-18T10:00")], delete=["e_appt"])
    run(live)
    assert done_by(live, card) is None  # a sync can land in parts
    run(live, NOW + calendar.MISSING_S)
    assert done_by(live, card) == "moved"


def test_a_same_titled_entry_arriving_on_another_calendar_isnt_the_cards_move(live, handset):
    both = [{"id": "c_personal", "title": "Personal", "kind": "event", "writable": True, "shared": True, "default": True},
            {**FAMILY[0], "default": False}]
    handset.share([entry()], calendars=both)
    card = live.store.add_card({"kind": "noticed", "level": "screen", "news": "Dermatologist on Monday at 9.",
                                "subject": "event:e_appt:2026-11-16", "created_at": NOW - 600})
    run(live)
    handset.share([entry("e_appt2", "Dermatologist", "2026-11-18T10:00", calendar_id="c_family")], delete=["e_appt"])
    run(live)
    run(live, NOW + calendar.MISSING_S)
    assert done_by(live, card) == "calendar"


def test_moved_to_a_time_already_over_calls_it_off(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    handset.share([entry("e_appt2", start="2026-11-09T09:00")], delete=["e_appt"])
    run(live)
    assert live.store.item(item_id)["closed_by"] == "calendar: moved to a time already past"


def test_a_card_about_a_day_a_later_chat_line_changed_is_put_away(live):
    """With no phone at all: the chat's own correction."""
    item_id = remembered(live)
    card_id = card_for(live, item_id)
    same = card_for(live, item_id)
    live.store.mark_done(same, None, closed_by="", now=NOW, by="user")
    [new_id] = live.store.advance("", CHAT, message_id=5, at=NOW, after_id=1, items=[{
        "kind": "commitment", "text": "The user has a dermatologist appointment on the 23rd at 9:15.",
        "evidence": "they moved me to the 23rd at 9:15", "explicit": 1, "due": "2026-11-23T09:15",
        "due_at": at("2026-11-23T09:15"), "message_id": 5, "mentioned_at": NOW, "replaces": item_id}])
    assert run(live) is False  # no phone: only the chat's re-dating is looked at
    assert done_by(live, card_id) == "moved" and done_by(live, same) == "user"
    # Undo puts it back, and it stays back.
    live.store.unmark_done(card_id, None, closed_by=(), now=NOW)
    run(live)
    assert done_by(live, card_id) is None
    assert live.store.item(new_id)["status"] == "open"


def test_a_calendar_card_goes_when_its_entry_is_cancelled_or_gone(live, handset):
    handset.share([entry(), entry("e_lunch2", "Lunch with Sam", "2026-11-17T12:00")])
    appointment = live.store.add_card({"kind": "noticed", "level": "screen", "news": "Dermatologist on Monday at 9.",
                                       "subject": "event:e_appt:2026-11-16", "created_at": NOW - 600})
    lunch = live.store.add_card({"kind": "noticed", "level": "screen", "news": "Lunch with Sam on Tuesday.",
                                 "subject": "event:e_lunch2:2026-11-17", "created_at": NOW - 600})
    other = live.store.add_card({"kind": "noticed", "level": "screen", "news": "The deploy failed.",
                                 "subject": "job:default:nightly", "created_at": NOW - 600})
    run(live)
    assert [done_by(live, card) for card in (appointment, lunch, other)] == [None, None, None]
    handset.share([entry("e_lunch2", "Lunch with Sam", "2026-11-17T12:00", my_status="declined")], delete=["e_appt"])
    run(live)
    assert done_by(live, lunch) == "calendar" and done_by(live, appointment) is None
    run(live, NOW + calendar.MISSING_S)
    assert done_by(live, appointment) == "calendar" and done_by(live, other) is None


def test_a_pass_runs_at_most_every_few_minutes(live, handset):
    assert calendar.reconcile(live.store, live.home, NOW, LONDON) is True
    assert calendar.reconcile(live.store, live.home, NOW + calendar.EVERY_S - 1, LONDON) is False
    assert calendar.reconcile(live.store, live.home, NOW + calendar.EVERY_S, LONDON) is True


def test_the_feed_says_who_put_the_card_away_and_the_report_hears_why(live, handset):
    handset.share([entry()])
    item_id = remembered(live)
    run(live)
    card_id = card_for(live, item_id)
    handset.share([entry("e_appt2", start="2026-11-23T09:15")], delete=["e_appt"])
    run(live)
    cards = {card["id"]: card for card in control.feed(live.store, home=live.home)["cards"]}
    assert cards[card_id]["done_by"] == "moved"
    candidates = _load("conduit_push.pulse_candidates", ROOT / "pulse_candidates.py")
    assert "its day or time changed since" in candidates.recent_section(live.store, LONDON, NOW)
