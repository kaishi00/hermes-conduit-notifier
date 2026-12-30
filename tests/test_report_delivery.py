"""A worker saved its report but the Bot Chat update went unconfirmed (#2081)."""
import json
import sqlite3

import pytest

from test_assignment_runtime import (BOT_CHAT, WORKER, assign, bots, call, end, hermes, home, launch, on, rt, runtime,
                                     snapshot, work)

# Exercise the real wake against test_work's in-memory Hermes session methods.
wake = work.work_broker.Broker.wake


def card(on):
    return work.app_list(on.home)["work"][0]


@pytest.mark.parametrize("response", ["permission_denied", "SESSION_OWNER_BUSY", "queued", "unconfirmed"])
def test_report_delivery(response, runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, "wake", wake)
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    monkeypatch.setattr(work, "WAKE_OWNER_BUSY_RETRY_S", 60)
    if response == "permission_denied":
        # A Desktop worker whose Bot Chat still names the previous principal.
        with sqlite3.connect(runtime.db) as db:
            db.execute("ALTER TABLE session_admissions ADD COLUMN intent TEXT DEFAULT 'queue'")
            for name in ("created_source", "user_id", "chat_type", "chat_id", "parent_session_id", "session_key"):
                db.execute("ALTER TABLE sessions ADD COLUMN " + name + " TEXT")
            db.execute("UPDATE sessions SET user_id='owner',chat_type='dm',chat_id=id,session_key='agent:herta:local:dm:'||id")
            db.execute("UPDATE sessions SET source='gui',created_source='desktop' WHERE id=?", (WORKER,))
            db.execute("INSERT INTO session_admissions VALUES (NULL,?,'owner','initial','started',NULL,'{}','queue')", (WORKER,))
            db.execute("UPDATE sessions SET user_id='previous' WHERE id=?", (BOT_CHAT,))
        assert call("work_progress", {"assignment": "completed"}, WORKER)["error"] == "assignment_scope"
        assert any(e["text"] == "intent-denied" and json.loads(e["detail"])["gate"] == "worker-source"
                   for e in on.ledger(kinds=("runtime",)))
    if response != "queued":
        reason = work.work_broker.OWNER_UNCONFIRMED if response == "unconfirmed" else response
        hermes.refuse["prompt.submit"] = {"code": 403 if response == "permission_denied" else 4090, "message": "private detail", "data": {"reason": reason}}
    end(runtime, "The saved report.", None)
    row = card(on)
    assert row["status"] == "waiting" and row["assignment_state"] == "blocked"
    assert row["session_id"] == WORKER and on.get("W1").last_result == "The saved report."
    assert not row["error"] and not row["result"] and not runtime.messages[BOT_CHAT]
    assert row.get("report_delivery_unconfirmed", False) is (response in ("permission_denied", "unconfirmed"))
    assert card(on) == row
    if response == "SESSION_OWNER_BUSY":
        assert any(item["kind"] == "line" for item in on.outbox_pending())
        hermes.refuse.clear()
        work.flush_wakes()
        assert not card(on).get("report_delivery_unconfirmed")
    assert not [item for item in on.outbox_pending() if item["kind"] in ("wake", "line")]
    work.flush_wakes()
    assert len(hermes.named("prompt.submit")) == (2 if response == "SESSION_OWNER_BUSY" else 1)
    assert rt.state(on, "W1") == "blocked"


def test_the_refusal_belongs_only_to_that_report(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, "wake", wake)
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    hermes.refuse["prompt.submit"] = {"code": 403, "message": "permission_denied"}
    end(runtime, "Identical report.", None)
    assert card(on)["report_delivery_unconfirmed"]
    on.update("W1", pinned_at=1)
    assert card(on)["report_delivery_unconfirmed"]
    assert on.get("W1").last_result == "Identical report."
    hermes.refuse.clear()
    on.update("W1", status="running")
    work.turn_started(WORKER)
    end(runtime, "Identical report.", None)
    assert card(on)["assignment_state"] == "blocked"
    assert "report_delivery_unconfirmed" not in card(on)


def test_no_guessing_from_another_wake_or_report_text(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, "wake", wake)
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    end(runtime, "Saved.", None)
    line, = on.outbox_rows("W1", "line")
    assert line["outcome"] == "queued"
    # A different wake failed, even with the very same words.
    other = on.outbox_add("", "line", BOT_CHAT, line["text"])
    on.outbox_done(other, "refused")
    assert "report_delivery_unconfirmed" not in card(on)
    on.outbox_done(line["id"], "refused")
    assert card(on)["report_delivery_unconfirmed"]
    with on._db() as db:
        db.execute("UPDATE outbox SET target='different-chat' WHERE id=?", (line["id"],))
    assert "report_delivery_unconfirmed" not in card(on)


def test_an_update_too_old_to_send_after_a_restart(runtime, on, hermes, monkeypatch):
    # Held for a busy chat when Hermes stopped, and too old when it came back: nothing is pending any more.
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, "wake", wake)
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    monkeypatch.setattr(work, "WAKE_OWNER_BUSY_RETRY_S", 60)
    monkeypatch.setattr(work, "_hosted_elsewhere", lambda host: False)
    hermes.refuse["prompt.submit"] = {"code": 4090, "message": "busy", "data": {"reason": "SESSION_OWNER_BUSY"}}
    end(runtime, "The saved report.", None)
    line, = on.outbox_rows("W1", "line")
    work._replay(on.home, on)
    assert "report_delivery_unconfirmed" not in card(on)  # still this process's to send
    with on._db() as db:
        db.execute("UPDATE outbox SET created_at=? WHERE id=?", (line["created_at"] - work.REPLAY_MAX_S - 60, line["id"]))
    work._replay(on.home, on)
    assert not on.outbox_pending()
    assert card(on)["report_delivery_unconfirmed"]
    assert len(hermes.named("prompt.submit")) == 1


@pytest.mark.parametrize("told", [False, True])
def test_a_report_sent_while_its_job_ran(told, runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, "wake", wake)
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    launch(runtime, "proc_0123456789ab", 61)
    hermes.refuse["prompt.submit"] = {"code": 403, "message": "permission_denied"}
    end(runtime, "Half of it is done.", None)
    assert (card(on)["status"], card(on)["assignment_state"]) == ("running", "waiting")
    assert "report_delivery_unconfirmed" not in card(on)  # it goes on by itself
    if told:
        hermes.refuse.clear()
    rt.escalate(on, snapshot(on), "assignment deadline reached")
    assert (card(on)["status"], card(on)["assignment_state"]) == ("waiting", "blocked")
    assert "report_delivery_unconfirmed" not in card(on)  # the notice of that is still to go out
    work.flush_wakes()
    assert on.get("W1").last_result == "Half of it is done."
    # Told that the wait ran out, the bot has something to check, whatever became of the report.
    assert card(on).get("report_delivery_unconfirmed", False) is not told


def test_a_condensed_chat_keeps_the_hint(runtime, on, hermes, monkeypatch):
    from test_semantic_routes import routes
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, "wake", wake)
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    hermes.refuse["prompt.submit"] = {"code": 403, "message": "permission_denied"}
    end(runtime, "The saved report.", None)
    monkeypatch.setattr(work.work_intent, "chain", lambda home, sid: [sid, WORKER])
    assert routes.compact(on, on.get("W1"), "condensed")
    assert card(on)["session_id"] == "condensed" and card(on)["report_delivery_unconfirmed"]


@pytest.mark.parametrize("body, first, second, shown", [
    ("", "denied", "denied", True),
    ("[SILENT]", "denied", "denied", True),
    ("Still working.", "denied", "denied", True),
    ("", "denied", "busy", False),
    ("", "denied", "queued", False),
    ("", "queued", "denied", False),
    ("", "other_chat", "denied", False),
    ("", "unreadable", "denied", False),
])
def test_a_quiet_process_notice_keeps_only_the_delivery_hint(
        runtime, on, hermes, monkeypatch, body, first, second, shown):
    from test_assignment_runtime import admit
    from test_work import _turns_db

    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, "wake", wake)
    monkeypatch.setattr(work, "_coordinator_busy", lambda *_: False)
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    monkeypatch.setattr(work, "WAKE_OWNER_BUSY_RETRY_S", 60)
    denial = {"code": 4001, "message": "denied", "data": {"reason": "permission_denied"}}
    if first != "queued":
        hermes.refuse["prompt.submit"] = denial
    job = launch(runtime, "proc_0123456789ab", 61)
    report = "Saved observation ✓"
    end(runtime, report, None)
    assert on.get("W1").last_result == report and rt.state(on, "W1") == "waiting"
    first_line, = on.outbox_rows("W1", "line")
    assert first_line["outcome"] == ("queued" if first == "queued" else "refused")
    if first == "other_chat":
        with on._db() as db:
            db.execute("UPDATE outbox SET target='another-chat' WHERE id=?", (first_line["id"],))
    if first == "unreadable":
        import importlib
        def unavailable(*args):
            raise sqlite3.OperationalError("synthetic read failure")
        monkeypatch.setattr(importlib.import_module(work.__package__ + ".work_resolution"), "kept_report_key", unavailable)

    admit(runtime, job)
    work.turn_started(WORKER)
    _turns_db(on.home, WORKER, [("assistant", report, None),
                                ("user", f"[IMPORTANT: Background process {job.id} completed (exit code 0).]", None),
                                ("assistant", body, None)])
    hermes.refuse.clear()
    if second == "denied":
        hermes.refuse["prompt.submit"] = denial
    if second == "busy":
        hermes.refuse["prompt.submit"] = {"code": 4090, "message": "busy", "data": {"reason": "SESSION_OWNER_BUSY"}}
    end(runtime, body, None)
    saved = on.get("W1")
    assert saved.last_result == (report + "\n\n" + work.AFTER_REPORT + body if body else report)
    row = card(on)
    assert (row["status"], row["assignment_state"]) == ("waiting", "blocked")
    assert bool(row.get("report_delivery_unconfirmed")) == shown
    assert "retry_notification" not in row["actions"] and "notification" not in row
    assert card(on) == row and on.get("W1") == saved
    if shown:
        last = next(line for line in on.outbox_rows("W1", "line") if line["id"] != first_line["id"])
        assert last["outcome"] == "refused"
        assert not work.app_act(on.home, "W1", "retry_notification", {"notification_id": rt.token(last["id"])})["ok"]
    assert len(hermes.named("prompt.submit")) == 2
    if second == "busy":
        assert on.outbox_pending()
        hermes.refuse.clear()
        work.flush_wakes()
        assert not card(on).get("report_delivery_unconfirmed")
