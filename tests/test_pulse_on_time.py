"""A reminder with a time of its own comes at that time, not at the next memory run (notifier issue 2084)."""

import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from test_pulse import ROOT, SID, _load, pulse
from test_pulse_followup import CHAT, commitment, live, promise  # noqa: F401 — the fixture

followup = _load("conduit_push.pulse_followup", ROOT / "pulse_followup.py")
asks = _load("conduit_push.pulse_asks", ROOT / "pulse_asks.py")
UTC = timezone.utc


class Llm:
    """Pulse's model: each check says tell. ``hold`` keeps a memory call waiting."""

    def __init__(self):
        self.checks, self.hold, self.reading = [], None, threading.Event()

    def complete_structured(self, *, purpose, input, **_):
        usage = types.SimpleNamespace(total_tokens=11)
        if purpose != "pulse follow-up":
            self.reading.set()
            if self.hold is not None:
                self.hold.wait(10)
            return types.SimpleNamespace(parsed={"items": []}, usage=usage)
        self.checks.append(input[0]["text"])
        return types.SimpleNamespace(parsed={"decision": "tell", "news": "Take the bread out.", "why": "It's time."},
                                     usage=usage)


@pytest.fixture
def timed(live, monkeypatch):
    live.store.set("memory", True)
    live.store.set("followups", True)
    live.llm = pulse._ctx.llm = Llm()
    for name in ("_memory_thread", "_reminders_thread", "_next_reminder_at"):
        monkeypatch.setattr(pulse, name, None)
    monkeypatch.setattr(pulse, "_stop", threading.Event())
    monkeypatch.setattr(pulse, "report_zone", lambda *_: UTC)
    pulse._wake.clear()
    yield live
    pulse._stop.set()
    if live.llm.hold is not None:
        live.llm.hold.set()
    for thread in (pulse._memory_thread, pulse._reminders_thread):
        if thread is not None:
            thread.join(5)


def ask(live, now, minutes=2):
    """"Remind me in ``minutes``"; when it's due."""
    when = (datetime.fromtimestamp(now, UTC) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M")
    item = asks.add(live.store, live.home, what="Take the bread out", when=when, now=now, zone=UTC)
    return item["id"], item["at"]


def test_a_short_reminder_goes_at_its_time_between_memory_runs(timed):
    now = time.time()
    timed.store.set("memory_run_at", now)  # memory just ran: its next run is five minutes off
    item_id, due = ask(timed, now)
    pulse.tick(due - 20)
    assert pulse._reminders_thread is None and timed.sent() == []
    assert pulse._pause(due - 20) == pytest.approx(20)  # the loop wakes for it, not at its next TICK_S
    pulse.tick(due)
    pulse._reminders_thread.join(5)
    assert len(timed.llm.checks) == 1 and timed.store.followup(item_id)["decision"] == "tell"
    assert pulse._wake.is_set()  # and sends it at once
    pulse.tick(due + 1)
    [sent] = timed.sent()
    assert "Take the bread out." in sent
    assert timed.store.get("memory_run_at") == now  # with no memory run for it
    assert timed.store.get("followup_today")["tokens"] == 11
    assert timed.store.get("followup_usage") == {"checks": 1, "tokens": 11, "failed": 0}


def test_it_doesnt_wait_for_a_memory_run_still_reading_chats(timed, monkeypatch):
    now = time.time()
    monkeypatch.setattr(pulse.memory, "IDLE_S", 0.0)
    timed.store.set("memory_since", now - 3600)
    timed.db.message("user", "How do I bake bread?", sid=CHAT, at=now - 60)
    timed.db.message("assistant", "Like this.", sid=CHAT, at=now - 50)
    timed.llm.hold = threading.Event()
    item_id, due = ask(timed, now)
    timed.store.set("memory_requested", True)
    pulse.tick(now)
    assert timed.llm.reading.wait(5)
    pulse.tick(due)
    pulse._reminders_thread.join(5)
    assert pulse._memory_thread.is_alive() and timed.store.followup(item_id)["decision"] == "tell"
    pulse.tick(due + 1)
    assert len(timed.sent()) == 1
    timed.llm.hold.set()
    pulse._memory_thread.join(5)
    assert len(timed.llm.checks) == 1  # the memory run left it alone


def test_the_memory_run_leaves_timed_reminders_and_checks_the_rest(timed):
    now = time.time()
    asked, _ = ask(timed, now - 600)
    said = commitment(timed, due="2026-12-04T17:30", due_at=now + 60)
    other = promise(timed)
    timed.store.set(followup.NOW_REQUESTED, now)  # every check due now
    timed.store.claim_leader(pulse._owner, pulse.LEADER_TTL_S, time.time())
    pulse._wake.clear()
    pulse._memory_run(timed.home, SID, now, threading.Event())
    assert timed.store.followup(other)["checks"] == 1
    assert timed.store.followup(asked)["checks"] == timed.store.followup(said)["checks"] == 0
    assert pulse._wake.is_set()  # the next tick checks them, one just remembered included
    assert set(followup.reminders_due(timed.store, time.time())[0]) == {asked, said}


@pytest.mark.parametrize("off", ["memory", "followups", "budget"])
def test_no_check_starts_when_pulse_wouldnt_make_it(timed, off):
    now = time.time()
    _, due = ask(timed, now)
    timed.store.set("memory_run_at", due)
    if off == "budget":
        day = datetime.fromtimestamp(due, UTC).strftime("%Y-%m-%d")
        timed.store.set("followup_today", {"day": day, "tokens": 10 ** 9})
    else:
        timed.store.set(off, False)
    pulse.tick(due)
    assert pulse._reminders_thread is None and timed.llm.checks == []


def test_the_loop_waits_its_usual_time_with_no_reminder_soon(timed):
    now = time.time()
    timed.store.set("memory_run_at", now)
    ask(timed, now, minutes=60)
    pulse.tick(now)
    assert pulse._pause(now) == pulse.TICK_S


def test_one_added_between_ticks_and_due_soon_wakes_the_loop(timed):
    now = 1_800_000_000.0
    ask(timed, now, minutes=60)
    assert not pulse._wake.is_set()
    ask(timed, now, minutes=1)
    assert pulse._wake.is_set()


def test_one_given_a_place_during_its_check_waits_for_the_place(timed, monkeypatch):
    now = time.time()
    item_id, due = ask(timed, now)
    timed.store.set("memory_run_at", due)
    said, answer = timed.store.item, timed.llm.complete_structured
    placed = []
    monkeypatch.setattr(timed.store.__class__, "item",
                        lambda self, wanted: {**said(wanted), "place_words": "at Costco" if placed else ""})
    timed.llm.complete_structured = lambda **kwargs: (placed.append(1), answer(**kwargs))[1]
    pulse.tick(due)
    pulse._reminders_thread.join(5)
    assert timed.llm.checks and timed.store.followup(item_id)["decision"] == ""


def test_a_run_over_midnight_keeps_the_new_days_count(live):
    live.store.add_daily_tokens("followup_today", "2026-12-11", 25)
    assert live.store.add_daily_tokens("followup_today", "2026-12-10", 40) == 65
    assert live.store.get("followup_today") == {"day": "2026-12-11", "tokens": 65}


def test_only_a_commitment_with_a_time_has_its_own(live):
    plain = {"kind": "commitment", "due": "2026-12-04", "asked": "", "place_words": ""}
    assert not followup.has_its_time(plain)
    assert followup.has_its_time({**plain, "asked": "chat"})
    assert followup.has_its_time({**plain, "due": "2026-12-04T17:30"})
    assert not followup.has_its_time({**plain, "due": "2026-12-04T17:30", "place_words": "at Costco"})
    assert not followup.has_its_time({**plain, "kind": "promise", "due": "2026-12-04T17:30"})
