"""A follow-up can return to its own live wait, never to a bare handle."""
import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from test_work import (BOT_CHAT, WORKER_1, _state_db, call, hermes, home, on, plugin, restart,  # noqa: F401
                       submitted_to, work)
from test_work_event_wait import HANDLE, WAIT, begin, finish


@pytest.fixture
def job(monkeypatch):
    # The fake gateway loads __init__ under a separate module, not the package.
    monkeypatch.setattr(sys.modules["conduit_push"], "_compaction_ancestors", plugin._compaction_ancestors,
                        raising=False)
    # No process is launched. Hermes keeps a single record until exit.
    proc = SimpleNamespace(id=HANDLE, parent_session_id=WORKER_1, owner_task_id="original",
                           session_key="chat", started_at=1.0, detached=False, exited=False,
                           notify_on_complete=True, exit_code=None)
    registry = SimpleNamespace(get=lambda handle: proc if handle == HANDLE else None)
    module = SimpleNamespace(process_registry=registry)
    monkeypatch.setitem(sys.modules, "terminal_backends.process_registry", module)
    return proc


def test_follow_up_rejoins_twice_without_an_extra_wake(on, hermes, job):
    begin(on, hermes)
    finish()
    key = (str(on.home), "W1")
    original = work._held_timers[key]
    for _ in range(2):
        previous = work._held[key]
        timer = work._held_timers[key]
        assert call("work_send", {"ref": "W1", "text": "Keep the same job.", "how": "after"})["ok"]
        hermes.calls.clear()  # expected work_send, not another wake
        work.turn_started(WORKER_1)
        finish()
        assert on.get("W1").status == "running" and WAIT in on.get_meta("held:W1")
        assert not submitted_to(hermes, BOT_CHAT)
        assert timer.finished.is_set() and 0 < work._held_timers[key].interval <= original.interval
        work._process_stall(key, previous)
        assert not submitted_to(hermes, WORKER_1)
        work.turn_finished(WORKER_1, failed=False, interrupted=False)
    job.exited = True
    work.turn_started(WORKER_1)
    finish("Result: build passed.")
    wake, = submitted_to(hermes, BOT_CHAT)
    assert "build passed" in wake["text"] and key not in work._held_timers
    assert not on.get_meta("held:W1")


@pytest.mark.parametrize("changes", [{"exited": True}, {"exit_code": 0}, {"detached": True},
                                     {"id": "proc_000000000000"}, {"started_at": 2.0},
                                     {"parent_session_id": "other"}, {"owner_task_id": "other"},
                                     {"session_key": "other"}, {"notify_on_complete": False},
                                     {"notify_on_complete": 1}])
def test_uncertain_owner_or_dead_job_never_rejoins(on, hermes, job, changes):
    begin(on, hermes)
    finish()
    work.turn_started(WORKER_1)
    vars(job).update(changes)
    finish()
    assert on.get("W1").status == "failed" and not on.get_meta("held:W1")
    assert len(submitted_to(hermes, BOT_CHAT)) == 1


@pytest.mark.parametrize("case", ["different", "silent", "lookup_error", "expired", "stopped", "ambiguous"])
def test_followup_needs_original_proof_and_deadline(on, hermes, job, case):
    begin(on, hermes)
    finish()
    key = (str(on.home), "W1")
    if case == "stopped":
        assert call("work_stop", {"ref": "W1"})["status"] == "stopped"
    if case == "expired":
        work._rejoins[key] = work._rejoins[key]._replace(deadline=0)
    work.turn_started(WORKER_1)
    if case == "lookup_error":
        sys.modules["terminal_backends.process_registry"].process_registry.get = lambda _: 1 / 0
    if case == "silent":
        work._process_receipt(on.home, on.get("W1"), WORKER_1,
                              {"session_id": "proc_000000000001", "notify_on_complete": False, "exit_code": 0})
    finish("Waiting for proc_000000000003." if case == "different" else
           "Still working." if case == "ambiguous" else WAIT)
    assert not on.get_meta("held:W1") and key not in work._held_timers
    assert key not in work._rejoins and not submitted_to(hermes, WORKER_1)


def test_live_but_unheld_handle_is_not_authority(on, hermes, job):
    begin(on, hermes)
    finish("Finished a different task.")
    work.turn_started(WORKER_1)
    finish()
    assert on.get("W1").status == "failed"


@pytest.mark.parametrize("marker", [None, "_branched_from", "_reset_from", "_delegate_from", "tool"])
def test_only_verified_compression_can_resume_original_owner(on, hermes, job, marker):
    begin(on, hermes)
    finish()
    tip = WORKER_1 + "b"
    _state_db(on.home, [(WORKER_1, None, "compression"), (tip, WORKER_1, None)])
    with sqlite3.connect(on.home / "state.db") as db:
        for column in ("source TEXT", "started_at REAL", "ended_at REAL", "model_config TEXT"):
            db.execute("ALTER TABLE sessions ADD COLUMN " + column)
        db.execute("UPDATE sessions SET started_at=2, ended_at=3, source=?, model_config=? WHERE id=?",
                   ("tool" if marker == "tool" else "api", json.dumps({marker: WORKER_1} if marker else {}), tip))
    assert work.turn_started(tip)
    work.turn_ended(tip, WAIT)
    work.turn_finished(tip, failed=False, interrupted=False)
    if marker:
        assert on.get("W1").status == "failed" and not on.get_meta("held:W1")
        return
    assert on.get("W1").session_id == tip and on.get("W1").status == "running"
    assert WAIT in on.get_meta("held:W1")
    work.turn_started(tip)


def test_stall_is_not_an_invitation_to_restart_the_deadline(on, hermes, job):
    begin(on, hermes)
    finish()
    key = (str(on.home), "W1")
    work._held_timers[key].cancel()
    work._process_stall(key, work._held[key])
    work.turn_started(WORKER_1)
    finish()
    assert on.get("W1").status == "failed" and key not in work._held_timers


def test_no_durable_reauthorization_from_registry_or_disk(on, hermes, job, monkeypatch):
    begin(on, hermes)
    finish()
    restart(hermes, monkeypatch)
    call("work_list")
    work.turn_started(WORKER_1)
    finish()
    assert on.get("W1").status == "failed" and not on.get_meta("held:W1")


def test_another_launch_is_named_as_the_doubt_not_the_live_job(on, hermes, job):
    begin(on, hermes)
    finish()
    work.turn_started(WORKER_1)
    work.step_started(WORKER_1, "terminal", {"command": "serve"}, tool_call_id="second")
    work.step_ended(WORKER_1, "terminal", status="ok", tool_call_id="second",
                    result=json.dumps({"session_id": "proc_000000000000", "exit_code": 0}))
    finish()
    assert on.get("W1").status == "failed"
    text = submitted_to(hermes, BOT_CHAT)[0]["text"]
    assert "still running" in text and "another background job" in text and "Couldn't verify" not in text


def routine(on, turn="this-turn"):
    """The marking and exact words the brief offers in place of the handle."""
    path = (on.home, WORKER_1, turn, "task", "call", "conduit_notify")
    guard = plugin.explicit_progress.readiness
    guard.started(*path[:3])
    guard.tool_attempt(*path)
    assert guard.progress_result(*path, {"progress_only": True}, {"ok": True, "progress_requested": True}, "ok")
    work.turn_ended(WORKER_1, "Still working.")
    assert plugin._work_turn_finished(WORKER_1, {"turn_id": turn, "completed": True, "failed": False})
    work.flush_wakes()


def test_a_marked_still_working_keeps_the_wait_a_follow_up_interrupted(on, hermes, job):
    begin(on, hermes)
    finish()
    key = (str(on.home), "W1")
    deadline = work._rejoins[key].deadline
    for turn in ("second", "third"):
        assert call("work_send", {"ref": "W1", "text": "Any progress?", "how": "after"})["ok"]
        hermes.calls.clear()
        work.turn_started(WORKER_1)
        routine(on, turn)
        assert on.get("W1").status == "running" and WAIT in on.get_meta("held:W1")
        assert work._rejoins[key].deadline == deadline and not submitted_to(hermes, BOT_CHAT)
    job.exited = True
    work.turn_started(WORKER_1)
    finish("Result: build passed.")
    wake, = submitted_to(hermes, BOT_CHAT)
    assert "build passed" in wake["text"] and on.get("W1").status == "done"


@pytest.mark.parametrize("case", ["exited", "expired", "agent", "news", "no_wait"])
def test_a_marked_still_working_needs_the_live_wait_and_no_news(on, hermes, job, case):
    begin(on, hermes)
    finish("Built the first half." if case == "no_wait" else WAIT)
    key = (str(on.home), "W1")
    if case == "expired":
        work._rejoins[key] = work._rejoins[key]._replace(deadline=0)
    hermes.calls.clear()
    hermes._sessions[f"rt-{BOT_CHAT}"]["running"] = False  # the Bot Chat answered any earlier update
    work.turn_started(WORKER_1)
    if case == "exited":
        job.exited = True
    if case == "agent":
        work.agent_started("child-1", WORKER_1)
    if case == "news":
        assert call("work_progress", {"changed": "Moved the config."}, session_id=WORKER_1)["ok"]
    routine(on)
    assert key not in work._rejoins and key not in work._held_timers
    if case == "agent":  # held for its agent, as any turn with one running is
        assert WAIT not in on.get_meta("held:W1")
        return
    assert not on.get_meta("held:W1") and on.get("W1").status == "done"
    assert submitted_to(hermes, BOT_CHAT)


def test_a_marked_still_working_names_a_second_launch_as_the_doubt(on, hermes, job):
    """As the handle's own words do: the update never says only "Still working."."""
    begin(on, hermes)
    finish()
    hermes.calls.clear()
    work.turn_started(WORKER_1)
    work._process_receipt(on.home, on.get("W1"), WORKER_1,
                          {"session_id": "proc_000000000001", "notify_on_complete": False, "exit_code": 0})
    routine(on)
    assert on.get("W1").status == "failed" and not on.get_meta("held:W1")
    text = submitted_to(hermes, BOT_CHAT)[0]["text"]
    assert "still running" in text and "another background job" in text and "Still working." not in text
