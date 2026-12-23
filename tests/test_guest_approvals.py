"""Approvals in a guest's turn go to that guest, Always allow is kept per guest per bot, and Stop."""
import logging
import sqlite3
import sys
import threading
import time
import types

import pytest

from test_guest_loop import (KEY, WAIT, FakeApi, FakeLane, Waits, _frame, add_guest, api,  # noqa: F401
                             approval_frame, handlers, ledger_module, lane, loop, loop_module, make_loop, peer, protocol, records, records_module, replies,
                             root, send, settle, turns)
from test_turn_end_pushes import plugin, pushed  # noqa: F401 — fixtures


def _until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(loop_module, "BATCH_INTERVAL_S", 0.01)


def asking(api, request_id, text="Done.", lead=None, **approval):
    """A turn that asks one approval and finishes once it's answered."""
    first = _frame("run.started", {"run_id": "run_1"}) + (lead or b"")
    return Waits(api, [first, approval_frame(request_id, **approval), WAIT,
                       _frame("assistant.delta", {"delta": text}), _frame("assistant.completed", {"content": text}),
                       _frame("run.completed", {"usage": {}}), _frame("done", {})])


def answer(turn, prompt, choice, req=None):
    return {"req": req or f"a-{turn}-{choice}"[:64], "turn": turn, "prompt": prompt, "choice": choice}


def approvals(api):
    return [r for r in api.requests if r["path"].endswith("/approval")]


def prompts(lane, device):
    return lane.to(device, protocol.PROMPT)


def chat_of(root, turn_id):
    return ledger_module.Ledger(root).get(turn_id).chat_id


# --- The guest is asked -----------------------------------------------------------------


def test_an_approval_request_prompts_the_guest_in_order_and_is_kept(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1", lead=_frame("assistant.delta", {"delta": "Let me."}))
    lane.deliver(device, protocol.SEND, send("turn-0801"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device)), "no prompt"

    (_, kind, message_id, body), = prompts(lane, device)
    stream, = lane.to(device, protocol.STREAM)
    assert stream[3]["n"] == 0 and stream[3]["items"] == [{"t": "delta", "text": "Let me."}]
    assert body == protocol.prompt_body("turn-0801", 1, "req_1", "approval", "Delete the build folder",
                                        ["once", "always", "deny"])
    assert message_id == protocol.message_id("turn-0801", 1)
    ledger = ledger_module.Ledger(root)
    assert ledger.get("turn-0801").state == "waiting"
    assert (1, protocol.PROMPT, body) in ledger.batches_after("turn-0801", -1)  # Reconnect resends it

    lane.deliver(device, protocol.ANSWER, answer("turn-0801", "req_1", "once"))
    loop.poll_once(wait=0)
    settle(loop)
    assert replies(lane, device) == [protocol.reply_body("a-turn-0801-once", {"choice": "once"})]
    (posted,) = approvals(api)
    assert posted["path"] == "/v1/runs/run_1/approval"
    assert posted["body"] == {"choice": "once", "request_id": "req_1"}
    done, = lane.to(device, protocol.DONE)
    assert done[3]["n"] == 3 and done[3]["text"] == "Done."
    assert [s[3]["n"] for s in lane.to(device) if s[1] != protocol.REPLY] == [0, 1, 2, 3]
    assert ledger.get("turn-0801").state == "done"


def test_a_one_shot_approval_offers_no_always(loop, lane, api, records, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1", choices=("once", "deny"))
    lane.deliver(device, protocol.SEND, send("turn-0802"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    assert prompts(lane, device)[0][3]["choices"] == ["once", "deny"]

    lane.deliver(device, protocol.ANSWER, answer("turn-0802", "req_1", "always"))
    loop.poll_once(wait=0)
    assert replies(lane, device) == [protocol.reply_body("a-turn-0802-always", code="bad_choice")]
    assert approvals(api) == []
    lane.deliver(device, protocol.ANSWER, answer("turn-0802", "req_1", "deny"))
    loop.poll_once(wait=0)
    settle(loop)


def test_an_approval_reaches_the_guest_not_the_owner(pushed, tmp_path, monkeypatch):
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin("turn-0803", "g1", "api_g_chat", "laifu")
    ledger.set_run("turn-0803", "run_g")
    alerts, waiting, steps = [], [], []
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: alerts.append(args))
    monkeypatch.setattr(plugin.calls, "note_waiting", lambda *args, **kwargs: waiting.append(args) or False)
    monkeypatch.setattr(plugin.live_steps, "step", lambda *args: steps.append(args))

    plugin._pre_approval_request(session_key="run_g", session_id="api_g_chat", turn_id="t",
                                 description="Delete the build folder", command="rm -rf build",
                                 pattern_key="recursive delete")

    assert [e for e in pushed if e.get("type") == "approval.needed"] == []
    assert alerts == [] and waiting == []
    assert steps == []  # no owner-visible activity for a guest prompt


def test_a_guest_approval_answered_cancels_no_owner_alert(pushed, tmp_path, monkeypatch):
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin("turn-0804", "g1", "api_g_chat", "laifu")
    ledger.set_run("turn-0804", "run_g")
    cancelled, steps = [], []
    monkeypatch.setattr(plugin.calls, "cancel_alerts", lambda *args: cancelled.append(args))
    monkeypatch.setattr(plugin.live_steps, "step", lambda *args: steps.append(args))
    plugin._post_approval_response(session_key="run_g", session_id="api_g_chat", choice="once")
    assert cancelled == [] and steps == []


# --- Always allow ---------------------------------------------------------------------


@pytest.mark.parametrize("approval", [False, True])
def test_removed_bot_silences_an_open_turn_before_delivery_and_automatic_approval(loop, lane, api, records, fast, approval):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    loop.ledger.allow(guest.id, "laifu", "recursive delete")
    device = peer("dev-a")
    api.gate = threading.Event()
    frames = [_frame("run.started", {"run_id": "run_1"})]
    if approval:
        frames.append(approval_frame("req_2"))
    frames.extend([_frame("assistant.delta", {"delta": "after removal"}),
                   _frame("assistant.completed", {"content": "after removal"}),
                   _frame("run.completed", {"usage": {}}), _frame("done", {})])
    api.stream = lambda session_id, body: frames
    lane.deliver(device, protocol.SEND, send("turn-9901"))
    loop.poll_once(wait=0)
    try:
        assert _until(lambda: loop.ledger.get("turn-9901").run_id == "run_1")
        records.update(guest.id, bots=("kumo",))
    finally:
        api.gate.set()
    settle(loop)
    assert not approvals(api)
    assert not lane.to(device, protocol.DONE) and not lane.to(device, protocol.STREAM)
    assert not prompts(lane, device)
    assert loop.ledger.get("turn-9901").state == "lost"


def test_always_is_kept_for_that_guest_only(loop, lane, api, records, root, fast):
    ayaka = add_guest(records, "dev-a")
    ben = add_guest(records, "dev-b", name="Ben")
    a, b = peer("dev-a"), peer("dev-b")

    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(a, protocol.SEND, send("turn-0805"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, a))
    lane.deliver(a, protocol.ANSWER, answer("turn-0805", "req_1", "always"))
    loop.poll_once(wait=0)
    settle(loop)
    assert replies(lane, a) == [protocol.reply_body("a-turn-0805-always", {"choice": "always"})]
    assert [r["body"] for r in approvals(api)] == [{"choice": "once", "request_id": "req_1"}]  # Hermes hears once
    ledger = ledger_module.Ledger(root)
    assert [row["pattern"] for row in ledger.allowed(ayaka.id, "laifu")] == ["recursive delete"]
    assert ledger.allowed(ayaka.id, "kumo") == [] and ledger.allowed(ben.id, "laifu") == []

    # Ayaka's next turn on that bot, same pattern: answered once at once, no prompt.
    api.stream = lambda session_id, body: asking(api, "req_2")
    lane.deliver(a, protocol.SEND, send("turn-0806", req="send-0806"))
    loop.poll_once(wait=0)
    settle(loop)
    assert [p[3]["turn"] for p in prompts(lane, a)] == ["turn-0805"]
    assert [r["body"] for r in approvals(api)][1:] == [{"choice": "once", "request_id": "req_2"}]
    items = [i for s in lane.to(a, protocol.STREAM) if s[3]["turn"] == "turn-0806" for i in s[3]["items"]]
    assert {"t": "tool", "name": "approval", "state": "completed"} in items
    assert ledger.get("turn-0806").state == "done"

    # Ben's turn with the same pattern on the same bot still asks Ben.
    api.stream = lambda session_id, body: asking(api, "req_3")
    lane.deliver(b, protocol.SEND, send("turn-0807", req="send-0807"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, b))
    assert len(approvals(api)) == 2
    lane.deliver(b, protocol.ANSWER, answer("turn-0807", "req_3", "deny"))
    loop.poll_once(wait=0)
    settle(loop)
    assert approvals(api)[-1]["body"] == {"choice": "deny", "request_id": "req_3"}
    assert ledger.allowed(ben.id, "laifu") == []
    # Nothing was written to Hermes' own allowlist or config: only the guest lane's files changed.
    assert {p.name for p in root.iterdir()} <= {"conduit-guests"}
    assert not (root / "config.yaml").exists()


def test_always_needs_every_flagged_pattern_allowed(loop, lane, api, records, root, fast):
    guest = add_guest(records, "dev-a")
    device = peer("dev-a")
    ledger_module.Ledger(root).allow(guest.id, "laifu", "recursive delete")

    def two_patterns(session_id, body):
        frame = _frame("approval.request", {
            "run_id": "run_1", "request_id": "req_1", "pattern_key": "recursive delete",
            "pattern_keys": ["recursive delete", "pipe to shell"], "command": "rm -rf x | sh",
            "description": "Run a script", "choices": ["once", "session", "always", "deny"]})
        return Waits(api, [_frame("run.started", {"run_id": "run_1"}), frame, WAIT,
                           _frame("assistant.completed", {"content": "ok"}), _frame("done", {})])

    api.stream = two_patterns
    lane.deliver(device, protocol.SEND, send("turn-0808"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device)), "one pattern never allowed: the guest is asked"
    assert approvals(api) == []
    lane.deliver(device, protocol.ANSWER, answer("turn-0808", "req_1", "always"))
    loop.poll_once(wait=0)
    settle(loop)
    allowed = {row["pattern"] for row in ledger_module.Ledger(root).allowed(guest.id, "laifu")}
    assert allowed == {"recursive delete", "pipe to shell"}


# --- Answers ---------------------------------------------------------------------------


def test_an_unknown_choice_is_refused(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-0809"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))

    lane.deliver(device, protocol.ANSWER, answer("turn-0809", "req_1", "session"))
    loop.poll_once(wait=0)
    assert replies(lane, device) == [protocol.reply_body("a-turn-0809-session", code="bad_choice")]
    assert approvals(api) == []
    assert ledger_module.Ledger(root).get("turn-0809").state == "waiting"

    lane.deliver(device, protocol.ANSWER, answer("turn-0809", "req_1", "deny"))
    loop.poll_once(wait=0)
    settle(loop)


def test_a_repeated_approval_answer_posts_once(loop, lane, api, records, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-0810"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))

    body = answer("turn-0810", "req_1", "once")
    lane.deliver(device, protocol.ANSWER, body)
    lane.deliver(device, protocol.ANSWER, body)  # a redelivery in the same read
    loop.poll_once(wait=0)
    settle(loop)
    lane.deliver(device, protocol.ANSWER, body)  # and a double tap after the turn ended
    loop.poll_once(wait=0)

    assert len(approvals(api)) == 1
    first = protocol.reply_body("a-turn-0810-once", {"choice": "once"})
    assert replies(lane, device) == [first, first, first]

    lane.deliver(device, protocol.ANSWER, answer("turn-0810", "req_1", "deny", req="a-other-0810"))
    loop.poll_once(wait=0)  # another answer to a prompt that's closed
    assert replies(lane, device)[-1] == protocol.reply_body("a-other-0810", code="prompt_closed")
    assert len(approvals(api)) == 1


def test_an_answer_to_a_prompt_that_isnt_open_is_prompt_closed(loop, lane, api, records, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-0811"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))

    lane.deliver(device, protocol.ANSWER, answer("turn-0811", "req_other", "once"))
    loop.poll_once(wait=0)
    assert replies(lane, device) == [protocol.reply_body("a-turn-0811-once", code="prompt_closed")]
    assert approvals(api) == []
    lane.deliver(device, protocol.ANSWER, answer("turn-0811", "req_1", "deny"))
    loop.poll_once(wait=0)
    settle(loop)


def test_hermes_saying_the_approval_isnt_pending_closes_the_prompt(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-0812"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    api.approval_status = 409

    lane.deliver(device, protocol.ANSWER, answer("turn-0812", "req_1", "always"))
    loop.poll_once(wait=0)
    assert replies(lane, device) == [protocol.reply_body("a-turn-0812-always", code="prompt_closed")]
    guest_id = ledger_module.Ledger(root).get("turn-0812").guest_id
    assert ledger_module.Ledger(root).allowed(guest_id, "laifu") == []  # nothing kept for a refused answer
    settle(loop)


@pytest.mark.parametrize("change", ["remove", "replace", "regrant", "same", "device", "revoke", "run", "settled"])
def test_pending_approval_is_bound_to_the_original_run_and_grant(root, lane, api, fast, change):
    markers = {"laifu": "first", "kumo": "second"}
    records = records_module.GuestRecords(root, profile_names=lambda: set(markers), profile_identity=markers.get)
    loop = make_loop(root, lane, records=records)
    device = peer("dev-a")
    guest = add_guest(records, device.id, bots=("laifu", "kumo"))
    tid = "turn-routing"
    api.stream = lambda session_id, body: asking(api, "req_1")
    try:
        lane.deliver(device, protocol.SEND, send(tid))
        loop.poll_once(wait=0)
        assert _until(lambda: prompts(lane, device))
        assert len(prompts(lane, device)) == 1 and not approvals(api)
        if change == "revoke":
            records.revoke(guest.id)
        elif change == "device":
            records.remove_device(guest.id, device.id)
        elif change == "run":
            loop.ledger.set_run(tid, "run_different")
        elif change == "settled":
            assert loop.ledger.close_prompt(tid, "req_1")
        elif change == "replace":
            markers["laifu"] = "replacement"
        else:
            removed = records.update(guest.id, bots=("kumo",))
            if change in ("regrant", "same"):
                if change == "regrant":
                    markers["laifu"] = "replacement"
                records.update(guest.id, bots=guest.bots, grant_revision=removed.grant_revision)
        # The already-acquired envelope can reach its handler after the change.
        reply = handlers.on_answer(loop, guest, device, answer(tid, "req_1", "always"))
        assert not reply["ok"] and not approvals(api)
        assert not loop.ledger.allowed(guest.id, "laifu")
    finally:
        try:
            loop.stop_turn(tid)
            settle(loop)
        finally:
            loop.stop()


def test_regrant_during_hermes_answer_cannot_keep_always(loop, lane, api, records, fast, monkeypatch):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-regrant"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    assert not approvals(api)
    post = turns.answer_approval

    def change_after_post(*args):
        post(*args)
        removed = records.update(guest.id, bots=("kumo",))
        records.update(guest.id, bots=guest.bots, grant_revision=removed.grant_revision)

    monkeypatch.setattr(turns, "answer_approval", change_after_post)
    lane.deliver(device, protocol.ANSWER, answer("turn-regrant", "req_1", "always"))
    loop.poll_once(wait=0)
    settle(loop)
    assert len(approvals(api)) == 1 and approvals(api)[0]["body"]["choice"] == "once"
    assert replies(lane, device)[-1] == protocol.reply_body("a-turn-regrant-always", {"choice": "once"})
    assert not loop.ledger.allowed(guest.id, "laifu")


def test_another_guest_cannot_answer(loop, lane, api, records, fast):
    add_guest(records, "dev-a")
    add_guest(records, "dev-b", name="Ben")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0813"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, peer("dev-a")))

    lane.deliver(peer("dev-b"), protocol.ANSWER, answer("turn-0813", "req_1", "once", req="b-a-0813"))
    lane.deliver(peer("dev-b"), protocol.STOP, {"req": "b-s-0813", "turn": "turn-0813"})
    loop.poll_once(wait=0)
    assert replies(lane, "dev-b") == [protocol.reply_body("b-a-0813", code="not_yours"),
                                      protocol.reply_body("b-s-0813", code="not_yours")]
    assert approvals(api) == []
    assert [r for r in api.requests if r["path"].endswith("/stop")] == []

    lane.deliver(peer("dev-a"), protocol.ANSWER, answer("turn-0813", "req_1", "deny"))
    loop.poll_once(wait=0)
    settle(loop)


def test_an_answer_to_an_unknown_turn_is_unknown(loop, lane, api, records):
    add_guest(records, "dev-a")
    lane.deliver(peer("dev-a"), protocol.ANSWER, answer("turn-0814", "req_1", "once"))
    lane.deliver(peer("dev-a"), protocol.STOP, {"req": "stop-0814", "turn": "turn-0814"})
    loop.poll_once(wait=0)
    assert replies(lane, "dev-a") == [protocol.reply_body("a-turn-0814-once", code="unknown"),
                                      protocol.reply_body("stop-0814", code="unknown")]


# --- Stop --------------------------------------------------------------------------------


def test_stop_closes_the_turn_as_stopped(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: Waits(api, [
        _frame("run.started", {"run_id": "run_1"}) + _frame("assistant.delta", {"delta": "Working"}), WAIT,
        _frame("run.cancelled", {}), _frame("done", {})])
    lane.deliver(device, protocol.SEND, send("turn-0815"))
    loop.poll_once(wait=0)
    assert _until(lambda: lane.to(device, protocol.STREAM))

    stop = {"req": "stop-0815", "turn": "turn-0815"}
    lane.deliver(device, protocol.STOP, stop)
    loop.poll_once(wait=0)
    settle(loop)
    lane.deliver(device, protocol.STOP, stop)  # a redelivery after the turn closed
    loop.poll_once(wait=0)

    stops = [r for r in api.requests if r["path"].endswith("/stop")]
    assert [r["path"] for r in stops] == ["/v1/runs/run_1/stop"]
    assert replies(lane, device) == [protocol.reply_body("stop-0815", {"state": "stopping"})] * 2
    failed, = lane.to(device, protocol.FAILED)
    assert failed[3]["code"] == "stopped"
    turn = ledger_module.Ledger(root).get("turn-0815")
    assert (turn.state, turn.failure) == ("failed", "stopped")


def test_stop_of_a_waiting_turn_stops_it_and_closes_its_prompt(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: Waits(api, [
        _frame("run.started", {"run_id": "run_1"}), approval_frame("req_1"), WAIT,
        _frame("run.cancelled", {}), _frame("done", {})])
    lane.deliver(device, protocol.SEND, send("turn-0816"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))

    lane.deliver(device, protocol.STOP, {"req": "stop-0816", "turn": "turn-0816"})
    loop.poll_once(wait=0)
    settle(loop)
    assert lane.to(device, protocol.FAILED)[0][3]["code"] == "stopped"
    lane.deliver(device, protocol.ANSWER, answer("turn-0816", "req_1", "once"))
    loop.poll_once(wait=0)
    assert replies(lane, device)[-1] == protocol.reply_body("a-turn-0816-once", code="prompt_closed")
    assert approvals(api) == []


def test_a_stop_before_the_run_started_stops_it_when_it_does(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    stopped_first = []

    def late_start(session_id, body):
        # The stop has come before the stream's first frame.
        assert _until(lambda: replies(lane, device))
        stopped_first.append(True)
        return Waits(api, [_frame("run.started", {"run_id": "run_9"}), WAIT, _frame("run.cancelled", {}),
                           _frame("done", {})])

    api.stream = late_start
    lane.deliver(device, protocol.SEND, send("turn-0817"))
    loop.poll_once(wait=0)
    assert _until(lambda: api.streams())  # the run is asked for; Hermes hasn't said run.started yet
    lane.deliver(device, protocol.STOP, {"req": "stop-0817", "turn": "turn-0817"})
    loop.poll_once(wait=0)
    settle(loop)
    assert stopped_first
    assert [r["path"] for r in api.requests if r["path"].endswith("/stop")] == ["/v1/runs/run_9/stop"]
    assert lane.to(device, protocol.FAILED)[0][3]["code"] == "stopped"


# --- Rotated sessions ---------------------------------------------------------------------


def test_a_turn_is_found_by_a_session_id_its_stream_reported(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(
        api, "req_1", lead=_frame("tool.started", {"tool_name": "terminal", "session_id": "api_rotated_chat"}),
        session_id="api_rotated_chat")
    lane.deliver(device, protocol.SEND, send("turn-0818"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))

    found = ledger_module.guest_turn_for_session(root, "api_rotated_chat")
    assert found is not None and found.id == "turn-0818"
    assert ledger_module.Ledger(root).active_guest_turn("api_rotated_chat").id == "turn-0818"
    by_run = ledger_module.guest_turn_for_session(root, "run_1")
    assert by_run is not None and by_run.id == "turn-0818"

    lane.deliver(device, protocol.ANSWER, answer("turn-0818", "req_1", "once"))
    loop.poll_once(wait=0)
    settle(loop)


def test_a_compressed_guest_turn_still_sends_the_owner_nothing(pushed, tmp_path, monkeypatch):
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin("turn-0819", "g1", "api_g_chat", "laifu")
    alerts = []
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: alerts.append(args))
    # Hermes compressed the chat mid-turn: the hook names the new session, which the stream hasn't reported.
    monkeypatch.setattr(plugin, "_compaction_ancestors", lambda session_id, **kwargs: ["api_g_chat"]
                        if session_id == "api_child_chat" else [])
    plugin._pre_approval_request(session_key="agent:main:x", session_id="api_child_chat", turn_id="t",
                                 description="Delete it", command="rm x", pattern_key="delete")
    plugin._post_llm_call(session_id="api_child_chat", turn_id="t1", assistant_response="All done.")
    plugin._on_session_end(session_id="api_child_chat", turn_id="t1", completed=True, failed=False,
                           interrupted=False)
    assert [e["type"] for e in pushed if e["type"] in ("approval.needed", "response.ready")] == []
    assert alerts == []


# --- The owner's own turns ----------------------------------------------------------------


def test_the_owners_own_approvals_still_push(pushed, tmp_path, monkeypatch):
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin("turn-0820", "g1", "api_g_chat", "laifu")  # a guest turn elsewhere
    alerts = []
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: alerts.append(args))
    plugin._pre_approval_request(session_key="agent:main:owner", session_id="owner_chat", turn_id="t",
                                 description="Delete the build folder", command="rm -rf build",
                                 pattern_key="recursive delete")
    assert [e["type"] for e in pushed if e.get("type") == "approval.needed"] == ["approval.needed"]
    assert len(alerts) == 1


def test_a_guest_reply_sends_the_owner_no_push(pushed, tmp_path, monkeypatch):
    noted = []
    monkeypatch.setattr(plugin, "_note_quiet_turn", lambda session_id, quiet, *rest, **kwargs: noted.append(quiet))
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin("turn-0821", "g1", "api_shared_chat", "laifu")

    plugin._post_llm_call(session_id="api_shared_chat", turn_id="t1", assistant_response="Booked for 7.")
    plugin._on_session_end(session_id="api_shared_chat", turn_id="t1", completed=True, failed=False,
                           interrupted=False)
    assert [e for e in pushed if e["type"] == "response.ready"] == []
    assert noted == [True]  # the desktop's notification stays quiet too

    ledger.end("turn-0821", "done", text="Booked for 7.", last_n=1)  # the owner writes next, at once
    plugin._post_llm_call(session_id="api_shared_chat", turn_id="t2", assistant_response="Moved it to 8.")
    plugin._on_session_end(session_id="api_shared_chat", turn_id="t2", completed=True, failed=False,
                           interrupted=False)
    assert [e["type"] for e in pushed if e["type"] == "response.ready"] == ["response.ready"]
    assert noted == [True, False]


def test_a_guest_turn_that_fails_sends_the_owner_no_failure_push(pushed, tmp_path):
    ledger_module.Ledger(tmp_path).begin("turn-0822", "g1", "api_failing_chat", "laifu")
    plugin._post_llm_call(session_id="api_failing_chat", turn_id="t1", assistant_response="The provider erred.")
    plugin._on_session_end(session_id="api_failing_chat", turn_id="t1", completed=False, failed=True,
                           interrupted=False)
    assert [e["type"] for e in pushed if e["type"] in ("turn.failed", "response.ready")] == []


def test_an_unreadable_ledger_holds_approval_but_does_not_change_reply_routing(pushed, tmp_path, monkeypatch, caplog):
    path = tmp_path / "conduit-guests" / ledger_module.FILE_NAME
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is not a sqlite database" * 100)
    with pytest.raises(ledger_module.LedgerReadError):
        ledger_module.guest_turn_for_session(tmp_path, "api_g_chat")
    alerts = []
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: alerts.append(args))

    with caplog.at_level(logging.DEBUG):
        plugin._pre_approval_request(session_key="run_g", session_id="api_g_chat", turn_id="t",
                                     description="Delete the secret folder", command="rm -rf secret",
                                     pattern_key="recursive delete")
        plugin._post_llm_call(session_id="api_g_chat", turn_id="t1", assistant_response="Private words here.")
        plugin._on_session_end(session_id="api_g_chat", turn_id="t1", completed=True, failed=False,
                               interrupted=False)

    assert [e["type"] for e in pushed if e["type"] in ("approval.needed", "response.ready")] == [
        "response.ready"]
    assert alerts == []
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "DatabaseError" in logged
    for secret in ("secret folder", "rm -rf secret", "Private words"):
        assert secret not in logged


# --- Fix round 1 --------------------------------------------------------------------------


def test_an_approval_hermes_offers_no_always_for_offers_none(loop, lane, api, records, root, fast):
    # Hermes' choices without "always" (allow_permanent False: a memory-write consent, a codex approval):
    # the guest gets no lasting grant either, even with session on offer.
    guest = add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1", choices=("once", "session", "deny"))
    lane.deliver(device, protocol.SEND, send("turn-0830"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    assert prompts(lane, device)[0][3]["choices"] == ["once", "deny"]

    lane.deliver(device, protocol.ANSWER, answer("turn-0830", "req_1", "always"))
    loop.poll_once(wait=0)
    assert replies(lane, device) == [protocol.reply_body("a-turn-0830-always", code="bad_choice")]
    assert approvals(api) == []
    lane.deliver(device, protocol.ANSWER, answer("turn-0830", "req_1", "once"))
    loop.poll_once(wait=0)
    settle(loop)
    assert ledger_module.Ledger(root).allowed(guest.id, "laifu") == []


def test_an_approval_with_no_choices_offers_no_always(loop, lane, api, records, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")

    def no_choices(session_id, body):
        frame = _frame("approval.request", {"run_id": "run_1", "request_id": "req_1", "pattern_key": "delete",
                                            "command": "rm x", "description": "Delete it"})
        return Waits(api, [_frame("run.started", {"run_id": "run_1"}), frame, WAIT,
                           _frame("assistant.completed", {"content": "ok"}), _frame("done", {})])

    api.stream = no_choices
    lane.deliver(device, protocol.SEND, send("turn-0831"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    assert prompts(lane, device)[0][3]["choices"] == ["once", "deny"]
    lane.deliver(device, protocol.ANSWER, answer("turn-0831", "req_1", "deny"))
    loop.poll_once(wait=0)
    settle(loop)


def test_an_allowed_pattern_is_still_asked_when_hermes_offers_no_always(loop, lane, api, records, root, fast):
    guest = add_guest(records, "dev-a")
    device = peer("dev-a")
    ledger_module.Ledger(root).allow(guest.id, "laifu", "recursive delete")
    api.stream = lambda session_id, body: asking(api, "req_1", choices=("once", "session", "deny"))
    lane.deliver(device, protocol.SEND, send("turn-0832"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device)), "Hermes offered no always: the guest's grant doesn't answer it"
    assert approvals(api) == []
    lane.deliver(device, protocol.ANSWER, answer("turn-0832", "req_1", "once"))
    loop.poll_once(wait=0)
    settle(loop)


def test_an_allow_on_one_bot_isnt_used_on_another(loop, lane, api, records, root, fast):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    device = peer("dev-a")
    ledger_module.Ledger(root).allow(guest.id, "laifu", "recursive delete")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-0833", bot="kumo"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device)), "the allow is laifu's: kumo asks"
    assert approvals(api) == []
    lane.deliver(device, protocol.ANSWER, answer("turn-0833", "req_1", "deny"))
    loop.poll_once(wait=0)
    settle(loop)
    assert ledger_module.Ledger(root).get("turn-0833").profile == "kumo"


def test_a_failed_allow_write_still_resumes_the_turn(loop, lane, api, records, root, fast, monkeypatch, caplog):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-0834"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))

    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error near recursive delete")

    monkeypatch.setattr(loop.ledger, "allow", broken)
    with caplog.at_level(logging.DEBUG):
        lane.deliver(device, protocol.ANSWER, answer("turn-0834", "req_1", "always"))
        loop.poll_once(wait=0)
        settle(loop)
    # Hermes took the answer: the guest hears it was, and the turn carries on and ends.
    assert replies(lane, device) == [protocol.reply_body("a-turn-0834-always", {"choice": "always"})]
    assert len(approvals(api)) == 1
    ledger = ledger_module.Ledger(root)
    assert ledger.get("turn-0834").state == "done"
    assert ledger.open_prompts("turn-0834") == []
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "OperationalError" in logged
    for secret in ("recursive delete", "rm -rf build", "Delete the build folder", "disk I/O"):
        assert secret not in logged


def test_hermes_refusing_the_answer_as_malformed_closes_the_prompt(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-0835"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    api.approval_status = 400

    lane.deliver(device, protocol.ANSWER, answer("turn-0835", "req_1", "once"))
    loop.poll_once(wait=0)
    assert replies(lane, device) == [protocol.reply_body("a-turn-0835-once", code="prompt_closed")]
    assert "prompt_closed" not in handlers.TRANSIENT_CODES
    settle(loop)
    assert ledger_module.Ledger(root).open_prompts("turn-0835") == []
    lane.deliver(device, protocol.ANSWER, answer("turn-0835", "req_1", "once", req="again-0835"))
    loop.poll_once(wait=0)
    assert replies(lane, device)[-1] == protocol.reply_body("again-0835", code="prompt_closed")
    assert len(approvals(api)) == 1


def test_queued_turn_cannot_run_on_regranted_namesake(root, lane, api, fast):
    markers = {"laifu": "first", "kumo": "second"}
    records = records_module.GuestRecords(root, profile_names=lambda: set(markers), profile_identity=markers.get)
    loop = make_loop(root, lane, records=records, max_turns=1)
    try:
        guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
        device = peer("dev-a")
        api.stream = lambda session_id, body: Waits(api, [
            _frame("run.started", {"run_id": "run_1"}), WAIT, _frame("run.cancelled", {}), _frame("done", {})])
        lane.deliver(device, protocol.SEND, send("turn-9983", bot="kumo"))
        loop.poll_once(wait=0)
        assert _until(lambda: api.streams())
        lane.deliver(device, protocol.SEND, send("turn-9984", bot="laifu"))
        loop.poll_once(wait=0)
        assert loop.ledger.get("turn-9984").run_id is None
        markers["laifu"] = "replacement"
        removed = records.update(guest.id, bots=("kumo",))
        records.update(guest.id, bots=guest.bots, grant_revision=removed.grant_revision)
        lane.deliver(device, protocol.STOP, {"req": "stop-9983", "turn": "turn-9983"})
        loop.poll_once(wait=0)
        assert _until(lambda: len(api.streams()) > 1 or loop.ledger.get("turn-9984").state == "lost")
        assert len(api.streams()) == 1
        assert loop.ledger.get("turn-9984").run_id is None
    finally:
        loop.stop()


@pytest.mark.parametrize("replacement", [False, True])
def test_deferred_prompt_is_invalid_after_bot_removal_and_regrant(root, lane, api, fast, replacement):
    markers = {"laifu": "original", "kumo": "second"}
    records = records_module.GuestRecords(root, profile_names=lambda: set(markers), profile_identity=markers.get)
    loop = make_loop(root, lane, records=records)
    try:
        guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
        device = peer("dev-a")
        api.stream = lambda session_id, body: asking(api, "req_1")
        lane.deliver(device, protocol.SEND, send("turn-9986"))
        loop.poll_once(wait=0)
        assert _until(lambda: prompts(lane, device))
        removed = records.update(guest.id, bots=("kumo",))
        if replacement:
            markers["laifu"] = "replacement"
        records.update(guest.id, bots=guest.bots, grant_revision=removed.grant_revision)
        lane.deliver(device, protocol.ANSWER, answer("turn-9986", "req_1", "always"))
        loop.poll_once(wait=0)
        assert not approvals(api)
        assert not loop.ledger.allowed(guest.id, "laifu")
        assert _until(lambda: loop.ledger.get("turn-9986").state == "lost")
    finally:
        loop.stop()


def test_prompt_wait_ends_when_the_bot_is_removed(loop, lane, api, records, fast):
    guest = add_guest(records, "dev-a", bots=("laifu", "kumo"))
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    lane.deliver(device, protocol.SEND, send("turn-9985"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    time.sleep(0.15)  # drain the approval tool batch; the stream is now idle on WAIT
    assert not any(r["path"].endswith("/stop") for r in api.requests)
    records.update(guest.id, bots=("kumo",))
    assert _until(lambda: any(r["path"].endswith("/stop") for r in api.requests))
    settle(loop)
    assert not approvals(api) and not lane.to(device, protocol.DONE)
    assert loop.ledger.get("turn-9985").state == "lost"


def test_a_stop_while_the_turn_is_queued_starts_no_run(root, lane, api, records, fast):
    loop = make_loop(root, lane, max_turns=1)
    try:
        add_guest(records, "dev-a")
        device = peer("dev-a")
        api.stream = lambda session_id, body: Waits(api, [
            _frame("run.started", {"run_id": "run_1"}), WAIT, _frame("run.cancelled", {}), _frame("done", {})])
        lane.deliver(device, protocol.SEND, send("turn-0836"))
        loop.poll_once(wait=0)
        assert _until(lambda: api.streams())
        lane.deliver(device, protocol.SEND, send("turn-0837", req="send-0837"))  # queued behind the first
        lane.deliver(device, protocol.STOP, {"req": "stop-0837", "turn": "turn-0837"})
        loop.poll_once(wait=0)
        assert protocol.reply_body("stop-0837", {"state": "stopping"}) in replies(lane, device)
        lane.deliver(device, protocol.STOP, {"req": "stop-0836", "turn": "turn-0836"})
        loop.poll_once(wait=0)
        settle(loop)
        assert len(api.streams()) == 1  # the queued turn never reached Hermes
        assert [r["path"] for r in api.requests if r["path"].endswith("/stop")] == ["/v1/runs/run_1/stop"]
        turn = ledger_module.Ledger(root).get("turn-0837")
        assert (turn.state, turn.failure, turn.run_id) == ("failed", "stopped", None)
        assert [f[3]["code"] for f in lane.to(device, protocol.FAILED) if f[3]["turn"] == "turn-0837"] == ["stopped"]
    finally:
        loop.stop()


def test_an_owners_run_in_a_shared_chat_keeps_its_approval_push(pushed, tmp_path, monkeypatch):
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin("turn-0838", "g1", "api_shared_chat", "laifu")
    ledger.set_run("turn-0838", "run_guest")
    alerts, cancelled = [], []
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: alerts.append(args))
    monkeypatch.setattr(plugin.calls, "cancel_alerts", lambda *args: cancelled.append(args))

    # The owner's own run in the same Shared chat, while the guest's runs: the run id says whose it is.
    plugin._pre_approval_request(session_key="run_owner", session_id="api_shared_chat", turn_id="t",
                                 description="Delete the build folder", command="rm -rf build",
                                 pattern_key="recursive delete")
    assert [e["type"] for e in pushed if e.get("type") == "approval.needed"] == ["approval.needed"]
    assert len(alerts) == 1
    plugin._post_approval_response(session_key="run_owner", session_id="api_shared_chat", choice="once")
    assert [c[0] for c in cancelled] == ["run_owner"]

    # The guest's run in that chat still goes to the guest alone.
    plugin._pre_approval_request(session_key="run_guest", session_id="api_shared_chat", turn_id="t2",
                                 description="Delete the build folder", command="rm -rf build",
                                 pattern_key="recursive delete")
    plugin._post_approval_response(session_key="run_guest", session_id="api_shared_chat", choice="once")
    assert len([e for e in pushed if e.get("type") == "approval.needed"]) == 1
    assert len(alerts) == 1 and len(cancelled) == 1


def test_the_owner_hooks_read_the_ledger_fresh(tmp_path):
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin("turn-0839", "g1", "api_chat", "laifu")
    assert ledger_module.guest_turn_for_session(tmp_path, "api_chat").id == "turn-0839"
    ledger.end("turn-0839", "done", text="ok", last_n=1)
    assert ledger_module.guest_turn_for_session(tmp_path, "api_chat") is None


def test_a_stop_hermes_didnt_take_for_an_orphan_turn_is_refused_unavailable(loop, lane, api, records, root,
                                                                          monkeypatch):
    """A turn a restart left (no worker here runs it), whose run's stop Hermes refused: recovery
    leaves it running, and the guest's Stop is answered unavailable, not stopping, so it can be
    sent again. Once a stop goes through, the next pass ends it lost."""
    guest = add_guest(records, "dev-a")
    device = peer("dev-a")
    ledger = ledger_module.Ledger(root)
    ledger.add_chat(ledger_module.Chat("chat_1", "laifu", guest.id, "shared", 1))
    ledger.begin("turn-0890", guest.id, "chat_1", "laifu")
    ledger.set_run("turn-0890", "run_9")
    monkeypatch.setattr(sys.modules["conduit_push.guest_turns"], "stop_run", lambda url, key, run_id: False)

    lane.deliver(device, protocol.STOP, {"req": "stop-0890", "turn": "turn-0890"})
    loop.poll_once(wait=0)

    [reply] = replies(lane, device)
    assert reply["ok"] is False and reply["code"] == "unavailable"
    # The restart's recovery didn't end it either: Hermes never said its run stopped.
    assert ledger.get("turn-0890").state == "running"

    monkeypatch.setattr(sys.modules["conduit_push.guest_turns"], "stop_run", lambda url, key, run_id: True)
    loop.poll_once(wait=0)
    assert ledger.get("turn-0890").state == "lost"


def test_the_approval_push_goes_after_the_prompt_envelope(loop, lane, api, records, fast, monkeypatch):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: asking(api, "req_1")
    seen = []
    monkeypatch.setattr(lane, "identity", lambda: types.SimpleNamespace(inbox="owner-guest-inbox"), raising=False)
    monkeypatch.setattr(handlers.guest_push, "send",
                        lambda loop_, guest_, event: seen.append((event["type"], [s[1] for s in lane.sent])))
    lane.deliver(device, protocol.SEND, send("turn-0823"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    assert _until(lambda: seen)
    assert seen[0][0] == "approval.needed" and protocol.PROMPT in seen[0][1]
    lane.deliver(device, protocol.ANSWER, answer("turn-0823", "req_1", "once"))
    loop.poll_once(wait=0)
    settle(loop)


def test_a_stop_hermes_refuses_at_run_started_lets_the_worker_go(loop, lane, api, records, root, fast, monkeypatch):
    import json
    add_guest(records, "dev-a")
    device = peer("dev-a")

    def late_start(session_id, body):
        assert _until(lambda: replies(lane, device))  # the STOP is handled before run.started arrives
        return Waits(api, [_frame("run.started", {"run_id": "run_9"}),
                           _frame("assistant.delta", {"delta": "secret"}), _frame("done", {})])

    api.stream = late_start
    monkeypatch.setattr(sys.modules["conduit_push.guest_turns"], "stop_run", lambda url, key, run_id: False)
    lane.deliver(device, protocol.SEND, send("turn-0824"))
    assert loop.poll_once(wait=0) == 1
    assert _until(lambda: api.streams())
    lane.deliver(device, protocol.STOP, {"req": "stop-0824", "turn": "turn-0824"})
    loop.poll_once(wait=0)
    settle(loop)
    turn = ledger_module.Ledger(root).get("turn-0824")
    assert (turn.state, turn.run_id) == ("running", "run_9")  # left live for the hooks; the worker let it go
    assert lane.to(device, protocol.FAILED) == [] and lane.to(device, protocol.DONE) == []
    assert "secret" not in json.dumps([s[3] for s in lane.to(device)])
