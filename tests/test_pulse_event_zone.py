"""A calendar event made in another time zone is told in the zone the
report reads in, everywhere Pulse tells or matches it
(hermes-conduit-notifier#1138, #1140)."""

from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from test_pulse import SID, pulse
from test_pulse_brief_open import brief
from test_pulse_dates import at
from test_pulse_followup import live  # noqa: F401
from test_pulse_hours import phone_home

dates = pulse.report.pulse_dates
PARIS = ZoneInfo("Europe/Paris")
TOKYO_FIVE = "2026-11-27T17:00:00+09:00"


def test_a_moment_with_an_offset_moves_and_a_date_or_floating_time_stays():
    assert dates.in_zone(TOKYO_FIVE, PARIS).isoformat() == "2026-11-27T09:00:00+01:00"
    assert dates.in_zone("2026-11-27T08:00:00Z", PARIS).isoformat() == "2026-11-27T09:00:00+01:00"
    for same in ("2026-11-27", "2026-11-27T17:00:00", "", None, "not a time"):
        assert dates.in_zone(same, PARIS) is None
    assert dates.in_zone(TOKYO_FIVE, None) is None


def test_an_events_day_is_the_one_it_falls_on_in_the_readers_zone():
    def day(start, **more):
        return dates.event_day({"start": start, **more}, PARIS)
    assert day("2026-11-27T01:30:00+09:00") == "2026-11-26"  # the evening before
    assert day(TOKYO_FIVE) == "2026-11-27"
    assert day("2026-11-27") == "2026-11-27"
    assert day("2026-11-27T01:30:00") == "2026-11-27"  # floating: as written
    assert day("2026-11-27T00:00:00+09:00", all_day=True) == "2026-11-27"  # all day: a date


def test_where_an_event_was_made_is_said_only_when_its_clock_differs():
    moved = dates.in_zone(TOKYO_FIVE, PARIS)
    assert dates.elsewhere(TOKYO_FIVE, moved, "Asia/Tokyo") == "Asia/Tokyo"
    assert dates.elsewhere(TOKYO_FIVE, moved, None) == "UTC+09:00"  # no zone name synced: its offset
    odd = "2026-11-27T17:00:00+09:05:42"  # an offset to the second still reads as hours and minutes
    assert dates.elsewhere(odd, dates.in_zone(odd, PARIS), None) == "UTC+09:06"
    west = "2026-11-27T17:00:00-03:30"
    assert dates.elsewhere(west, dates.in_zone(west, PARIS), "") == "UTC-03:30"
    # A zone with no name (the host's own, when the phone gives none) still gets the note.
    host = dates.in_zone(TOKYO_FIVE, timezone(timedelta(hours=1)))
    assert dates.elsewhere(TOKYO_FIVE, host, "Asia/Tokyo") == "Asia/Tokyo"
    # The same clock (the phone's own zone, or another with its offset): nothing to say.
    local = "2026-11-27T09:00:00+01:00"
    assert dates.elsewhere(local, dates.in_zone(local, PARIS), "Europe/Paris") == ""
    assert dates.elsewhere(local, dates.in_zone(local, PARIS), "Africa/Lagos") == ""
    assert dates.elsewhere("2026-11-27", None, "Asia/Tokyo") == ""


def test_todays_events_are_told_at_their_time_in_the_briefs_zone():
    event = {"title": "Tour", "start": TOKYO_FIVE}
    assert pulse.places._event_when(event, PARIS) == "09:00 (event set in UTC+09:00)"  # notifier#1159
    assert pulse.places._event_when({**event, "time_zone": "Asia/Tokyo"}, PARIS) == "09:00 (event set in Asia/Tokyo)"
    assert pulse.places._event_when({"start": "2026-11-27T17:00:00"}, PARIS) == "17:00"  # floating
    assert pulse.places._event_when({"start": "soon"}, PARIS) == ""


def test_the_morning_brief_tells_the_calendar_in_its_own_zone(live):
    phone_home(live.home)  # a London phone: Standup at 09:30+01:00 on the 14th
    text = brief(live, at(14, 7))  # read in UTC
    assert "Standup (2026-10-14T08:30:00+00:00; event set in Europe/London;" in text


def test_a_card_matched_to_an_event_takes_the_day_it_falls_on_for_the_reader():
    late = {"id": "e1", "title": "Flight to Osaka", "start": "2026-11-27T01:30:00+09:00", "time_zone": "Asia/Tokyo"}
    eve = pulse.candidates._due("2026-11-26", PARIS)
    assert pulse.candidates._event_named([late], eve, PARIS, "Flight to Osaka tonight") is late
    assert pulse.candidates._event_named([late], pulse.candidates._due("2026-11-27", PARIS), PARIS,
                                         "Flight to Osaka tonight") is None


def test_the_report_tells_the_calendar_in_pulses_own_zone(live):
    phone_home(live.home)  # a London phone: Standup at 09:30+01:00 on the 14th
    live.store.set("time_zone", "America/New_York")
    text = pulse.report.gather(live.home, live.store, home_chat_id=SID, now=at(14, 7)).text
    assert "(America/New_York)" in text.split("## Now")[1].split("\n")[1]  # the header's zone
    assert "Standup (2026-10-14T04:30:00-04:00; event set in Europe/London;" in text


def test_a_reminders_due_is_told_in_the_reports_zone_and_says_where_it_was_set(tmp_path):
    # notifier#1159: open-reminder lines follow the calendar's one-zone rule; a date stays as written.
    from zoneinfo import ZoneInfo
    from test_phone import _batch

    reminders = _batch()["reminders"]
    tokyo = {**reminders["upsert"][0], "id": "r_pay", "title": "Pay supplier", "due": "2026-10-14T17:00:00+09:00"}
    home = phone_home(tmp_path, reminders={**reminders, "upsert": reminders["upsert"] + [tokyo]})
    text, _ = pulse.report.phone_context(home, at(14, 7), zone=ZoneInfo("America/New_York"))
    reminders_part = text.split("## Open reminders")[1]
    assert "Pay supplier (due 2026-10-14T04:00:00-04:00; set in UTC+09:00)" in reminders_part
    assert "Buy milk (due 2026-10-15T04:00:00-04:00; set in UTC+01:00)" in reminders_part
    assert "File taxes (due 2026-10-31)" in reminders_part
    london, _ = pulse.report.phone_context(home, at(14, 7), zone=ZoneInfo("Europe/London"))
    assert "Buy milk (due 2026-10-15T09:00:00+01:00)" in london, "the phone's own zone: nothing to say"


def test_an_ended_event_set_elsewhere_says_so(live):
    from zoneinfo import ZoneInfo
    flight = {"id": "e1", "title": "Late flight", "start": "2026-10-14T02:00:00+09:00",
              "end": "2026-10-14T03:00:00+09:00", "time_zone": "Asia/Tokyo", "attendees": []}
    section, _ = pulse.report.ended_section(live.store, [flight], ZoneInfo("America/New_York"), at(14, 7))
    assert "- e1 Late flight (Tue 13 Oct 13:00–14:00; event set in Asia/Tokyo)" in section
    here = {**flight, "start": "2026-10-13T13:00:00-04:00", "end": "2026-10-13T14:00:00-04:00",
            "time_zone": "America/New_York"}
    section, _ = pulse.report.ended_section(live.store, [here], ZoneInfo("America/New_York"), at(14, 7))
    assert "- e1 Late flight (Tue 13 Oct 13:00–14:00)" in section


def test_a_start_kept_in_utc_whose_zone_reads_as_the_readers_says_nothing():
    kept = "2026-11-27T08:00:00+00:00"  # 09:00 in Paris, kept in UTC
    assert dates.elsewhere(kept, dates.in_zone(kept, PARIS), "Europe/Paris") == ""
    assert dates.elsewhere(kept, dates.in_zone(kept, PARIS), "Not/AZone") == "Not/AZone"


def test_the_reports_look_back_judges_quiet_days_in_the_reports_own_zone(live, monkeypatch):
    phone_home(live.home)  # a London phone
    seen = []
    real = pulse.report.window_start

    def spy(pulse_store, now, zone=None):
        seen.append(getattr(zone, "key", None))
        return real(pulse_store, now, zone)

    monkeypatch.setattr(pulse.report, "window_start", spy)
    pulse.report.gather(live.home, live.store, home_chat_id=SID, now=at(14, 7))
    live.store.set("time_zone", "America/New_York")
    pulse.report.gather(live.home, live.store, home_chat_id=SID, now=at(14, 7))
    assert seen == ["Europe/London", "America/New_York"]  # the phone's zone when Pulse has none set
