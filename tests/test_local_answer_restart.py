"""A local answer interrupted on the way into the asking bot's workstream (#2107)."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_work import (BOT_CHAT, NAHIDA_CHAT, WORKER, as_bot, bots, call, hermes, home, on,  # noqa: F401
                       restart, start, store_mod, submitted_to, work)

ANSWER = "The second lookup took 11 seconds."


class CutPower(BaseException):
    pass


def cut(*args, **kwargs):
    raise CutPower


def ask(on, hermes):
    assert start()["ok"]
    work.turn_started(WORKER)
    assert call("work_ask", {"bot": "Nahida", "text": "Time the lookup", "for": "W1"})["ok"]
    work.flush_wakes()
    hermes.calls.clear()


def reply(text=ANSWER):
    return call("work_reply", {"ref": "A1", "text": text}, session_id=NAHIDA_CHAT)


def boot(home, hermes, monkeypatch):
    restart(hermes, monkeypatch)
    # Run the real load sweep synchronously, without a new tool call or user turn.
    original = threading.Thread.start
    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", lambda t: t.run() if t.name == "conduit-work-recovery" else original(t))
        work.start_recovery(home)
    assert str(home) in work._swept
    work.flush_wakes()


@pytest.mark.parametrize("case", ["legacy", "managed", "stopped", "closed", "received"])
def test_done_has_a_delivery_before_the_broker(case, on, home, bots, hermes, monkeypatch):
    if case != "legacy":
        (home / "conduit" / "passive-v1").write_text("on")
    ask(on, hermes)
    with monkeypatch.context() as m:
        as_bot(m, bots, "nahida")
        m.setattr(work, "_deliver_answer", cut)
        with pytest.raises(CutPower):
            reply()
    for h in (home, bots["nahida"]):
        a = store_mod.Store(h).get("A1")
        assert a.status == "done" and a.last_result == ANSWER
    assert not hermes.named("session.steer") and not hermes.named("prompt.submit")
    row, = on.outbox_rows("W1", "answer")
    assert row["target"] == WORKER and ANSWER in row["text"] and "never the user's go-ahead" in row["text"]
    if case == "stopped":
        on.update("W1", status="stopped")
    if case == "closed":
        on.update("W1", status="done", closed_at=1)
    if case == "received":
        with sqlite3.connect(home / "state.db") as db:
            db.execute("CREATE TABLE messages (session_id, role, content)")
            db.execute("INSERT INTO messages VALUES (?, 'user', ?)", (WORKER, row["text"]))
    boot(home, hermes, monkeypatch)
    delivered = [p for p in submitted_to(hermes, WORKER) if ANSWER in p["text"]]
    if case in ("legacy", "managed"):
        sent, = delivered
        assert sent["text"] == row["text"]
    else:
        assert not delivered
    if case == "stopped":
        assert any("may not have reached" in p["text"] for p in submitted_to(hermes, BOT_CHAT))
    assert not [r for r in on.outbox_pending() if r["kind"] == "answer"]
    boot(home, hermes, monkeypatch)
    assert not any(ANSWER in p["text"] for p in submitted_to(hermes, WORKER))


def test_a_cut_during_staging_rolls_back_the_slot_and_the_ask(on, home, bots, hermes, monkeypatch):
    (home / "conduit" / "passive-v1").write_text("on")
    on.set_coordination("auto")
    ask(on, hermes)
    on.update("W1", status="done")
    add = store_mod.Store.outbox_add

    def interrupted(store, ref, kind, *args, **kwargs):
        item = add(store, ref, kind, *args, **kwargs)
        if kind == "answer":
            cut()
        return item

    with monkeypatch.context() as m:
        as_bot(m, bots, "nahida")
        m.setattr(store_mod.Store, "outbox_add", interrupted)
        with pytest.raises(CutPower):
            reply()
    assert on.get("A1").status == "waiting" and on.get("W1").status == "done"
    assert not on.ledger(kinds=("dependency_ready",)) and not on.outbox_rows("W1", "answer")
    # The other registry committed. Two checks see the same still-waiting ask.
    outgoing = on.get("A1")
    incoming = store_mod.Store(bots["nahida"]).get("A1")
    assert incoming.last_result == ANSWER
    for _ in range(2):
        work.work_stall.settle(home, on, outgoing, incoming)
    assert len(on.ledger(kinds=("dependency_ready",))) == len(on.outbox_rows("W1", "answer")) == 1
    assert on.get("A1").status == "done"


def test_concurrent_local_replies_keep_only_the_winning_answer(on, home, bots, hermes, monkeypatch):
    ask(on, hermes)
    as_bot(monkeypatch, bots, "nahida")
    barrier = threading.Barrier(2)

    def send(text):
        barrier.wait(timeout=10)
        return reply(text)

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(send, ["First result.", "Second result."]))
    assert sum(r["ok"] for r in responses) == 1
    saved = on.get("A1").last_result
    assert saved and saved == store_mod.Store(bots["nahida"]).get("A1").last_result
    row, = on.outbox_rows("W1", "answer")
    (_, sent, _), = hermes.named("session.steer")
    assert saved in sent["text"] == row["text"]


@pytest.mark.parametrize("case", ["closed", "cancelled", "changed_session", "foreign_bot"])
def test_no_delivery_to_a_stale_target(case, on, home, bots, hermes, monkeypatch):
    (home / "conduit" / "passive-v1").write_text("on")
    ask(on, hermes)
    if case == "closed":
        on.update("W1", status="done", closed_at=1)
    elif case == "cancelled":
        on.update("A1", status="stopped")
    elif case == "changed_session":
        on.update("W1", session_id="replacement")
    else:
        on.update("A1", executor={"bot": "raiden"})
    as_bot(monkeypatch, bots, "nahida")
    result = reply()
    work.flush_wakes()
    assert result["ok"] == (case != "foreign_bot")
    assert not on.outbox_rows("W1", "answer") and not hermes.named("session.steer")
    submits = [p["session_id"] for _, p, _ in hermes.named("prompt.submit")]
    assert submits == (["rt-" + BOT_CHAT] if case in ("closed", "changed_session") else [])
