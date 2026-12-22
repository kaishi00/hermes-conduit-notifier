"""A yes, a queued message and a Done badge are not evidence of action."""
import copy
import sys

import pytest

from test_work import BOT_CHAT, WORKER, _chat_db, batched, call, hermes, home, on, plugin, start, submitted_to, work  # noqa: F401

standing = sys.modules[work.__package__ + ".standing_notes"]
QUESTION = ("Apply revision 51 to the isolated staging canary, check the client reads the new schema "
            "and leave production untouched until the next review?")
PROOF = "Staging now returns revision 51; client checks passed."


def turn(rows, *, hidden=True):
    current = {"role": "user", "content": "Work update from your workstreams." if hidden else "Hold off"}
    if hidden:
        current["display_kind"] = "hidden"
    history = rows + [current]
    before = copy.deepcopy(history)
    note = work.digest(BOT_CHAT, history=history, told=standing.told_by(standing.replayed(history)))
    assert before == history
    rows.extend([dict(current, api_content=current["content"] + "\n\n" + note), {"role": "assistant", "content": "ok"}])
    return note


def setup_case(on, hermes, *, refs=("W1",), choice=False):
    for i, ref in enumerate(refs):
        who = f"20261031_work_{i + 1}"
        assert start(title=f"Staging target {i}", instructions=f"Prepare region {i} only", new=True)["ref"] == ref
        on.update(ref, status="done", last_result="Prepared.")
        hermes.live(who, running=False)
    p = on.proposal_add(refs, QUESTION, choices=["East", "West"] if choice else [])
    on.proposal_answer(p, "answered" if choice else "approved", "East" if choice else "")
    assert p == "P1"


def execute(on, hermes, monkeypatch, ref="W1", *, stamp=True, step="ok", applied=True, tagged=True, repeat=False):
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    monkeypatch.setattr(work.work_watch, "noticed", lambda *a, **k: None)
    who = on.get(ref).session_id
    args = {"ref": ref, "text": "Implement the agreed staging revision; verify it."}
    if tagged:
        args["decision"] = "P1"
    sent = call("work_send", args)
    assert sent.get("outcome") == "started", sent
    message = submitted_to(hermes, who)[-1]["text"]
    assert ("Tracking P1" in message) is tagged
    if stamp:
        _chat_db(on.home, [(who, "user", message, None)])
    work.turn_started(who)
    if step:
        tool = "terminal" if step == "nonzero" else "patch"
        result = {"exit_code": 1} if step == "nonzero" else {"verified": step == "ok"}
        work.step_started(who, tool, {"path": "sample"}, tool_call_id="change")
        plugin._post_tool_call(session_id=who, tool_name=tool, tool_call_id="change",
                               status="error" if step == "error" else "ok", result=result)
    kwargs = {"changed": PROOF}
    if repeat:
        assert call("work_progress", kwargs, session_id=who)["ok"]
    if applied:
        kwargs["applied"] = "P1"
    assert call("work_progress", kwargs, session_id=who)["ok"]
    work.turn_ended(who, "Staging verified; no release.")
    work.turn_finished(who, failed=False, interrupted=False)
    batched()  # cancel the fixture timer; it must not run in a later test
    assert on.get(ref).status == "done"


def verify(**evidence):
    return call("work_propose", {"handled": "P1", "evidence": evidence or {"W1": PROOF}})


def test_explicit_receipt_and_proven_replay_both_required(on, hermes, monkeypatch):
    setup_case(on, hermes, choice=True)
    rows = []
    assert QUESTION in turn(rows) and QUESTION in turn(rows)
    assert not verify()["ok"]
    execute(on, hermes, monkeypatch)
    assert QUESTION in turn(rows) and QUESTION in turn(rows)
    assert not verify(W1="Not what it reported")["ok"]
    assert verify()["ok"]
    assert QUESTION in turn(rows)  # a fresh, exact anchor after confirmation
    short = turn(rows)
    assert QUESTION not in short and "P1 (W1) answered «East»" in short and "handled" in short
    assert "Not permission" in short and "inspect" in short
    assert call("work_propose", {"inspect": "P1"})["question"] == QUESTION
    assert on.proposal("P1")["status"] == "answered"
    assert not verify()["ok"]  # evidence cannot be rebound to a later revision
    assert QUESTION in turn(rows, hidden=False)
    assert QUESTION in turn(rows) and QUESTION in turn(rows)


@pytest.mark.parametrize("missing", ["stamp", "step", "failed", "nonzero", "no_proof", "applied", "dispatch",
                                     "reopened", "session", "correction"])
def test_incomplete_or_changed_evidence_never_suffices(on, hermes, monkeypatch, missing):
    setup_case(on, hermes)
    outcome = {"step": "", "failed": "error", "nonzero": "nonzero", "no_proof": "no_proof"}.get(missing, "ok")
    execute(on, hermes, monkeypatch, stamp=missing != "stamp", step=outcome,
            applied=missing != "applied", tagged=missing != "dispatch")
    if missing == "reopened":
        on.update("W1", status="running")
    elif missing == "session":
        on.update("W1", session_id="other-session")
    elif missing == "correction":
        on.event_add("W1", "user", "user", "Stop")
    assert not verify()["ok"]
    rows = []
    assert QUESTION in turn(rows) and QUESTION in turn(rows)


@pytest.mark.parametrize("damage", ["restart", "truncated", "compact", "policy", "revision", "new_event", "missing", "unreadable"])
def test_fail_full_after_a_real_shortened_note(on, hermes, monkeypatch, damage):
    setup_case(on, hermes)
    execute(on, hermes, monkeypatch)
    assert verify()["ok"]
    rows = []
    assert QUESTION in turn(rows) and QUESTION not in turn(rows)
    if damage == "restart":
        work.work_decisions.clear()
    elif damage == "unreadable":
        (on.home / "state.db").rename(on.home / "unavailable.db")
    elif damage == "truncated":
        rows[0]["api_content"] = rows[0]["api_content"][:-4]
    elif damage == "compact":
        rows[0]["_compressed_summary"] = True
    elif damage == "policy":
        on.set_coordination("auto")
    elif damage == "revision":
        on.update("W1", last_result="Failure on the second check")
    elif damage == "new_event":
        on.event_add("W1", "assumes", "worker", "Now depends on region B")
    else:
        del rows[:2]
    assert QUESTION in turn(rows)


def test_all_targets_required_and_no_cross_chat_lookup(on, hermes, monkeypatch):
    setup_case(on, hermes, refs=("W1", "W2"))
    execute(on, hermes, monkeypatch)
    assert not verify()["ok"] and not verify(W1=PROOF, W2=PROOF)["ok"]
    execute(on, hermes, monkeypatch, ref="W2")
    assert verify(W1=PROOF, W2=PROOF)["ok"]
    rows = []
    assert QUESTION in turn(rows) and QUESTION not in turn(rows)
    for session in (WORKER, "ordinary"):
        assert not call("work_propose", {"inspect": "P1"}, session_id=session)["ok"]
    other = on.proposal_add([], "Private question", chat="ordinary")
    assert not call("work_propose", {"inspect": other})["ok"]
    assert not call("work_propose", {"handled": "P1", "evidence": {}, "id": other, "answer": "approved"})["ok"]
    assert on.proposal(other)["status"] == "open"


def test_repeated_evidence_in_the_action_turn_keeps_one_event(on, hermes, monkeypatch):
    setup_case(on, hermes)
    execute(on, hermes, monkeypatch, repeat=True)
    assert verify()["ok"]
    assert len(on.events("W1", kinds=("changed",))) == 1


@pytest.mark.parametrize("earlier", [PROOF, PROOF.upper()])
def test_the_same_words_from_a_new_action_count_for_it(on, hermes, monkeypatch, earlier):
    setup_case(on, hermes)
    old = on.get("W1")
    args = {"changed": earlier}
    assert call("work_progress", args, session_id=old.session_id)["ok"]
    events = on.events("W1", kinds=("changed",))
    assert len(events) == 1
    execute(on, hermes, monkeypatch, repeat=True)
    assert verify()["ok"]
    events = on.events("W1", kinds=("changed",))
    assert [e["text"] for e in events] == [earlier, PROOF]  # once for the new action, however often it's said
    assert events[1]["at"] >= on.get("W1").turn_at > events[0]["at"]
    rows = []
    assert QUESTION in turn(rows) and QUESTION not in turn(rows)


def test_the_same_words_without_an_action_stay_one_event(on, hermes, monkeypatch):
    setup_case(on, hermes)
    assert call("work_progress", {"changed": PROOF}, session_id=on.get("W1").session_id)["ok"]
    execute(on, hermes, monkeypatch, tagged=False)
    assert not verify()["ok"]
    assert len(on.events("W1", kinds=("changed",))) == 1


def test_oversized_action_evidence_is_not_silently_clipped(on, hermes):
    start()
    long = "x" * (work.work_store.EVENT_CHARS + 1)
    result = call("work_progress", {"applied": "P1", "changed": long}, session_id=WORKER)
    assert not result["ok"] and str(work.work_store.EVENT_CHARS) in result["note"]
    assert not on.events("W1", kinds=("changed",))
    assert call("work_progress", {"changed": long}, session_id=WORKER)["ok"]


@pytest.mark.parametrize("scenario", ["correction", "missing_transcript", "steer"])
def test_worker_changes_before_ledger_sync_block_verification(on, hermes, monkeypatch, scenario):
    setup_case(on, hermes)
    execute(on, hermes, monkeypatch)
    if scenario == "missing_transcript":
        (on.home / "state.db").rename(on.home / "unavailable.db")
    else:
        _chat_db(on.home, [(WORKER, "user", "Correction: hold this rollout.", "steer" if scenario == "steer" else None)])
    assert not verify()["ok"]
    rows = []
    assert QUESTION in turn(rows) and QUESTION in turn(rows)


def test_queued_even_if_later_done_and_delivered_does_not_count(on, hermes, monkeypatch):
    setup_case(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, "send", lambda *a, **k: ("queued", ""))
    sent = call("work_send", {"ref": "W1", "decision": "P1", "text": "Check staging"})
    assert sent["outcome"] == "queued"
    item = on.outbox_rows("W1", "send")[-1]
    on.outbox_delivered(item["id"])
    on.update("W1", status="done", last_result=PROOF)
    assert not verify()["ok"]
    rows = []
    assert QUESTION in turn(rows) and QUESTION in turn(rows)


def test_explicit_receipts_cannot_suppress_open_decisions_or_conditions(on, hermes):
    setup_case(on, hermes)
    item = on.proposal_add(["W1"], "Stop now?")
    assert not work.work_decisions.eligible(on.proposal(item))
    row = on.proposal("P1")
    for changes in ({"chat": "other"}, {"status": "dismissed"}, {"status": "declined"}, {"going_ahead": 1},
                    {"new": "not the original scope"}, {"answer": "only with approval"}, {"text": "https://example.org"},
                    {"status": "answered", "answer": "free-form"}):
        assert not work.work_decisions.eligible({**row, **changes})


@pytest.mark.parametrize("choice", ["Region…", "See https://example.com", "MEDIA:/tmp/a.png", "@session:abc"])
def test_a_shortened_or_linked_choice_keeps_the_full_decision(on, hermes, choice):
    """Choices are kept as JSON, where an ellipsis is an escape (notifier issue 1844)."""
    setup_case(on, hermes)
    for choices, answer in ((["East", choice], "East"), (["East", "West"], "East")):
        p = on.proposal_add(("W1",), QUESTION, choices=choices)
        on.proposal_answer(p, "answered", answer)
        assert work.work_decisions.eligible(on.proposal(p)) is (choice not in choices)


def test_an_unknown_question_and_another_chats_get_the_same_answer(on, hermes):
    """What another chat asked isn't given away by the refusal (notifier issue 1844)."""
    setup_case(on, hermes)
    other = on.proposal_add(("W1",), "A private question", chat="another-chat")
    answers = [call("work_propose", {"inspect": item}) for item in (other, "P99")]
    assert answers[0] == answers[1] and answers[0]["error"] == "no_such_proposal"
    assert "asked here" in answers[0]["note"] and "private" not in str(answers[0])
