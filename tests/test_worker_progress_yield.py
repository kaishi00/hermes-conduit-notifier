"""The worker must prove both the intent and the means to continue."""
import json

import pytest

from test_turn_end_pushes import paired  # noqa: F401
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


@pytest.mark.parametrize("before", [False, True])
def test_unnotified_second_job_is_competing_evidence(on, hermes, before):
    begin(on, hermes, notify_on_complete=not before)
    work.step_started(WORKER_1, "terminal", {"command": "make other"}, tool_call_id="other")
    work.step_ended(WORKER_1, "terminal", status="ok", tool_call_id="other", result={
        "session_id": "proc_000000000002", "exit_code": 0, "notify_on_complete": before})
    mark(on)
    finish("Still working.")
    assert submitted_to(hermes, BOT_CHAT) and not on.get_meta("held:W1")


@pytest.mark.parametrize("prior,named,quiet", [(True, True, True), (True, False, False), (False, True, False)])
def test_only_old_reported_cards_do_not_block(on, hermes, prior, named, quiet):
    begin(on, hermes)
    on.set_meta(work._SHOWN + "W1", json.dumps({"cards": [{"type": "text"}], "named": named,
                                             "turn": on.get("W1").turn_at - int(prior)}))
    mark(on)
    finish("Still working.")
    assert bool(on.get_meta("held:W1")) == quiet
    if quiet:
        work.turn_started(WORKER_1)


def test_native_hooks_arm_a_routine_wait(on, hermes, monkeypatch, paired):
    from test_work import start
    start()
    hermes.live(BOT_CHAT, transport=object())
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: on.home)
    monkeypatch.setattr(plugin, "_later", lambda *args: None)
    turn = dict(session_id=WORKER_1, turn_id="test-turn", task_id="task", platform="tui")
    plugin._pre_llm_call(**turn, user_message="Build")
    launch = dict(**turn, tool_call_id="build", tool_name="terminal", args={"command": "make test"})
    plugin._pre_tool_call(**launch)
    plugin._post_tool_call(**launch, status="ok", result=json.dumps({"session_id": "proc_1234abcde678",
                                                                  "notify_on_complete": True, "exit_code": 0}))
    args = {"title": "Working", "body": "Still working.", "progress_only": True}
    notice = dict(**turn, tool_call_id="intent", tool_name="conduit_notify", args=args)
    plugin._pre_tool_call(**notice)
    result = plugin.notify_tool.handle(args, session_id=WORKER_1, is_child=plugin._is_child)
    plugin._post_tool_call(**notice, result=result, status="ok")
    plugin._post_llm_call(**turn, assistant_response="Still working.")
    assert json.loads(result).get("progress_requested") is True, result
    assert plugin._progress_quiet(WORKER_1, "test-turn")
    assert work._process_receipts.get((str(on.home), "W1"))
    plugin._on_session_end(**turn, failed=False, interrupted=False, completed=True)
    work.flush_wakes()
    assert not submitted_to(hermes, BOT_CHAT) and WAIT in on.get_meta("held:W1")
    work.turn_started(WORKER_1)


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
