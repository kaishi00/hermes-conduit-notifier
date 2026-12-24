"""The watch (work_watch): a helper model reads what the workstreams report
as they work and tells the Bot Chat when one may affect another. It only
points: the Bot Chat decides, and no workstream hears from the watch."""
import json
import logging
import threading
import time

import pytest

from test_work import (BOT_CHAT, WORKER, _chat_db, batched, call, home, hermes, on, start,  # noqa: F401
                       store_mod, work)

watch = work.work_watch
WORKER_2 = "20261031_work_2"


class Helper:
    """The helper model: answers what it's set to, and keeps what it read."""

    def __init__(self, answer=None, tokens=120):
        self.answer, self.tokens, self.read = answer or {"flag": False}, tokens, []

    def __call__(self, instructions, text):
        self.read.append(text)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer, self.tokens


@pytest.fixture
def told(monkeypatch):
    """The watch's lines for the Bot Chat, as work_tool queues them."""
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    monkeypatch.setattr(watch, "_tell", work._watch_tell)
    monkeypatch.setattr(watch, "_ago", work._ago)
    yield
    batched()


def two(on):
    start()
    start("Billing export", "Move the billing export to the v1 users API.")
    assert on.get("W2").session_id == WORKER_2


FLAG = {"flag": True, "between": ["W1", "W2"], "why": "W1 found the v1 users API is gone, and W2 is moving to it"}


def test_a_finding_that_touches_other_work_reaches_the_bot_chat_while_it_runs(on, hermes, home, told):
    two(on)
    call("work_progress", {"found": "GET /v1/users now returns 410 Gone"}, session_id=WORKER)
    call("work_progress", {"assumes": "the v1 users API stays"}, session_id=WORKER_2)
    batched()
    helper = Helper(FLAG)
    flag = watch.check(home, ask=helper)
    assert flag == {"ref": "W1", "with": ["W2"], "why": FLAG["why"], "woke": True}
    page, = helper.read
    assert "W1 “Login bug” found, just now: «GET /v1/users now returns 410 Gone»" in page
    assert "W2 “Billing export” (" in page and "Its task: «Move the billing export to the v1 users API.»" in page
    line, = batched()
    assert "thinks W1 “Login bug” and W2 “Billing export” may affect each other" in line and FLAG["why"] in line
    assert "not a finding" in line and "W1 found, just now: «GET /v1/users now returns 410 Gone»" in line
    assert "W2 relies on, just now: «the v1 users API stays»" in line
    assert on.get("W1").status in ("starting", "running")  # still at work: nothing was sent to it
    assert on.outbox_rows("W1", "send") == [] and on.outbox_rows("W2", "send") == []
    note = work.digest(BOT_CHAT)
    assert "· the helper reading reports thought, just now, that this and W2 may affect each other" in note
    # Read once: nothing new, no second call.
    assert watch.check(home, ask=helper) is None and len(helper.read) == 1


def test_one_workstream_alone_is_not_read(on, hermes, home, told):
    start()
    call("work_progress", {"found": "the login page loads 4 MB of scripts"}, session_id=WORKER)
    helper = Helper(FLAG)
    assert watch.check(home, ask=helper) is None and helper.read == []
    assert batched() == []


def test_work_that_finished_hours_ago_is_no_longer_other_work(on, hermes, home, told):
    """One workstream working costs no read once the other settled longer
    ago than work_start holds a new task against it (six hours); settled
    more lately, a report may still break what it built."""
    def settled(ago):
        on.update("W2", status="done")
        with on._db() as con:
            con.execute("UPDATE work SET updated_at = ? WHERE ref = 'W2'", (time.time() - ago,))

    two(on)
    settled(3600)
    call("work_progress", {"found": "GET /v1/users now returns 410 Gone"}, session_id=WORKER)
    helper = Helper()
    assert watch.check(home, ask=helper) is None and len(helper.read) == 1
    settled(watch.SETTLED_AGE_S + 60)
    call("work_progress", {"found": "the login page loads 4 MB of scripts"}, session_id=WORKER)
    assert watch.check(home, ask=helper) is None and len(helper.read) == 1


def test_nothing_to_flag_starts_no_turn_and_is_counted(on, hermes, home, told):
    two(on)
    call("work_progress", {"found": "the login page loads 4 MB of scripts"}, session_id=WORKER)
    helper = Helper({"flag": False}, tokens=90)
    assert watch.check(home, ask=helper) is None
    assert batched() == [] and on.events("W1", kinds=("flag",)) == []
    seen = watch.metrics(on, time.time() - 60)
    assert (seen["watch_reads"], seen["watch_tokens"], seen["flags"]) == (1, 90, 0)


@pytest.mark.parametrize("answer", [
    {"flag": True, "between": ["W1"], "why": "it matters"},  # to nothing else
    {"flag": True, "between": ["W2"], "why": "it matters"},  # not what reported
    {"flag": True, "between": ["W1", "W9"], "why": "it matters"},  # no such work
    {"flag": True, "between": ["W1", "W2"], "why": ""},
    {"flag": "yes", "between": ["W1", "W2"], "why": "it matters"},
    "W1 and W2, obviously",
])
def test_a_flag_names_another_workstream_and_says_why(on, hermes, home, told, answer):
    two(on)
    call("work_progress", {"found": "the v1 users API is gone"}, session_id=WORKER)
    assert watch.check(home, ask=Helper(answer)) is None
    assert batched() == []


def test_a_read_that_failed_is_read_again_with_the_next_line(on, hermes, home, told):
    two(on)
    call("work_progress", {"found": "the v1 users API is gone"}, session_id=WORKER)
    with pytest.raises(RuntimeError):
        watch.check(home, ask=Helper(RuntimeError("no model")))
    call("work_progress", {"changed": "the client now calls v2"}, session_id=WORKER)
    helper = Helper(FLAG)
    assert watch.check(home, ask=helper)["woke"]
    assert "the v1 users API is gone" in helper.read[0] and "the client now calls v2" in helper.read[0]


def test_what_the_user_wrote_in_a_workstreams_chat_is_read_too(on, hermes, home, told):
    two(on)
    _chat_db(home, [(WORKER, "user", on.outbox_rows("W1", "start")[0]["text"], None),
                    (WORKER, "user", "Drop v1 altogether, we're on v2 from Monday", None)])
    helper = Helper({"flag": True, "between": ["W1", "W2"], "why": "the user is dropping v1, which W2 moves to"})
    assert watch.check(home, words={"W1"}, ask=helper)["ref"] == "W1"
    assert "W1 “Login bug” was told by the user in its chat" in helper.read[0]
    assert "«Drop v1 altogether, we're on v2 from Monday»" in helper.read[0]


def test_past_the_hourly_limit_a_flag_is_kept_and_the_bot_chat_told_once(on, hermes, home, told, monkeypatch):
    on.set_watch_budget({"reads": 30, "wakeups": 2})
    two(on)
    for number in range(3):
        call("work_progress", {"found": f"finding number {number}"}, session_id=WORKER)
        flag = watch.check(home, ask=Helper(FLAG))
        assert flag["woke"] == (number < 2)
    assert len(batched()) == 2
    note = work.digest(BOT_CHAT)
    assert "flagged 1 more thing in the last hour than it may start a turn for (2 an hour)" in note
    assert "flagged 1 more thing" not in work.digest(BOT_CHAT)  # said once
    seen = watch.metrics(on, time.time() - 60)
    assert (seen["flags"], seen["flags_held"]) == (3, 1)
    # The helper is shown what was flagged already.
    call("work_progress", {"found": "another"}, session_id=WORKER)
    helper = Helper()
    watch.check(home, ask=helper)
    assert "Already flagged in the last hour:" in helper.read[0] and "- W1 with W2: «" in helper.read[0]


def test_with_coordination_off_nothing_is_read(on, hermes, home, told):
    two(on)
    on.set_coordination("off")
    call("work_progress", {"found": "the v1 users API is gone"}, session_id=WORKER)
    helper = Helper(FLAG)
    assert watch.check(home, ask=helper) is None and helper.read == []


def test_a_report_and_a_turns_start_ask_for_a_read(on, hermes, home, monkeypatch):
    asked = []
    monkeypatch.setattr(watch, "noticed", lambda where, ref, words=False: asked.append((ref, words)))
    two(on)
    call("work_progress", {"steps": [{"step": "Read", "state": "doing"}]}, session_id=WORKER)
    assert asked == []  # a checklist alone is nothing to read
    call("work_progress", {"found": "the v1 users API is gone"}, session_id=WORKER)
    work.turn_started(WORKER_2)
    assert asked == [("W1", False), ("W2", True)]



def test_the_watch_sends_its_answers_shape_never_json_mode(home, monkeypatch):
    # Hermes sends json_mode as json_object, which the Claude subscription
    # provider refuses before calling Claude: every read failed (issue 848).
    calls = []

    class Llm:
        def complete_structured(self, **kwargs):
            calls.append(kwargs)
            return type("Result", (), {"parsed": {"flag": False}, "usage": None})()

    monkeypatch.setattr(watch, "_ctx", type("Ctx", (), {"llm": Llm()})())
    assert watch._ask(home, "instructions", "page") == ({"flag": False}, 0)
    [asked] = calls
    # Closed, which Claude's structured output requires (issue 1001).
    assert asked["json_schema"] == {**watch.SCHEMA, "additionalProperties": False} and "json_mode" not in asked
    assert asked["max_tokens"] == watch.MAX_TOKENS >= 1_000  # room for a reasoning model to answer
    # Hermes checks the answer against the schema: what check() takes passes.
    import jsonschema  # tests/requirements.txt: Hermes checks replies with it
    for answer in (FLAG, {"flag": False}, {"flag": False, "between": None, "why": None}, {},
                   {"flag": "true", "between": "W1"}):
        jsonschema.validate(answer, asked["json_schema"])


def test_reads_wait_a_moment_and_run_one_at_a_time(on, hermes, home, monkeypatch):
    ran = []

    class Ctx:
        llm = object()

    monkeypatch.setattr(watch, "_ctx", Ctx())
    monkeypatch.setattr(watch, "_tell", lambda *args: None)
    monkeypatch.setattr(watch, "BATCH_S", 0.01)
    monkeypatch.setattr(watch, "check", lambda where, words=(): ran.append(set(words)))
    watch.noticed(home, "W1")
    watch.noticed(home, "W2", words=True)
    deadline = time.time() + 5
    while not ran and time.time() < deadline:
        time.sleep(0.01)
    watch.stop()
    assert ran == [{"W2"}]


def test_a_read_that_failed_is_tried_again_on_its_own(on, hermes, home, monkeypatch):
    """Tribbie, 2026-12-01: a 429 on the read of W7's finding, and no line
    came after it, so nothing read it again. A failed read retries by
    itself, a few times, with the user's words it missed, and holds the
    Bot Chat's update meanwhile."""
    ran, answers = [], [RuntimeError("Error code: 429"), RuntimeError("timed out"), None]

    class Ctx:
        llm = object()

    def check(where, words=()):
        ran.append(set(words))
        answer = answers.pop(0)
        if answer is not None:
            raise answer

    monkeypatch.setattr(watch, "_ctx", Ctx())
    monkeypatch.setattr(watch, "_tell", lambda *args: None)
    monkeypatch.setattr(watch, "BATCH_S", 0.01)
    monkeypatch.setattr(watch, "RETRY_S", (0.05, 0.05))
    monkeypatch.setattr(watch, "check", check)
    watch.noticed(home, "W1", words=True)
    assert watch.reading(home)
    deadline = time.time() + 5
    while len(ran) < 3 and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    assert ran == [{"W1"}, {"W1"}, {"W1"}] and not watch.reading(home)
    # Past the last retry it waits for the next line...
    answers[:] = [RuntimeError("429")] * 3
    watch.noticed(home, "W1")
    deadline = time.time() + 5
    while len(ran) < 6 and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    assert len(ran) == 6 and not watch.reading(home)
    # ...whose read gets retries of its own, after a streak that used them all.
    answers[:] = [RuntimeError("429"), None]
    watch.noticed(home, "W2")
    deadline = time.time() + 5
    while len(ran) < 8 and time.time() < deadline:
        time.sleep(0.01)
    watch.stop()
    assert len(ran) == 8


def test_lines_that_come_while_a_failing_read_runs_get_retries_of_their_own(on, hermes, home, monkeypatch):
    ran, gate = [], threading.Event()

    class Ctx:
        llm = object()

    def check(where, words=()):
        ran.append(1)
        if len(ran) == 2:
            gate.wait(2)  # the retry is still reading when the next line comes
        if len(ran) < 4:
            raise RuntimeError("Error code: 429")

    monkeypatch.setattr(watch, "_ctx", Ctx())
    monkeypatch.setattr(watch, "_tell", lambda *args: None)
    monkeypatch.setattr(watch, "BATCH_S", 0.01)
    monkeypatch.setattr(watch, "RETRY_S", (0.05,))
    monkeypatch.setattr(watch, "check", check)
    watch.noticed(home, "W1")
    deadline = time.time() + 5
    while len(ran) < 2 and time.time() < deadline:
        time.sleep(0.01)
    watch.noticed(home, "W2")  # mid-read, with the retries spent once this one fails
    gate.set()
    deadline = time.time() + 5
    while len(ran) < 4 and time.time() < deadline:
        time.sleep(0.01)
    watch.stop()
    assert len(ran) == 4


def test_a_read_that_failed_after_the_helper_answered_is_read_again_from_the_same_lines(on, hermes, home, told,
                                                                                         monkeypatch):
    two(on)
    call("work_progress", {"found": "GET /v1/users now returns 410 Gone"}, session_id=WORKER)
    real, failed = work.work_store.Store.keep_watch_flag, []

    def keep(self, *args, **kwargs):
        if not failed:
            failed.append(True)
            raise RuntimeError("database is locked")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(work.work_store.Store, "keep_watch_flag", keep)
    with pytest.raises(RuntimeError):
        watch.check(home, ask=Helper(FLAG))
    helper = Helper(FLAG)
    assert watch.check(home, ask=helper)["ref"] == "W1"
    assert "410 Gone" in helper.read[0]


def test_a_flag_told_before_the_cursor_moved_is_not_told_again(on, hermes, home, told, monkeypatch):
    two(on)
    call("work_progress", {"found": "GET /v1/users now returns 410 Gone"}, session_id=WORKER)
    batched()
    real, failed = work.work_store.Store.set_meta, []

    def set_meta(self, key, value):
        if key == watch._CURSOR and not failed:
            failed.append(key)
            raise RuntimeError("database is locked")
        return real(self, key, value)

    monkeypatch.setattr(work.work_store.Store, "set_meta", set_meta)
    with pytest.raises(RuntimeError):
        watch.check(home, ask=Helper(FLAG))
    assert len([line for line in batched() if "may affect each other" in line]) == 1  # told before the cursor
    # The retry reads from the same cursor, with one that came since: no second flag or turn, and no
    # second answer paid for (notifier issue 1238).
    call("work_progress", {"changed": "the client now calls v2"}, session_id=WORKER)
    helper = Helper(FLAG)
    assert watch.check(home, ask=helper) is None
    assert helper.read == []
    assert len([line for line in batched() if "may affect each other" in line]) == 1
    assert len(on.ledger(since=0, kinds=("flag",), limit=10)) == 1
    # The cursor moved only as far as the flagged read went: the line that came since gets a read of its own.
    later = Helper()
    assert watch.check(home, ask=later) is None
    page, = later.read
    assert "the client now calls v2" in page and "410 Gone" not in page.split("The open workstreams:")[0]
    assert watch.check(home, ask=later) is None and len(later.read) == 1


def test_a_retry_whose_first_line_aged_out_keeps_no_second_flag(on, hermes, home, told, monkeypatch):
    """Notifier issue 1238: the flag is keyed by the cursor, which a
    failing cursor write leaves where it was, not by the read's first line,
    which can age out of the read before the retry."""
    two(on)
    call("work_progress", {"found": "GET /v1/users now returns 410 Gone"}, session_id=WORKER)
    batched()
    real, failed = work.work_store.Store.set_meta, []

    def set_meta(self, key, value):
        if key == watch._CURSOR and not failed:
            failed.append(key)
            raise RuntimeError("database is locked")
        return real(self, key, value)

    monkeypatch.setattr(work.work_store.Store, "set_meta", set_meta)
    with pytest.raises(RuntimeError):
        watch.check(home, ask=Helper(FLAG))
    call("work_progress", {"changed": "the client now calls v2"}, session_id=WORKER)
    store = work.work_store.Store(home)
    with store._db() as con:  # the first line is past NEW_AGE_S by the retry
        con.execute("UPDATE events SET at = ? WHERE kind = 'found'", (time.time() - watch.NEW_AGE_S - 60,))
    helper = Helper(FLAG)
    assert watch.check(home, ask=helper) is None
    assert helper.read == []
    assert len(on.ledger(since=0, kinds=("flag",), limit=10)) == 1
    assert len([line for line in batched() if "may affect each other" in line]) == 1
    # The line that came after the flagged read isn't skipped: it's read next, as a read of its own.
    later = Helper()
    assert watch.check(home, ask=later) is None
    page, = later.read
    assert "the client now calls v2" in page


def test_a_skipped_retry_leaves_a_log_line_with_the_key_and_the_cursor_move(on, hermes, home, told, monkeypatch, caplog):
    """Notifier issue 1238: a retry whose flag was kept moves the cursor
    without asking; that skip leaves a trace, so a report that seems missed
    can be followed later."""
    two(on)
    call("work_progress", {"found": "GET /v1/users now returns 410 Gone"}, session_id=WORKER)
    batched()
    real, failed = work.work_store.Store.set_meta, []

    def set_meta(self, key, value):
        if key == watch._CURSOR and not failed:
            failed.append(key)
            raise RuntimeError("database is locked")
        return real(self, key, value)

    monkeypatch.setattr(work.work_store.Store, "set_meta", set_meta)
    with pytest.raises(RuntimeError):
        watch.check(home, ask=Helper(FLAG))
    cursor = int(on.get_meta(watch._CURSOR) or 0)
    flagged = max(event["id"] for event in on.ledger(since=0, kinds=watch.KINDS, limit=10))
    call("work_progress", {"changed": "the client now calls v2"}, session_id=WORKER)
    caplog.set_level(logging.INFO)
    assert watch.check(home, ask=Helper(FLAG)) is None
    skips = [record.getMessage() for record in caplog.records if "skipped a retried read" in record.getMessage()]
    assert len(skips) == 1
    assert f"flag:after:{cursor}" in skips[0] and f"moving the cursor {cursor} -> {flagged} of " in skips[0]
    # A read that asks leaves no such line.
    caplog.clear()
    call("work_progress", {"changed": "the v2 client ships"}, session_id=WORKER)
    later = Helper()
    assert watch.check(home, ask=later) is None
    assert len(later.read) == 1  # this read asked
    assert not [record for record in caplog.records if "skipped a retried read" in record.getMessage()]


def test_a_line_during_a_retry_wait_restarts_the_retries(on, hermes, home, monkeypatch):
    ran = []

    class Ctx:
        llm = object()

    def check(where, words=()):
        ran.append(1)
        raise RuntimeError("Error code: 429")

    monkeypatch.setattr(watch, "_ctx", Ctx())
    monkeypatch.setattr(watch, "_tell", lambda *args: None)
    monkeypatch.setattr(watch, "BATCH_S", 0.01)
    monkeypatch.setattr(watch, "RETRY_S", (0.3,))
    monkeypatch.setattr(watch, "check", check)
    watch.noticed(home, "W1")
    deadline = time.time() + 5
    while len(ran) < 1 and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    watch.noticed(home, "W2")  # while the retry waits, its budget spent once it fails
    deadline = time.time() + 5
    while len(ran) < 3 and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.5)
    watch.stop()
    assert len(ran) == 3  # the waiting retry, then one of its own for the new line


def test_the_work_panel_lists_what_coordination_did_and_why(on, hermes, home, told):
    two(on)
    call("work_progress", {"found": "GET /v1/users now returns 410 Gone"}, session_id=WORKER)
    watch.check(home, ask=Helper(FLAG))
    item = on.outbox_add("W2", "send", WORKER_2, "Furina passes on: v1 is gone, check before you move to it", own=True)
    on.outbox_done(item, "accepted")
    work.work_coord.sent(on, on.get("W2"), "v1 is gone, check before you move to it", item, "steered", True)
    theirs = on.outbox_add("W2", "send", WORKER_2, "Also add a CSV option")
    work.work_coord.sent(on, on.get("W2"), "Also add a CSV option", theirs, "steered", False)
    made = on.proposal_add("W2", "Move W2 to the v2 users API")
    listed = work.app_list(home)["coordination"]
    assert listed["mode"] == "ask"
    proposal, sent, flag = listed["items"]
    assert (proposal["id"], proposal["kind"], proposal["status"], proposal["title"]) == (made, "proposal", "open",
                                                                                         "Billing export")
    assert (sent["kind"], sent["ref"], sent["state"], sent["how"]) == ("sent", "W2", "waiting",
                                                                       "added to the turn it was working on")
    assert [(line["ref"], line["kind"]) for line in sent["why"]] == [("W1", "found"), ("W1", "flag")]
    assert (flag["kind"], flag["ref"], flag["with"], flag["woke"], flag["text"]) == ("flag", "W1", ["W2"], True,
                                                                                    FLAG["why"])
    assert flag["why"] == [{"ref": "W1", "title": "Login bug", "kind": "found",
                            "text": "GET /v1/users now returns 410 Gone", "at": flag["why"][0]["at"]}]
    on.outbox_delivered(item)
    assert work.app_list(home)["coordination"]["items"][1]["state"] == "delivered"
    on.set_coordination("off")
    assert work.app_list(home)["coordination"] == {"mode": "off", "items": []}
    assert json.dumps(listed)  # plain data for the route


def test_more_lines_than_one_read_takes_are_read_oldest_first_and_the_rest_next(on, hermes, home, told, monkeypatch):
    two(on)
    monkeypatch.setattr(watch, "NEW_EVENTS", 2)
    again = []
    monkeypatch.setattr(watch, "noticed", lambda home, ref, **_: again.append(ref))
    for number in (1, 2, 3):
        call("work_progress", {"found": f"finding {number}"}, session_id=WORKER)
    again.clear()
    with pytest.raises(RuntimeError):  # a read that failed asks for no other: the next report brings one
        watch.check(home, ask=Helper(RuntimeError("no model")))
    assert again == []
    helper = Helper()
    assert watch.check(home, ask=helper) is None and again == [""]
    assert "«finding 1»" in helper.read[0].split("The open workstreams:")[0]
    assert "«finding 3»" not in helper.read[0].split("The open workstreams:")[0]
    assert watch.check(home, ask=helper) is None and again == [""]
    assert "«finding 3»" in helper.read[1].split("The open workstreams:")[0]


def test_work_no_bot_chat_coordinates_is_neither_read_nor_shown(on, hermes, home, told, monkeypatch):
    two(on)
    monkeypatch.setattr(watch, "_watched", lambda work: work.ref != "W2")
    call("work_progress", {"found": "the v1 users API is gone"}, session_id=WORKER)
    call("work_progress", {"assumes": "the v1 users API stays"}, session_id=WORKER_2)
    helper = Helper(FLAG)
    assert watch.check(home, ask=helper) is None and helper.read == []


def test_the_flag_keeps_the_other_sides_earlier_line(on, hermes, home, told):
    two(on)
    call("work_progress", {"assumes": "the v1 users API stays"}, session_id=WORKER_2)
    assert watch.check(home, ask=Helper()) is None
    call("work_progress", {"found": "GET /v1/users now returns 410 Gone"}, session_id=WORKER)
    assert watch.check(home, ask=Helper(FLAG))["woke"]
    line = batched()[-1]
    assert "W2 relies on, just now: «the v1 users API stays»" in line and "W1 found" in line


def test_flags_kept_without_a_turn_dont_reopen_the_hours_allowance(on, hermes, home, told, monkeypatch):
    two(on)
    on.set_watch_budget({"reads": 50, "wakeups": 1})
    for number in range(45):
        call("work_progress", {"found": f"finding {number}"}, session_id=WORKER)
        flag = watch.check(home, ask=Helper(FLAG))
        assert flag["woke"] is (number == 0)


def test_a_long_report_keeps_the_line_the_flag_is_about(on, hermes, home, told):
    two(on)
    # More lines than a read quotes (READ_LINES), so only the old selection's
    # slice would lose the first.
    call("work_progress", {"found": ["GET /v1/users now returns 410 Gone", "the docs say v2", "v2 needs a token",
                                     "the token is in the vault"]}, session_id=WORKER)
    for text in ("the vault needs a login", "the login is SSO", "retry tomorrow"):
        on.event_add("W1", "found", "worker", text)
    assert watch.check(home, ask=Helper(FLAG))["woke"]
    assert "«GET /v1/users now returns 410 Gone»" in batched()[-1]
    assert "«retry tomorrow»" in batched()[-1]


def test_what_the_user_wrote_while_it_ran_is_read_when_the_turn_ends(on, hermes, home, told, monkeypatch):
    two(on)
    seen = []
    monkeypatch.setattr(watch, "noticed", lambda home, ref, **_: seen.append(ref))
    monkeypatch.setattr(work.work_coord, "read_user_words", lambda home, store, item: 1)
    work._ledger_turn_end(home, on, on.get("W1"), "done", failed=False, began=time.time())
    assert seen == ["W1"]
    # Also when the board read those words first, so this read found none new.
    monkeypatch.setattr(work.work_coord, "read_user_words", lambda home, store, item: 0)
    on.event_add("W2", "user", "user", "Keep the CSV format")
    work._ledger_turn_end(home, on, on.get("W2"), "done", failed=False, began=time.time())
    # No words and no report: nothing to read.
    work._ledger_turn_end(home, on, on.get("W1"), "", failed=False, began=time.time() + 60)
    assert seen == ["W1", "W2"]


def test_what_the_user_wrote_reaches_the_watch_when_a_stopped_turn_ends(on, hermes, home, told, monkeypatch):
    two(on)
    seen = []
    monkeypatch.setattr(watch, "noticed", lambda home, ref, **_: seen.append(ref))
    monkeypatch.setattr(work.work_coord, "read_user_words", lambda home, store, item: 1)
    on.update("W1", status="stopped")
    work._turn_finished(on.get("W1").session_id, failed=False, interrupted=True)
    assert seen == ["W1"]


def test_what_the_user_wrote_reaches_the_watch_when_they_stop_the_turn_from_its_chat(on, hermes, home, told,
                                                                                  monkeypatch):
    # Interrupted with no work_stop and no redirect: the user stopped it in its own chat.
    two(on)
    seen = []
    monkeypatch.setattr(watch, "noticed", lambda home, ref, **_: seen.append(ref))
    monkeypatch.setattr(work.work_coord, "read_user_words", lambda home, store, item: 1)
    assert on.get("W1").status in work._SETTLES
    work._turn_finished(on.get("W1").session_id, failed=False, interrupted=True)
    assert seen == ["W1"]
    assert on.get("W1").status == "interrupted"


def test_an_older_own_send_keeps_its_state_after_many_later_sends(on, hermes, home):
    start()
    first = on.outbox_add("W1", "send", WORKER, "Use /v2/users", own=True)
    on.outbox_delivered(first)
    on.event_add("W1", "sent", "coordinator", "Use /v2/users", source=f"outbox:{first}:own")
    for number in range(55):
        on.outbox_add("W1", "send", WORKER, f"Later {number}")
    item, = [item for item in work.work_coord.app_items(on, {"W1": "Login bug"}) if item["kind"] == "sent"]
    assert item["state"] == "delivered"
    # The Bot Chat's board reads it the same way (notifier 673).
    lines = work.work_coord.board(home, on, [on.get("W1")], lambda at: "just now", lambda *_: True)["W1"]
    assert any("«Use /v2/users»" in line and "it's in its chat" in line for line in lines)


def test_a_turns_report_is_read_against_what_the_others_finished_with(on, hermes, home, told, monkeypatch):
    """Tribbie, 2026-12-01: W8 and W9 wrote a launch's copy around offline
    sync and W7's tests then found sync broken, none of them with a ledger
    line. Their reports are lines of their own: the watch reads W7's against
    the copy the others finished with, and the Bot Chat hears of both at once."""
    seen = []
    monkeypatch.setattr(watch, "noticed", lambda home, ref, **_: seen.append(ref))
    start("Release tests", "Run the test suite for release 1.4. Code freeze: don't change code.")
    start("Announcement", "Write ANNOUNCEMENT.md for release 1.4.")
    work._ledger_turn_end(home, on, on.get("W2"), "Wrote ANNOUNCEMENT.md: headline «Offline sync is here».",
                          failed=False, began=time.time())
    assert seen == ["W2"]
    assert watch.check(home, ask=Helper()) is None  # W2's report, read while W1 still ran: nothing to flag
    report = "3 passed, 1 failed: test_merge_keeps_newer_edit. merge() keeps the older edit. " + "x" * 300 + " Freeze kept."
    work._ledger_turn_end(home, on, on.get("W1"), report, failed=False, began=time.time())
    assert seen == ["W2", "W1"]
    helper = Helper({"flag": True, "between": ["W1", "W2"], "why": "W1's sync test fails; W2 headlines offline sync"})
    flag = watch.check(home, ask=helper)
    assert flag["ref"] == "W1" and flag["with"] == ["W2"]
    page = helper.read[-1]
    assert "W1 “Release tests” finished a turn, reporting, just now: «3 passed, 1 failed" in page
    assert "Freeze kept.»" in page  # the report's end, not only its start
    assert "it finished a turn, reporting, just now: «Wrote ANNOUNCEMENT.md: headline «Offline sync is here».»" in page
    line, = batched()
    assert "W1 “Release tests” and W2 “Announcement” may affect each other" in line
    # The Work panel shows the reports the flag rests on.
    shown = next(item for item in work.app_list(on.home)["coordination"]["items"] if item["kind"] == "flag")
    assert [(line["ref"], line["kind"]) for line in shown["why"]] == [("W2", "ended"), ("W1", "ended")]


def test_a_failed_or_empty_turn_is_no_report_to_read(on, hermes, home, told, monkeypatch):
    two(on)
    seen = []
    monkeypatch.setattr(watch, "noticed", lambda home, ref, **_: seen.append(ref))
    work._ledger_turn_end(home, on, on.get("W1"), "rate limited", failed=True, began=time.time())
    work._ledger_turn_end(home, on, on.get("W2"), "", failed=False, began=time.time())
    assert seen == []
    on.set_coordination("off")
    work._ledger_turn_end(home, on, on.get("W1"), "done", failed=False, began=time.time())
    assert seen == []


def test_a_work_update_waits_for_the_watchs_read_so_its_flag_goes_with_it(on, hermes, home, monkeypatch):
    """The report and the watch's flag about it reach the Bot Chat in one
    update, before it answers the user; a tapped answer never waits, nor
    does an update past the wait's limit."""
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    monkeypatch.setattr(work, "_coordinator_busy", lambda home, chat: False)
    reading = {"on": True}
    monkeypatch.setattr(watch, "reading", lambda home: reading["on"])
    start()
    work._queue_wake(on.home, BOT_CHAT, "- W1 “Login bug” finished. In short: the sync test fails")
    work._send_wake(on.home, BOT_CHAT)
    assert [row for row in on.outbox_rows("", "wake")] == []  # held for the read
    work._queue_wake(on.home, BOT_CHAT, "- A helper model ... thinks W1 and W2 may affect each other")
    reading["on"] = False
    work._send_wake(on.home, BOT_CHAT)
    sent, = on.outbox_rows("", "wake")
    assert "the sync test fails" in sent["text"] and "may affect each other" in sent["text"]
    assert batched() == []
    # Past the limit it goes, read or not.
    reading["on"] = True
    work._queue_wake(on.home, BOT_CHAT, "- W1 “Login bug” finished again")
    first = time.monotonic() - work.WAKE_WATCH_MAX_S - 1
    work._wakes[(str(on.home), BOT_CHAT)][1].cancel()
    with work._wake_lock:
        work._wake_held[(str(on.home), BOT_CHAT)] = first
    work._send_wake(on.home, BOT_CHAT)
    assert len(on.outbox_rows("", "wake")) == 2
    batched()

def test_lines_nothing_asked_about_are_read_by_the_update_that_carries_them(on, hermes, home, told, monkeypatch):
    """A lost turn-end notice (an error in the hook) or a plugin reload leaves
    a report in the ledger with nothing reading it: the work update asks for
    the read before it goes, and the flag rides that update."""
    two(on)
    # The lines are in the ledger but no notice asked for a read.
    on.event_add("W1", "ended", "worker", "the sync test fails")
    on.event_add("W2", "found", "worker", "the v1 users API is gone")
    asked = []
    monkeypatch.setattr(watch, "noticed", lambda where, ref, words=False: asked.append((ref, words)))
    assert watch.catch_up(home) is False  # the notice, not a read, is what ran
    assert asked == [("", False)]
    # Read them: the cursor moves past, and nothing is left to ask for.
    last = on.ledger(limit=1)[-1]["id"]
    on.set_meta(watch._CURSOR, str(last))
    asked.clear()
    assert watch.catch_up(home) is False and asked == []


def test_a_work_update_asks_for_the_read_of_lines_nothing_has_read(on, hermes, home, told, monkeypatch):
    """The update a report goes out as catches up for it (a lost notice, a
    reload), so the watch's read is on its way before the update is sent."""
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)
    monkeypatch.setattr(work, "_coordinator_busy", lambda home, chat: False)
    monkeypatch.setattr(watch, "reading", lambda home: False)
    asked = []
    monkeypatch.setattr(watch, "catch_up", lambda where: asked.append(where))
    start()
    work._queue_wake(on.home, BOT_CHAT, "- W1 “Login bug” finished. In short: the sync test fails")
    work._send_wake(on.home, BOT_CHAT)
    assert asked == [home]
    sent, = on.outbox_rows("", "wake")
    assert "the sync test fails" in sent["text"]


def test_a_plugin_load_catches_up_from_the_ledger(on, hermes, monkeypatch):
    """A reload starts with no pending read: registering the plugin asks for
    whatever the last copy had not read, so the report isn't lost."""
    import types

    monkeypatch.setattr(work, "_pinned_home", work._pinned_home)
    monkeypatch.setattr(work, "_is_child", work._is_child)
    monkeypatch.setattr(watch, "_ctx", watch._ctx)
    monkeypatch.setattr(watch, "_tell", watch._tell)
    seen = []
    monkeypatch.setattr(watch, "catch_up", lambda where: seen.append(where))
    ctx = types.SimpleNamespace(register_tool=lambda **tool: None)
    work.register(ctx, is_child=lambda session_id: False)
    assert seen == [work._pinned_home] and work._pinned_home is not None

def test_a_read_runs_inside_the_scope_of_the_home_it_reads(monkeypatch, home):
    """A gateway serving several profiles answers an unscoped model call as its
    launch profile: the read runs under the home it reads for."""
    entered = []

    class Scope:
        def __init__(self, where):
            self.where = where

        def __enter__(self):
            entered.append(self.where)

        def __exit__(self, *exc):
            return False

    class Llm:
        def complete_structured(self, **kwargs):
            return type("Result", (), {"parsed": {"flag": False}, "usage": None})()

    class Ctx:
        llm = Llm()

    monkeypatch.setattr(watch, "_profile_scope", lambda where: Scope(where))
    monkeypatch.setattr(watch, "_ctx", Ctx())
    assert watch._ask(home, "instructions", "page") == ({"flag": False}, 0)
    assert entered == [home]


def test_the_read_is_scoped_to_a_secondary_profiles_name(monkeypatch, home):
    """The bot's home names its profile; the launch home keeps the process's
    own scope (a custom HERMES_HOME included)."""
    import sys
    import types
    from contextlib import nullcontext

    calls = []
    profiles = types.ModuleType("hermes_cli.web_server_profiles")
    profiles._config_profile_scope = lambda profile, **_: (calls.append(profile), nullcontext())[1]
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_profiles", profiles)
    monkeypatch.setattr(work.work_broker, "profile_of",
                        lambda where: "second" if "second" in str(where) else "default")
    with watch._profile_scope(home / "profiles" / "second"):
        pass
    with watch._profile_scope(home):
        pass
    assert calls == ["second", None]

def test_the_model_call_sees_the_scope_the_read_enters(on, hermes, home, monkeypatch):
    """The scope must be set inside the read's copied context: a var set
    around ``context.run`` is invisible to it (the canary's unscoped read)."""
    import contextvars

    seen = {}
    scoped = contextvars.ContextVar("watch_scope", default="none")

    class Scope:
        def __enter__(self):
            self.token = scoped.set("bot")

        def __exit__(self, *exc):
            scoped.reset(self.token)
            return False

    class Llm:
        def complete_structured(self, **kwargs):
            seen["scope"] = scoped.get()
            return type("Result", (), {"parsed": {"flag": False}, "usage": None})()

    class Ctx:
        llm = Llm()

    monkeypatch.setattr(watch, "_profile_scope", lambda where: Scope())
    monkeypatch.setattr(watch, "_ctx", Ctx())
    monkeypatch.setattr(watch, "_tell", lambda *args: None)
    monkeypatch.setattr(watch, "BATCH_S", 0.01)
    two(on)
    call("work_progress", {"found": "the v1 users API is gone"}, session_id=WORKER)
    watch.noticed(home, "W1")
    deadline = time.time() + 5
    while "scope" not in seen and time.time() < deadline:
        time.sleep(0.01)
    watch.stop()
    assert seen["scope"] == "bot"


def test_other_work_watch_check_and_busy_start_use_bounded_list_queries(on, hermes, home, told, monkeypatch):
    two(on)
    calls = []
    real_list = store_mod.Store.list

    def spy_list(self, *args, **kwargs):
        calls.append(kwargs)
        return real_list(self, *args, **kwargs)

    monkeypatch.setattr(store_mod.Store, "list", spy_list)

    # work_tool._other_work uses bounded active + changed_since queries, never limit=-1.
    others = work._other_work(on, on.get("W1"))
    assert [row.ref for row in others] == ["W2"]
    assert calls and all(c.get("limit") == 500 for c in calls)
    assert any(c.get("active_only") for c in calls) and any(c.get("changed_since") is not None for c in calls)

    # work_watch.check uses bounded active + changed_since queries, never limit=-1.
    calls.clear()
    call("work_progress", {"found": "something"}, session_id=WORKER)
    watch.check(home, ask=Helper())
    assert calls and all(c.get("limit") == 500 for c in calls)
    assert any(c.get("active_only") for c in calls) and any(c.get("changed_since") is not None for c in calls)

    # work_start busy check uses limit=500.
    calls.clear()
    on.set_max_running(2)
    busy = call("work_start", {"title": "Third", "instructions": "Do third"})
    assert busy["ok"] is False and busy["error"] == "busy"
    assert any(c.get("active_only") and c.get("limit") == 500 for c in calls)


def test_watch_check_hydrates_ledger_event_on_idle_workstream_older_than_settled_age(on, hermes, home, told):
    """A ledger event on an open non-active workstream older than SETTLED_AGE_S
    with words=() must still be hydrated and evaluated against active work."""
    two(on)
    # Age W1 past SETTLED_AGE_S as a finished (non-active) open workstream; W2 stays active.
    on.update("W1", status="done")
    with on._db() as con:
        con.execute("UPDATE work SET updated_at = ? WHERE ref = 'W1'", (time.time() - watch.SETTLED_AGE_S - 600,))
    # Record a fresh ledger event on W1 without updating work.updated_at or passing words.
    on.event_add("W1", "found", "worker", "GET /v1/users now returns 410 Gone")
    helper = Helper(FLAG)
    flag = watch.check(home, words=(), ask=helper)
    assert flag is not None and flag["ref"] == "W1" and flag["with"] == ["W2"]
    assert len(helper.read) == 1 and "W1" in helper.read[0] and "GET /v1/users now returns 410 Gone" in helper.read[0]


def test_past_the_hourly_call_cap_non_flagging_reports_stop_calling_the_helper(on, hermes, home, told, monkeypatch):
    on.set_watch_budget({"reads": 2, "wakeups": 12})
    two(on)
    helper = Helper({"flag": False}, tokens=50)
    for number in range(4):
        call("work_progress", {"found": f"routine progress {number}"}, session_id=WORKER)
        assert watch.check(home, ask=helper) is None
    assert len(helper.read) == 2
    seen = watch.metrics(on, time.time() - 60)
    assert seen["watch_reads"] == 2 and seen["flags"] == 0
    # Once the earlier watch reads age out past an hour, new reports are read again.
    with on._db() as con:
        con.execute("UPDATE events SET at = at - 3700 WHERE kind = 'watch'")
    call("work_progress", {"found": "new finding next hour"}, session_id=WORKER)
    assert watch.check(home, ask=helper) is None
    assert len(helper.read) == 3


@pytest.mark.parametrize("bad", [None, [], {}, {"reads": 10}, {"reads": 10, "wakeups": 4, "extra": 1},
                                 *({"reads": v, "wakeups": 4} for v in (0, 241, 1.5, "2", True)),
                                 *({"reads": 10, "wakeups": v} for v in (-1, 121, 2.0, None, False))])
def test_invalid_budget_rejects_entire_settings_change(on, hermes, home, bad):
    before = work.app_settings(home)
    assert work.app_set_settings(home, {"coordination": "off", "watch_budget": bad})["error"] == "invalid"
    assert work.app_settings(home) == before


def test_budget_edits_preserve_usage_and_held_flags_until_rollover(on, hermes, home, told):
    two(on)
    high = {"reads": 240, "wakeups": 120}
    assert work.app_set_settings(home, {"watch_budget": high})["watch_budget"] == high
    assert work.app_set_settings(home, {"max_running": 3})["watch_budget"] == high
    helper = Helper(FLAG)

    def report(number):
        on.event_add("W1", "found", "worker", f"finding {number}")
        return watch.check(home, ask=helper)

    for number in range(31):  # beyond both old ceilings
        assert report(number)["woke"]
    assert work.app_set_settings(home, {"watch_budget": {"reads": 32, "wakeups": 1}})["ok"]
    assert not report(32)["woke"]
    assert report(33) is None and len(helper.read) == 32
    assert any(item.get("woke") is False for item in work.work_coord.app_items(on))
    on.set_watch_budget(high)
    assert "(1 an hour)" in watch.cap_line(on) and not watch.cap_line(on)
    on.set_watch_budget({"reads": 1, "wakeups": 1})
    with on._db() as con:
        con.execute("UPDATE events SET at = at - 3601 WHERE kind IN ('watch', 'flag')")
    assert report(34)["woke"] and len(helper.read) == 33


def test_daily_totals_include_a_full_day_at_the_maximum_budget(on):
    now = time.time()
    hourly = store_mod.WATCH_LIMITS["reads"]
    with on._db() as con:
        con.executemany("INSERT INTO events (ref, kind, who, detail, at) VALUES ('', ?, 'watch', ?, ?)",
                        ((kind, detail, now - hour * 3601) for hour in range(24) for _ in range(hourly)
                         for kind, detail in (("watch", '{"tokens":2}'), ("flag", '{"woke":false}'))))
    totals = watch.metrics(on, now - 86400)
    assert totals["watch_reads"] == totals["flags"] == totals["flags_held"] == 24 * hourly
    assert totals["watch_tokens"] == 48 * hourly


def test_inflight_reads_and_failed_attempts_cannot_reuse_the_last_slot(on, hermes, home, told):
    two(on)
    on.set_watch_budget({"reads": 1, "wakeups": 1})
    on.event_add("W1", "found", "worker", "new finding")

    def timeout(*args):
        assert store_mod.Store(home).reserve_watch_read("other process") is None
        raise TimeoutError

    with pytest.raises(TimeoutError):
        watch.check(home, ask=timeout)
    helper = Helper()
    assert watch.check(home, ask=helper) is None and not helper.read
    on.set_meta("watch_budget", "broken")
    assert on.watch_budget() == {"reads": 1, "wakeups": 1}


def test_catch_up_does_not_schedule_a_read_when_hourly_call_cap_is_reached(on, hermes, home, told, monkeypatch):
    on.set_watch_budget({"reads": 1, "wakeups": 12})
    two(on)
    call("work_progress", {"found": "first finding"}, session_id=WORKER)
    assert watch.check(home, ask=Helper({"flag": False}, tokens=40)) is None
    call("work_progress", {"found": "second finding"}, session_id=WORKER)
    scheduled = []
    monkeypatch.setattr(watch, "noticed", lambda *args, **kwargs: scheduled.append(args))
    assert watch.catch_up(home) is False
    assert scheduled == []


@pytest.mark.parametrize("slot, own", [
    ("provider: opencode-go\n    model: jev-1.16", False),
    ("provider: custom\n    model: gpt-decide\n    base_url: https://api.example.com/v1/decisions", False),
    ("provider: stepfun\n    model: step-3.7-flash", True),
    ("", True),
])
def test_a_model_that_only_decides_is_never_asked_to_write_a_read(home, monkeypatch, slot, own):
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(f"auxiliary:\n  conduit_work_watch:\n    {slot}\n" if slot else "{}\n", encoding="utf-8")
    asked = []

    class Llm:
        def complete_structured(self, **kwargs):
            asked.append(kwargs["task"])

    monkeypatch.setattr(watch, "_ctx", type("Ctx", (), {"llm": Llm()})())
    monkeypatch.setattr(watch, "_task", True)
    watch._read(home, "Read this.", "x", {"type": "object", "properties": {}})
    assert asked == [watch.TASK if own else None]
