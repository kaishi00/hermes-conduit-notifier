"""The worker must prove both the intent and the means to continue."""
import pytest

from test_work import (BOT_CHAT, WORKER_1, call, hermes, home, on, plugin, submitted_to, work)  # noqa: F401
from test_work_event_wait import WAIT, begin


def mark(on):
    path = (on.home, WORKER_1, "this-turn", "task", "call", "conduit_notify")
    guard = plugin.explicit_progress.readiness
    guard.started(*path[:3])
    guard.tool_attempt(*path)
    assert guard.progress_result(*path, {"progress_only": True}, {"ok": True, "progress_requested": True}, "ok")


def finish(text, **changes):
    work.turn_ended(WORKER_1, text)
    assert plugin._work_turn_finished(WORKER_1, {"turn_id": "this-turn", "completed": True,
                                               "failed": False, **changes})
    work.flush_wakes()


def test_unsettled_step_keeps_the_reporting_path(on, hermes):
    begin(on, hermes)
    work.step_started(WORKER_1, "terminal", {"command": "other"}, tool_call_id="other")
    mark(on)
    finish("Still working.")
    assert submitted_to(hermes, BOT_CHAT) and not on.get_meta("held:W1")


def test_routine_does_not_wake_then_real_result_arrives_once(on, hermes):
    begin(on, hermes)
    mark(on)
    finish("Still working.")
    assert not submitted_to(hermes, BOT_CHAT) and on.get("W1").status == "running"
    assert WAIT in on.get_meta("held:W1")
    work.turn_started(WORKER_1)
    finish("Completed: result.txt", turn_id="new")
    message, = submitted_to(hermes, BOT_CHAT)
    assert "result.txt" in message["text"]


@pytest.mark.parametrize("text", ["Blocked", "Approved", "Depends on W2", "Still working. Correction.",
                                  "Still working. Need a decision?", "", "Done", "[SILENT]"])
def test_not_a_classifier(on, hermes, text):
    begin(on, hermes)
    mark(on)
    finish(text)
    assert submitted_to(hermes, BOT_CHAT) and not on.get_meta("held:W1")


@pytest.mark.parametrize("case", ["ready", "screen", "changed", "assumes", "found", "no_notify", "other_turn",
                                  "revoked", "failure", "incomplete", "no_intent", "multiple"])
def test_missing_proof_or_news_is_not_quiet(on, hermes, case):
    begin(on, hermes, notify_on_complete=case != "no_notify")
    if case in ("ready", "screen", "changed", "assumes", "found"):
        assert call("work_progress", {case: True if case == "ready" else "Hold."}, session_id=WORKER_1)["ok"]
    if case == "multiple":
        work._process_receipt(on.home, on.get("W1"), WORKER_1,
                              {"session_id": "proc_000000000001", "exit_code": 0, "notify_on_complete": True})
    if case != "no_intent":
        mark(on)
    if case == "revoked":
        plugin.explicit_progress.readiness.tool_attempt(on.home, WORKER_1, "this-turn", "task", "next", "terminal")
    finish("Still working.", turn_id="old" if case == "other_turn" else "this-turn",
           failed=case == "failure", completed=case != "incomplete")
    assert submitted_to(hermes, BOT_CHAT) and not on.get_meta("held:W1")
