"""Not now +30 minutes (pulse_followup.HALF_HOUR, capability pulse_half_hour):
exactly 1800 seconds, whatever the night, the day or the brief says, with the
same single-tap, Undo, return and quiet rules as the other times."""

import time
from datetime import datetime, timezone

import pytest

from test_pulse import ROOT, control, pulse
from test_pulse_followup import followup, live, promise, tell  # noqa: F401

UTC = timezone.utc
HALF_HOUR = 1800.0


def at(day, hour, minute=0, second=0):
    return datetime(2026, 10, day, hour, minute, second, tzinfo=UTC).timestamp()


def configure(live):
    live.store.set("night", ["22:00", "07:00"])
    live.store.set("time_zone", "UTC")
    live.store.set("brief_time", "07:00")


def card_in(live, now, **fields):
    return live.store.add_card({"kind": "noticed", "level": "screen", "topic": "date", "news": "Dentist Friday",
                                "created_at": now, **fields})


def test_half_hour_is_a_rest_and_the_capability_is_reported():
    assert followup.HALF_HOUR == "half_hour" and followup.HALF_HOUR in followup.RESTS
    assert followup.RESTS == ("half_hour", "later_today", "tomorrow", "next_week")
    text = (ROOT / "dashboard" / "api" / "capabilities.py").read_text()
    assert text.count('"pulse_half_hour"') == 1
    assert '"pulse_rest"' in text  # the older capability stays: the plain times still ride on it


@pytest.mark.parametrize("now", [at(27, 10), at(27, 21, 45), at(27, 22), at(27, 23, 50), at(28, 2), at(28, 6, 45),
                                 at(27, 22, 0, 7)])
def test_it_is_exactly_1800_seconds_whatever_the_night_or_the_brief(live, now):
    configure(live)
    assert followup.rest_time("half_hour", now, UTC, live.store) == now + HALF_HOUR
    # Later today, asked for at the same moment, still follows its own rules.
    assert followup.rest_time("later_today", now, UTC, live.store) != now + HALF_HOUR


def test_it_does_not_depend_on_a_night_that_is_off_or_a_brief_time(live):
    live.store.set("night", [])
    live.store.set("time_zone", "UTC")
    live.store.set("brief_time", "23:45")
    now = at(27, 23, 40)  # a brief 5 minutes away, and the half hour crosses midnight
    assert followup.rest_time("half_hour", now, UTC, live.store) == at(28, 0, 10)


def test_an_unknown_rest_is_still_refused(live):
    with pytest.raises(ValueError):
        followup.rest_time("half an hour", at(27, 10), UTC, live.store)


def test_the_tap_sets_the_card_away_for_30_minutes_and_a_second_tap_changes_nothing(live):
    configure(live)
    now = time.time()
    card_id = card_in(live, now)
    assert control.dismiss(live.store, card_id, True, now=now, until="half_hour") is True
    first = live.store.card(card_id)
    assert first["dismissed_at"] == now and first["rest_until"] == now + HALF_HOUR
    # A duplicate tap (a retry, a double tap), later and with another choice: nothing moves.
    assert control.dismiss(live.store, card_id, True, now=now + 5, until="half_hour") is False
    assert control.dismiss(live.store, card_id, True, now=now + 6, until="tomorrow") is False
    assert control.dismiss(live.store, card_id, True, now=now + 7) is False  # a plain Not now, too
    again = live.store.card(card_id)
    assert again["dismissed_at"] == now and again["rest_until"] == first["rest_until"]
    assert live.store.unseen_cards() == 0


def test_the_card_stays_away_until_the_half_hour_is_up_then_comes_back_once(live):
    configure(live)
    now = time.time()
    card_id = card_in(live, now)
    control.dismiss(live.store, card_id, True, now=now, until="half_hour")
    back_at = now + HALF_HOUR
    assert followup.return_rested(live.store, now + 60) == []
    assert followup.return_rested(live.store, back_at - 1) == []
    assert live.store.card(card_id)["dismissed_at"] == now
    assert followup.return_rested(live.store, back_at) == [card_id]
    card = live.store.card(card_id)
    assert card["dismissed_at"] is None and card["rest_until"] is None and card["seen_at"] is None
    assert card["created_at"] == back_at
    assert followup.return_rested(live.store, back_at + 1) == []  # once


def test_a_card_asked_for_at_night_comes_back_in_the_night_without_a_push(live):
    configure(live)
    now = at(27, 23, 50)  # in the night, and the half hour crosses midnight
    card_id = card_in(live, now)
    control.dismiss(live.store, card_id, True, now=now, until="half_hour")
    assert live.store.card(card_id)["rest_until"] == at(28, 0, 20)
    assert followup.return_rested(live.store, at(28, 0, 20)) == [card_id]
    # It's a card on the screen, never a message: nothing was submitted to the home chat.
    assert live.store.in_flight() == []
    assert live.sent() == []


def test_a_half_hour_card_never_opens_a_quiet_gate_for_a_push(live):
    """+30 minutes moves a card, never a push gate: a follow-up due while
    Pulse is quiet is still held (no push), with a half-hour card away or not."""
    configure(live)
    item_id = tell(live)
    now = time.time()
    card_id = card_in(live, now, item_id=item_id)
    control.dismiss(live.store, card_id, True, now=now, until="half_hour")
    live.store.set("quiet_until", now + 3600)  # a quiet spell over the whole half hour
    pulse.tick()
    assert live.sent() == [] and live.store.in_flight() == []
    # The half-hour card is still the user's choice to see again, quiet or not.
    assert followup.return_rested(live.store, now + HALF_HOUR) == [card_id]
    assert live.sent() == []


def test_undo_clears_the_time_and_the_card_never_returns(live):
    configure(live)
    now = time.time()
    card_id = card_in(live, now)
    control.dismiss(live.store, card_id, True, now=now, until="half_hour")
    assert control.dismiss(live.store, card_id, False, now=now + 10) is True  # Undo / Put back
    card = live.store.card(card_id)
    assert card["dismissed_at"] is None and card["rest_until"] is None
    assert followup.return_rested(live.store, now + HALF_HOUR + 60) == []
    assert live.store.card(card_id)["created_at"] == now  # not re-stamped as new
    # Put back, then swiped away again with a later half hour: the old time can't bring it back.
    assert control.dismiss(live.store, card_id, True, now=now + 20, until="half_hour") is True
    assert live.store.card(card_id)["rest_until"] == now + 20 + HALF_HOUR
    assert followup.return_rested(live.store, now + HALF_HOUR) == []
    assert followup.return_rested(live.store, now + 20 + HALF_HOUR) == [card_id]


def test_a_card_marked_done_meanwhile_ends_its_rest_instead_of_coming_back(live):
    configure(live)
    item_id = promise(live)
    now = time.time()
    card_id = card_in(live, now, item_id=item_id, kind="followup", level="push")
    control.dismiss(live.store, card_id, True, now=now, until="half_hour")
    assert control.done(live.store, card_id, True, now=now + 60) is True
    assert followup.return_rested(live.store, now + HALF_HOUR) == []
    card = live.store.card(card_id)
    assert card["rest_until"] is None


def test_the_other_times_and_a_plain_not_now_keep_working(live):
    configure(live)
    now = at(27, 10)
    expect = {"later_today": at(27, 13), "tomorrow": at(28, 6, 50)}
    for until in ("later_today", "tomorrow"):
        card_id = card_in(live, now)
        control.dismiss(live.store, card_id, True, now=now, until=until)
        assert live.store.card(card_id)["rest_until"] == expect[until]
    plain = card_in(live, now)
    control.dismiss(live.store, plain, True, now=now)
    assert live.store.card(plain)["dismissed_at"] == now and live.store.card(plain)["rest_until"] is None
    with pytest.raises(control.Refused) as refused:
        control.dismiss(live.store, plain, True, now=now, until="half-hour")
    assert refused.value.data == {"field": "until"}


def test_a_legacy_card_without_the_half_hour_still_returns_by_its_own_time(live):
    """A card put off by an older app (later today, tomorrow) before the plugin
    learned half_hour, or one with a rest_until the plugin didn't compute, comes
    back by the same rule: the store only knows a time."""
    configure(live)
    now = time.time()
    card_id = card_in(live, now)
    assert live.store.dismiss_card(card_id, True, now, now + 3 * 3600.0) is True
    assert followup.return_rested(live.store, now + 3 * 3600.0 - 1) == []
    assert followup.return_rested(live.store, now + 3 * 3600.0) == [card_id]
