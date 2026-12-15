"""Something the user asks Pulse to bring up later (pulse_asks, notifier issue 1274)."""

import json
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from test_pulse import ROOT, _load, no_native_home, pulse, store
from test_pulse_followup import CHAT, check_now, live, llm_saying  # noqa: F401 — the fixture

followup = _load("conduit_push.pulse_followup", ROOT / "pulse_followup.py")
asks = _load("conduit_push.pulse_asks", ROOT / "pulse_asks.py")
control = _load("conduit_push.pulse_control", ROOT / "pulse_control.py")
UTC = timezone.utc


def on(live):
    live.store.set("memory", True)
    live.store.set("followups", True)


def at(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC).timestamp()


def test_a_time_comes_then_and_a_day_comes_that_morning():
    now = at("2026-12-03T15:00")
    assert asks.due_for("2026-12-04T17:30", now=now, zone=UTC) == ("2026-12-04T17:30", at("2026-12-04T17:30"),
                                                                    at("2026-12-04T17:30"))
    due, due_at, check = asks.due_for("2026-12-04", now=now, zone=UTC)
    assert (due, due_at, check) == ("2026-12-04", at("2026-12-04T00:00"), at("2026-12-04T09:00"))


def test_a_moment_is_that_time_in_pulses_zone():
    now = at("2026-12-03T15:00")
    assert asks.due_for(at("2026-12-04T17:30"), now=now, zone=UTC)[:2] == ("2026-12-04T17:30", at("2026-12-04T17:30"))
    with pytest.raises(asks.Refused):
        asks.due_for(1e30, now=now, zone=UTC)


def test_no_time_is_tomorrow_morning_and_today_already_past_morning_comes_now():
    now = at("2026-12-03T15:00")
    assert asks.due_for(None, now=now, zone=UTC)[2] == at("2026-12-04T09:00")
    assert asks.due_for("", now=now, zone=UTC)[2] == at("2026-12-04T09:00")
    assert asks.due_for("2026-12-03", now=now, zone=UTC)[2] == now


@pytest.mark.parametrize("when,code", [("2026-12-02", "past"), ("2026-12-03T14:00", "past"), ("Friday", "invalid"),
                                       ("2026-02-30", "invalid"), ("2028-01-01", "too_far"), (True, "invalid"),
                                       (5, "past")])
def test_a_time_pulse_cant_take_is_refused(when, code):
    with pytest.raises(asks.Refused) as refused:
        asks.due_for(when, now=at("2026-12-03T15:00"), zone=UTC)
    assert refused.value.code == code


def test_the_tool_keeps_it_from_the_chat_it_was_asked_in(live):
    on(live)
    live.db.message("user", "@pulse bring up the passport renewal friday", sid=CHAT, at=time.time() - 5)
    now = at("2026-12-03T15:00")
    answer = json.loads(asks.handle({"what": "Renew the passport", "when": "2026-12-04"}, session_id=CHAT,
                                    home=live.home, now=now, zone=UTC))
    assert answer["ok"] is True and "Friday" in answer["comes_at"]
    item = live.store.item(answer["id"])
    assert (item["kind"], item["chat_id"], item["profile"], item["asked"], item["explicit"]) == \
        ("commitment", CHAT, "", "chat", 1)
    assert item["evidence"] == "@pulse bring up the passport renewal friday"
    [row] = live.store.followups()
    assert row["next_check_at"] == at("2026-12-04T09:00")
    # A schedule run keeps the check where it is.
    followup.schedule(live.store, now)
    assert live.store.followup(answer["id"])["next_check_at"] == at("2026-12-04T09:00")
    assert followup.first_check(item) == at("2026-12-04T09:00")


def test_the_tool_says_why_when_pulse_cant_bring_it_up(live):
    live.store.set("memory", False)
    answer = json.loads(asks.handle({"what": "Call Sam"}, session_id=CHAT, home=live.home))
    assert (answer["ok"], answer["error"]) == (False, "reminders_off")
    live.store.set("enabled", False)
    answer = json.loads(asks.handle({"what": "Call Sam"}, session_id=CHAT, home=live.home))
    assert answer["error"] == "pulse_off" and "Settings > Pulse" in answer["note"]
    on(live)
    live.store.set("enabled", True)
    assert json.loads(asks.handle({"what": " "}, session_id=CHAT, home=live.home))["field"] == "what"
    assert json.loads(asks.handle({"what": "x"}, session_id="sub", home=live.home,
                                  is_child=lambda _: True))["error"] == "subagent"


def test_a_profiles_chat_asks_the_root_pulse(tmp_path, monkeypatch):
    no_native_home(monkeypatch)
    root, profile = asks.pulse_home(tmp_path / "profiles" / "coder")
    assert (root, profile) == (tmp_path, "coder")
    assert asks.pulse_home(tmp_path) == (tmp_path, "")


def test_the_screen_asks_with_no_chat(live):
    on(live)
    now = time.time()
    when = datetime.fromtimestamp(now + 7200, UTC).strftime("%Y-%m-%dT%H:%M")
    live.store.set("time_zone", "UTC")
    item = control.ask(live.store, live.home, "Book the dentist", when)
    kept = live.store.item(item["id"])
    assert (kept["chat_id"], kept["asked"], kept["evidence"]) == ("", "screen", "Book the dentist")
    assert [entry["asked"] for entry in control.items(live.store, home=live.home)] == ["screen"]
    with pytest.raises(control.Refused) as refused:
        control.ask(live.store, live.home, "", None)
    assert (refused.value.code, refused.value.data) == ("invalid", {"field": "what"})


def asked_item(live, due="2026-12-04T17:30"):
    on(live)
    live.db.message("user", "@pulse remind me to call Sam at 5:30 friday", sid=CHAT, at=time.time() - 5)
    answer = json.loads(asks.handle({"what": "Call Sam about the contract", "when": due}, session_id=CHAT,
                                    home=live.home, now=at("2026-12-03T15:00"), zone=UTC))
    return answer["id"]


def test_its_check_comes_at_the_time_given_and_is_told_even_on_a_wait(live):
    item_id = asked_item(live)
    llm = llm_saying(decision="wait", why="not yet", check_again_hours=2)
    check_now(live, llm, now=at("2026-12-04T17:29"))
    assert llm.calls == []  # not before its time
    check_now(live, llm, now=at("2026-12-04T17:30"))
    row = live.store.followup(item_id)
    assert row["decision"] == "tell" and row["news"] == "Call Sam about the contract"
    assert followup.followup_timing(row)["urgent"] is True


def test_its_check_is_told_to_tell_and_its_turn_says_the_user_asked(live):
    item_id = asked_item(live)
    seen = []

    def llm(instructions, text, schema=None):
        seen.append(instructions)
        return {"decision": "tell", "news": "Time to call Sam about the contract.", "why": "its time came"}, 10

    check_now(live, llm, now=at("2026-12-04T17:31"))
    assert followup.ASKED_INSTRUCTION in seen[0]
    item, row = live.store.item(item_id), live.store.followup(item_id)
    text = followup.text_for(item, row, title="Deploy", zone=UTC)("TAG")
    assert "the user asked Pulse to bring this up now: \"Call Sam about the contract\"" in text


def test_a_done_check_closes_it(live):
    item_id = asked_item(live)
    check_now(live, llm_saying(decision="done", why="they called Sam"), now=at("2026-12-04T18:00"))
    assert live.store.item(item_id)["status"] == "done"


def test_it_never_waits_for_one_of_the_days_slots(live):
    item_id = asked_item(live)
    live.store.set(followup.REMINDERS_TOLD, [at("2026-12-04T17:00")] * 10)
    check_now(live, llm_saying(decision="tell", news="Call Sam.", why="its time"), now=at("2026-12-04T17:30"))
    assert live.store.followup(item_id)["decision"] == "tell"


def test_a_check_moved_sooner_doesnt_bring_it_up_early(live):
    item_id = asked_item(live)
    # "Too late" ratings bring waiting checks closer: an asked one keeps its time.
    live.store.sooner_followups(0.5, at("2026-12-03T15:00"))
    assert live.store.followup(item_id)["next_check_at"] == at("2026-12-04T17:30")
    # A check run early anyway (pulse followups now) is an ordinary one: a wait waits.
    live.store.decide_followup(item_id, decision="", news="", why="", checks=0,
                               next_check_at=at("2026-12-03T16:00"), now=at("2026-12-03T15:00"))
    seen = []

    def llm(instructions, text, schema=None):
        seen.append(instructions)
        return {"decision": "wait", "why": "not yet", "check_again_hours": 2}, 10

    check_now(live, llm, now=at("2026-12-03T16:00"))
    assert followup.ASKED_INSTRUCTION not in seen[0]
    assert live.store.followup(item_id)["decision"] == "wait"


@pytest.mark.parametrize("day", ["2027-03-27", "2027-03-28", "2027-10-31", "2027-11-01"])
def test_a_day_comes_at_its_own_morning_on_a_clock_change(day):
    # #1589: on the spring and autumn changes in Paris the day's check came
    # at 10:00 and 08:00, midnight plus nine hours of elapsed time.
    paris = ZoneInfo("Europe/Paris")
    now = datetime(2026, 12, 15, 8, tzinfo=paris).timestamp()
    due, midnight, check = asks.due_for(day, now=now, zone=paris)
    morning = asks.due_for(day + "T09:00", now=now, zone=paris)[2]
    item = dict(recorded_at=now, kind=followup.COMMITMENT, due=due, due_at=midnight, asked="chat")
    assert (check, followup.first_check(item, zone=paris)) == (morning, morning)
    assert datetime.fromtimestamp(check, paris).hour == followup.REMIND_HOUR


def test_a_day_keeps_its_date_when_the_zone_moves_west():
    # Friday's midnight in Paris is Thursday 23:00 in London: the check still
    # comes Friday morning, on London's clock.
    paris, london = ZoneInfo("Europe/Paris"), ZoneInfo("Europe/London")
    now = datetime(2027, 3, 1, 8, tzinfo=paris).timestamp()
    due, midnight, _ = asks.due_for("2027-03-12", now=now, zone=paris)
    item = dict(recorded_at=now, kind=followup.COMMITMENT, due=due, due_at=midnight, asked="chat")
    assert followup.first_check(item, zone=london) == datetime(2027, 3, 12, 9, tzinfo=london).timestamp()


def test_a_day_scheduled_before_the_fix_moves_to_its_own_morning(live):
    # A row made at midnight plus nine hours, never checked: schedule moves it
    # to 09:00 that day. One already checked keeps its time.
    paris = ZoneInfo("Europe/Paris")
    on(live)
    now = datetime(2027, 3, 20, 8, tzinfo=paris).timestamp()
    ids = [json.loads(asks.handle({"what": what, "when": "2027-03-28"}, session_id=CHAT, home=live.home, now=now,
                                  zone=paris))["id"] for what in ("Call Sam", "Water the plants")]
    midnight = datetime(2027, 3, 28, tzinfo=paris).timestamp()
    old = midnight + followup.REMIND_HOUR * 3600.0
    for checks, item_id in enumerate(ids):
        live.store.decide_followup(item_id, decision="", news="", why="", checks=checks, next_check_at=old, now=now)
    followup.schedule(live.store, now, paris)
    assert live.store.followup(ids[0])["next_check_at"] == datetime(2027, 3, 28, 9, tzinfo=paris).timestamp()
    assert live.store.followup(ids[1])["next_check_at"] == old
