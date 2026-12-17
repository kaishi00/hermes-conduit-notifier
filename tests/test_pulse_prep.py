"""Getting ready for a calendar entry (pulse_prep) and what Pulse lost
sight of (pulse_access)."""

import json
from datetime import datetime, timedelta, timezone

from test_pulse import ROOT, _load, store
from test_pulse_followup import CHAT, live  # noqa: F401
from test_pulse_hours import phone_home
from test_pulse_places import LONDON, MORNING, remember, where  # noqa: F401
from test_phone import _batch, _event

prep = _load("conduit_push.pulse_prep", ROOT / "pulse_prep.py")
access = _load("conduit_push.pulse_access", ROOT / "pulse_access.py")
picks = _load("conduit_push.pulse_picks", ROOT / "pulse_picks.py")
candidates = _load("conduit_push.pulse_candidates", ROOT / "pulse_candidates.py")

UTC = timezone.utc
LEASE = _event("e_lease", title="Lease renewal with Dana", start="2026-10-14T14:00:00+01:00",
               end="2026-10-14T15:00:00+01:00", location="Harbour Lettings", notes="Bring the signed form.",
               attendees=[{"name": "Dana Reyes", "email": "dana@example.com", "status": "accepted"}])


class Model:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.asked = []

    def __call__(self, instructions, text, schema=None):
        self.asked.append((instructions, text))
        reply = self.replies.pop(0) if self.replies else {"prep": False}
        if isinstance(reply, Exception):
            raise reply
        return reply, 40


def calendar(where, *extra):
    events = _batch()["events"]
    phone_home(where.home, events={**events, "upsert": events["upsert"] + [LEASE, *extra]})


def material_for(where, *, chat_at=MORNING - 2 * 86400):
    """Two things of the user's about the lease: a remembered item and a chat."""
    item = remember(where, "Dana owes the user a quote for the lease renewal.", "Dana said she'd send the quote",
                    "commitment", said_at=MORNING - 3 * 86400)
    where.db.message("user", "For the lease renewal with Dana I want a two-year term, not one.", sid=CHAT, at=chat_at)
    return item


def run(where, model, *, now=MORNING, slot=prep.MORNING, budget=1e9):
    done = {}
    prep.run(where.store, where.home, model, zone=LONDON, now=now, slot=slot, still_leader=lambda: True,
             budget=budget, done=done)
    return done


def reply(item, **changes):
    return {"prep": True, "line": "Get ready for the lease renewal at 14:00",
            "why": "From your chat about the lease and the quote Dana owes you",
            "lines": [{"say": "Dana still owes you the quote.", "from": f"#{item}"},
                      {"say": "You want a two-year term.", "from": "c1"},
                      {"say": "A made-up line.", "from": "c9"},
                      {"say": "Bring the signed form.", "from": "entry"}],
            "ask": {"label": "Get ready", "say": "Help me get ready for the lease renewal at 14:00."}, **changes}


def test_an_entry_worth_getting_ready_for_is_timed_once_and_named():
    assert prep.qualifies(LEASE)
    assert not prep.qualifies({**LEASE, "recurring": True})
    assert not prep.qualifies({**LEASE, "all_day": True})
    assert not prep.qualifies({**LEASE, "my_status": "declined"})
    assert not prep.qualifies({**LEASE, "status": "canceled"})
    assert not prep.qualifies({**LEASE, "id": ""})


def test_a_prep_is_made_only_of_lines_resting_on_what_it_was_given(where, monkeypatch):
    calendar(where)
    item = material_for(where)
    monkeypatch.setattr(prep, "draws", lambda home: True)
    model = Model(reply(item))
    done = run(where, model)
    assert done["checks"] == 1 and len(model.asked) == 1
    text = model.asked[0][1]
    assert "Lease renewal with Dana" in text and f"#{item}" in text and "c1 " in text and "two-year term" in text
    [card] = [card for card in where.store.cards() if card["topic"] == prep.PREP]
    assert card["subject"] == candidates.event_ref(LEASE) and card["level"] in ("brief", "screen")
    look = picks.look(card)
    assert look["shape"] == prep.SHAPE
    lines = look["facts"]["lines"]
    # The made-up source is dropped; the entry's own notes count.
    assert [line["text"] for line in lines] == ["Dana still owes you the quote.", "You want a two-year term.",
                                                "Bring the signed form."]
    assert [line["from"] for line in lines] == ["memory", "chat", "calendar"]
    assert lines[0]["item_id"] == item and lines[1]["chat_id"] == CHAT
    assert look["actions"] == [{"label": "Get ready", "does": "ask",
                                "say": "Help me get ready for the lease renewal at 14:00."}]
    assert card["why"].startswith("From your chat")
    # Its words carry the lines too: the brief, a push and the checks read them.
    assert "Dana still owes you the quote." in card["news"] and "two-year term" in card["news"]
    # Once per entry.
    model = Model(reply(item))
    run(where, model, now=MORNING + 60)
    assert model.asked == []


def test_an_app_that_cant_draw_prep_gets_its_lines_as_words(where, monkeypatch):
    calendar(where)
    item = material_for(where)
    monkeypatch.setattr(prep, "draws", lambda home: False)
    run(where, Model(reply(item)))
    [card] = [card for card in where.store.cards() if card["topic"] == prep.PREP]
    assert picks.look(card)["shape"] == picks.PLAIN
    assert "Dana still owes you the quote." in card["news"] and "two-year term" in card["news"]


def test_too_little_to_go_on_asks_nothing(where):
    calendar(where)
    remember(where, "Dana owes the user a quote for the lease renewal.", "Dana said she'd send the quote",
             "commitment", said_at=MORNING - 3 * 86400)
    model = Model()
    run(where, model)
    assert model.asked == [] and set(where.store.get(prep.LAST)["skipped"]) == {prep.THIN}


def test_what_the_user_is_on_right_now_is_left_alone(where):
    calendar(where)
    material_for(where, chat_at=MORNING - 1800)
    model = Model()
    run(where, model)
    assert model.asked == [] and where.store.get(prep.LAST)["skipped"][prep.UNDERWAY] == 1


def test_fewer_than_two_sourced_lines_make_no_prep(where, monkeypatch):
    calendar(where)
    item = material_for(where)
    monkeypatch.setattr(prep, "draws", lambda home: True)
    run(where, Model(reply(item, lines=[{"say": "Dana still owes you the quote.", "from": f"#{item}"},
                                        {"say": "Invented.", "from": "c7"}])))
    assert [card for card in where.store.cards() if card["topic"] == prep.PREP] == []
    assert where.store.get(prep.LAST)["skipped"][prep.FEW_LINES] == 1


def test_the_entrys_open_card_gets_the_prep_instead_of_a_second(where, monkeypatch):
    calendar(where)
    item = material_for(where)
    subject = candidates.event_ref(LEASE)  # whole, as the report's calendar cards keep it
    # Brought up by the two-week look ahead, long before the prep's own three days.
    card_id = where.store.add_card({"kind": "noticed", "level": "screen", "topic": "reminder", "title": "Lease",
                                    "news": "The lease renewal is today at 14:00.", "created_at": MORNING - 10 * 86400,
                                    "subject": subject})
    monkeypatch.setattr(prep, "draws", lambda home: True)
    run(where, Model(reply(item)))
    cards = [card for card in where.store.cards() if card["subject"] == subject]
    assert [card["id"] for card in cards] == [card_id]
    assert cards[0]["topic"] == prep.PREP and picks.look(cards[0])["shape"] == prep.SHAPE


def test_the_evening_gets_ready_for_tomorrows_early_entries(where, monkeypatch):
    early = _event("e_early", title="Budget review with Dana", start="2026-10-15T08:30:00+01:00",
                   end="2026-10-15T09:30:00+01:00", location=None, notes=None,
                   attendees=[{"name": "Dana Reyes", "email": "dana@example.com", "status": "accepted"}])
    late = _event("e_late", title="Budget lunch with Dana", start="2026-10-15T12:30:00+01:00",
                  end="2026-10-15T13:30:00+01:00", location=None, notes=None, attendees=[])
    calendar(where, early, late)
    evening = datetime(2026, 10, 14, 19, 30, tzinfo=LONDON).timestamp()
    found = prep.events(where.home, LONDON, evening, prep.EVENING)
    assert [event["id"] for event in found] == ["e_early"]
    # The morning's: today's still ahead, from half an hour on.
    morning = [event["id"] for event in prep.events(where.home, LONDON, MORNING, prep.MORNING)]
    assert "e_lease" in morning and "e_early" not in morning and "e_late" not in morning


def test_mornings_and_evenings_each_run_once_a_day(where):
    where.store.set("brief_time", "07:00")
    where.store.set("look_ahead", True)
    early = datetime(2026, 10, 14, 5, 0, tzinfo=LONDON).timestamp()
    assert prep.due(where.store, LONDON, early) is None
    assert prep.due(where.store, LONDON, datetime(2026, 10, 14, 6, 5, tzinfo=LONDON).timestamp()) == prep.MORNING
    where.store.set(prep.DAY_KEYS[prep.MORNING], "2026-10-14")
    assert prep.due(where.store, LONDON, datetime(2026, 10, 14, 12, 0, tzinfo=LONDON).timestamp()) is None
    assert prep.due(where.store, LONDON, datetime(2026, 10, 14, 19, 5, tzinfo=LONDON).timestamp()) == prep.EVENING
    where.store.set("look_ahead", False)
    assert prep.due(where.store, LONDON, datetime(2026, 10, 14, 19, 5, tzinfo=LONDON).timestamp()) is None


def test_a_quieted_prep_stops(where, monkeypatch):
    calendar(where)
    material_for(where)
    monkeypatch.setattr(prep.learning, "level", lambda pulse_store, kind: "off" if kind == prep.PREP else "push")
    model = Model()
    run(where, model)
    assert model.asked == [] and where.store.get(prep.LAST)["skipped"] == {prep.OFF: 1}


def test_too_often_on_prep_holds_its_cards_for_the_brief(where, monkeypatch):
    calendar(where)
    item = material_for(where)
    monkeypatch.setattr(prep, "draws", lambda home: True)
    monkeypatch.setattr(prep.learning, "level", lambda pulse_store, kind: "brief" if kind == prep.PREP else "push")
    run(where, Model(reply(item)))
    [card] = [card for card in where.store.cards() if card["topic"] == prep.PREP]
    assert card["level"] == "brief"


def test_an_old_apps_words_keep_only_whole_lines():
    lines = ["a" * 190, "b" * 190, "c" * 190]
    assert prep._fitting(lines) == " ".join(lines[:2])


# What Pulse lost sight of ----------------------------------------------------

def test_a_phone_that_stopped_syncing_its_calendar_is_said(where):
    phone_home(where.home)  # synced 07:00 UTC on the 14th
    synced = datetime(2026, 10, 14, 7, 0, tzinfo=UTC).timestamp()
    assert access.lost(where.store, where.home, synced + 3600) == []
    [lost] = access.lost(where.store, where.home, synced + access.STALE_S + 60)
    assert lost["source"] == access.PHONE and lost["since"] == synced
    assert set(lost["what"]) == {"calendar", "reminders"}
    where.store.set("enabled", False)
    assert access.lost(where.store, where.home, synced + access.STALE_S + 60) == []


def test_where_you_are_gone_quiet_is_said_only_while_shared_in_the_background(where, monkeypatch):
    synced = MORNING - access.STALE_S - 60
    view = {"last_sync": synced, "device_name": "Ul'dah", "sharing": {"background": True}}
    monkeypatch.setattr(access.places, "view", lambda home: view)
    assert access.location(where.store, where.home, MORNING) == {"source": access.LOCATION, "device": "Ul'dah",
                                                                 "since": synced}
    assert access.location(where.store, where.home, synced + 3600) is None  # not quiet long enough
    view["sharing"] = {"background": False}  # foreground only: no sync expected
    assert access.location(where.store, where.home, MORNING) is None
    view["sharing"] = {"background": True}
    monkeypatch.setattr(access.places, "on", lambda pulse_store: False)  # Where you are off
    assert access.location(where.store, where.home, MORNING) is None


def test_no_budget_says_so(where):
    calendar(where)
    material_for(where)
    model = Model()
    run(where, model, budget=0)
    assert model.asked == [] and where.store.get(prep.LAST)["skipped"] == {prep.BUDGET: 1}


def test_nothing_shared_is_nothing_lost(where):
    assert access.lost(where.store, where.home, MORNING) == []
    assert access.lost(where.store, None, MORNING) == []


def test_the_feed_carries_what_pulse_lost_sight_of(where, monkeypatch):
    from test_pulse import control

    monkeypatch.setattr(control.pulse_access, "lost", lambda pulse_store, home, now: [{"source": "phone"}])
    assert control.feed(where.store, where.home)["lost_access"] == [{"source": "phone"}]
