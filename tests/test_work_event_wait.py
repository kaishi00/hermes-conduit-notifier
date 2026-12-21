"""A notified process owns the continuation. No extra turn just for waiting."""
import json

import pytest

from test_work import (BOT_CHAT, WORKER_1, call, hermes, home, on, restart, start,  # noqa: F401
                       submitted_to, work)


HANDLE = "proc_1234abcde678"
WAIT = f"Waiting for {HANDLE}."


def begin(on, hermes, **overrides):
    start()
    hermes.live(BOT_CHAT, transport=object())
    work.turn_started(WORKER_1)
    session = overrides.pop("parent_session_id", WORKER_1)
    entry = {"session_id": HANDLE, "exit_code": 0, "notify_on_complete": True, **overrides}
    work.step_started(session, "terminal", {"command": "make test"}, tool_call_id="launch")
    work.step_ended(session, "terminal", status="ok", tool_call_id="launch", result=json.dumps(entry))
    hermes.calls.clear()


def finish(text=WAIT, failed=False):
    work.turn_ended(WORKER_1, text)
    work.turn_finished(WORKER_1, failed=failed, interrupted=False)
    work.flush_wakes()


def test_yield_and_completion_without_intermediate_report(on, hermes):
    begin(on, hermes)
    finish()
    assert on.get("W1").status == "running"
    assert not submitted_to(hermes, BOT_CHAT)
    assert HANDLE in call("work_read", {"ref": "W1"})["waiting_for"]
    assert HANDLE in on.get_meta("held:W1")
    work.turn_finished(WORKER_1, failed=False, interrupted=False)
    key = (str(on.home), "W1")
    prior = work._held[key]
    work._settle_held(key)  # a cancelled timer from a prior child turn
    assert work._held[key] is prior
    work.turn_started(WORKER_1)  # native completion, ordinary steering or urgent input
    work._process_stall(key, prior)
    finish("The build failed; evidence: tests.log")
    assert not on.get_meta("held:W1") and key not in work._held_timers
    wake, = submitted_to(hermes, BOT_CHAT)
    assert "tests.log" in wake["text"] and not submitted_to(hermes, WORKER_1)


@pytest.mark.parametrize("changes", [{"notify_on_complete": False}, {"parent_session_id": BOT_CHAT},
                                     {"session_id": "proc_000000000000"}, {"error": "refused"}])
def test_no_proven_continuation_is_actionable(on, hermes, changes):
    begin(on, hermes, **changes)
    finish()
    assert not on.get_meta("held:W1") and on.get("W1").status == "failed"
    assert HANDLE in submitted_to(hermes, BOT_CHAT)[0]["text"]


@pytest.mark.parametrize("text", [WAIT + " Blocked; need approval.", "Finished."])
def test_ordinary_report_never_held(on, hermes, text):
    begin(on, hermes)
    finish(text)
    assert on.get("W1").status == "done" and text in submitted_to(hermes, BOT_CHAT)[0]["text"]


def test_restart_never_relaunches(on, hermes, monkeypatch):
    begin(on, hermes)
    finish()
    restart(hermes, monkeypatch)
    call("work_list")
    work.flush_wakes()
    assert not submitted_to(hermes, WORKER_1)
    assert HANDLE in submitted_to(hermes, BOT_CHAT)[-1]["text"]
    assert on.get("W1").status == "interrupted"


def test_stop_disarms_the_backstop(on, hermes):
    begin(on, hermes)
    finish()
    key = (str(on.home), "W1")
    prior = work._held[key]
    assert call("work_stop", {"ref": "W1"})["status"] == "stopped"
    work._process_stall(key, prior)
    assert not submitted_to(hermes, WORKER_1) and not on.get_meta("held:W1")


def test_receipt_cannot_be_reused_next_turn(on, hermes):
    begin(on, hermes)
    finish("Other action required.")
    work.turn_started(WORKER_1)
    finish()
    assert on.get("W1").status == "failed" and not on.get_meta("held:W1")


def test_wait_does_not_mask_screen_input(on, hermes):
    begin(on, hermes)
    assert call("work_progress", {"screen": "Sign in"}, session_id=WORKER_1)["ok"]
    finish()
    assert "Sign in" in submitted_to(hermes, BOT_CHAT)[-1]["text"]
    assert not on.get_meta("held:W1")


def test_stall_resumes_owner_once(on, hermes):
    begin(on, hermes)
    finish()
    key = (str(on.home), "W1")
    held = work._held[key]
    work._held_timers[key].cancel()
    work._process_stall(key, held)
    work._process_stall(key, held)
    message, = submitted_to(hermes, WORKER_1)
    assert HANDLE in message["text"] and "do not restart" in message["text"]
    assert not submitted_to(hermes, BOT_CHAT)
