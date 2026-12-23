"""The collect_reports setting: finished reports wait for each other (notifier issue 1877)."""
import pytest

from test_work import (BOT_CHAT, call, hermes, home, on, restart, start, submitted_to, work)  # noqa: F401

KEY_OF = lambda home: (str(home), BOT_CHAT)  # noqa: E731
W1, W2 = "20261031_work_1", "20261031_work_2"


@pytest.fixture
def collecting(on, hermes, monkeypatch):
    """Two workstreams under a Bot Chat that collects for 3 minutes; the wake timer is pinned long."""
    monkeypatch.setattr(work, "WAKE_BATCH_S", 7.0)
    work._collect_until.clear()
    on.set_collect_reports(3)
    first = start(title="One")
    second = start(title="Two", instructions="Find out why the signup page is slow.")
    assert first["ok"] and second["ok"], (first, second)
    hermes.live(BOT_CHAT, transport=object())
    hermes.calls.clear()
    yield on
    for _lines, timer in list(work._wakes.values()):
        if timer is not None:
            timer.cancel()
    work._wakes.clear()
    work._collect_until.clear()


def finish(session, text="Done it.", failed=False):
    work.turn_started(session)
    work.turn_ended(session, text)
    work.turn_finished(session, failed=failed, interrupted=False)


def waiting(on):
    lines, timer = work._wakes[KEY_OF(on.path.parent.parent)]
    return lines, timer.interval


def test_default_is_off_and_a_report_goes_in_the_usual_few_seconds(on, hermes, monkeypatch):
    monkeypatch.setattr(work, "WAKE_BATCH_S", 7.0)
    start()
    assert on.collect_reports() == 0 and work.app_settings(on.path.parent.parent)["collect_reports"] == 0
    finish(W1)
    lines, interval = waiting(on)
    assert interval == 7.0 and len(lines) == 1
    work.flush_wakes()


def test_a_finished_report_waits_the_chosen_minutes(collecting):
    finish(W1)
    lines, interval = waiting(collecting)
    assert interval == 180.0 and "W1" in lines[0]


def test_later_reports_join_without_pushing_the_deadline_back(collecting):
    finish(W1)
    key = KEY_OF(collecting.path.parent.parent)
    until, timer = work._collect_until[key], work._wakes[key][1]
    finish(W2)
    lines, interval = waiting(collecting)
    assert len(lines) == 2 and interval == 180.0
    assert work._collect_until[key] == until and work._wakes[key][1] is timer


def test_collected_reports_share_one_update(collecting, hermes):
    finish(W1)
    finish(W2)
    work.flush_wakes()
    wake, = submitted_to(hermes, BOT_CHAT)
    assert "W1" in wake["text"] and "W2" in wake["text"]
    assert work._collect_until == {}


def test_a_failure_takes_the_waiting_reports_with_it_at_once(collecting, hermes):
    finish(W1)
    finish(W2, "boom", failed=True)
    lines, interval = waiting(collecting)
    assert interval == 7.0 and len(lines) == 2
    assert work._collect_until == {}
    work.flush_wakes()
    wake, = submitted_to(hermes, BOT_CHAT)
    assert "W1" in wake["text"] and "W2" in wake["text"] and "failed" in wake["text"]


def test_a_failure_first_is_not_delayed(collecting):
    finish(W1, "boom", failed=True)
    assert waiting(collecting)[1] == 7.0


def test_a_question_takes_the_waiting_reports_with_it_at_once(collecting):
    finish(W1)
    work.turn_started(W2)
    work.needs_you(W2, "Pick a region", question=True)
    lines, interval = waiting(collecting)
    assert interval == 7.0 and len(lines) == 2


def test_work_ready_for_the_user_is_not_delayed(collecting):
    work.turn_started(W1)
    call("work_progress", {"steps": [{"step": "Draft", "state": "done"}], "ready": True}, session_id=W1)
    work.turn_ended(W1, "Here's the draft.")
    work.turn_finished(W1, failed=False, interrupted=False)
    assert waiting(collecting)[1] == 7.0


@pytest.mark.parametrize("state", ["needs_input", "blocked"])
def test_managed_work_that_did_not_plainly_finish_is_not_delayed(collecting, monkeypatch, state):
    monkeypatch.setattr(work.work_runtime, "state", lambda *args, **kwargs: state)
    finish(W1)
    assert waiting(collecting)[1] == 7.0


def test_work_for_another_bots_ask_is_not_delayed(collecting):
    ask = collecting.add("ask_in", title="Peer asks", requested_by={"bot": "nahida"}, status="running")
    collecting.update("W1", requested_by={"ask": ask.ref})
    finish(W1)
    assert waiting(collecting)[1] == 7.0


def test_a_restart_keeps_collected_lines_and_sends_each_once(collecting, hermes, monkeypatch):
    finish(W1)
    finish(W2)
    pending = [row for row in collecting.outbox_pending() if row["kind"] == "line"]
    assert len(pending) == 2  # kept until the update is sent
    for _lines, timer in list(work._wakes.values()):
        timer.cancel()
    work._wakes.clear()
    work._wake_items.clear()  # the old process's memory is gone
    work._collect_until.clear()
    restart(hermes, monkeypatch)
    call("work_list")
    work.flush_wakes()
    wake, = submitted_to(hermes, BOT_CHAT)
    assert wake["text"].count("W1") >= 1 and wake["text"].count("W2") >= 1
    assert not [row for row in collecting.outbox_pending() if row["kind"] == "line"]
    work.flush_wakes()
    assert len(submitted_to(hermes, BOT_CHAT)) == 1


def test_the_setting_is_read_and_changed_with_the_other_work_settings(on, home):
    assert work.app_settings(home)["collect_reports_choices"] == [0, 1, 3, 5]
    assert work.app_set_settings(home, {"collect_reports": 3})["collect_reports"] == 3
    assert on.collect_reports() == 3
    for bad in (2, 60, "3", True, None, -1):
        answer = work.app_set_settings(home, {"collect_reports": bad})
        assert answer["ok"] is False and on.collect_reports() == 3
    assert work.app_set_settings(home, {"collect_reports": 0})["collect_reports"] == 0


def test_an_unknown_stored_value_means_off(on):
    on.set_meta("collect_reports", "9999")
    assert on.collect_reports() == 0
    on.set_meta("collect_reports", "soon")
    assert on.collect_reports() == 0
