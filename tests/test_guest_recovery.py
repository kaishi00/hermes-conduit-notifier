"""Recover, Reconnect and Retry: a dropped connection is answered from the ledger, never by running the turn again."""
import threading
import time

import pytest

from test_guest_loop import (KEY, FakeApi, FakeLane, _crash, _frame, add_guest, api, handlers, ledger_module,  # noqa: F401
                             lane, loop, loop_module, make_loop, peer, protocol, records, replies, reply_frames,
                             root, send, settle, turns)


def sync(turn, after=-1, req=None):
    return {"req": req or f"s-{turn}"[:64], "turn": turn, "after": after}


def _until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


class Paced(list):
    """A stream's frames: the first goes at once, each later one when the test lets it go."""

    def __init__(self, frames):
        super().__init__(frames)
        self.go = threading.Semaphore(0)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return self._paced(list.__getitem__(self, index))
        return list.__getitem__(self, index)

    def _paced(self, frames):
        for frame in frames:
            if not self.go.acquire(timeout=10):
                return
            yield frame

    def release_all(self):
        for _ in range(len(self)):
            self.go.release()


def streams_sent(lane, device):
    return [s for s in lane.to(device, protocol.STREAM)]


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(loop_module, "BATCH_INTERVAL_S", 0.01)


def _delta(text):
    return _frame("assistant.delta", {"delta": text})


# --- Reconnect ------------------------------------------------------------------------


def test_sync_of_a_running_turn_resends_what_came_after(loop, lane, api, records, root, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    frames = Paced([_frame("run.started", {"run_id": "run_1"}) + _delta("b0"),
                    _delta("b1"), _delta("b2"), _delta("b3"), _delta("b4"), _delta("b5"),
                    _frame("assistant.completed", {"content": "b0b1b2b3b4b5"})
                    + _frame("run.completed", {"usage": {}}) + _frame("done", {})])
    api.stream = lambda session_id, body: frames
    lane.deliver(device, protocol.SEND, send("turn-0101"))
    try:
        loop.poll_once(wait=0)
        for n in range(6):
            assert _until(lambda: len(streams_sent(lane, device)) == n + 1), f"batch {n} didn't go"
            if n < 5:
                frames.go.release()
        live = [(s[2], s[3]) for s in streams_sent(lane, device)]

        lane.deliver(device, protocol.SYNC, sync("turn-0101", after=2))
        loop.poll_once(wait=0)

        resent = [(s[2], s[3]) for s in streams_sent(lane, device)][6:]
        assert resent == live[3:6]
        assert [message_id for message_id, _ in resent] == [protocol.message_id("turn-0101", n) for n in (3, 4, 5)]
        assert ledger_module.Ledger(root).get("turn-0101").state == "running"
        frames.go.release()  # and the live stream carries on
        settle(loop)
    finally:
        frames.release_all()
    done = lane.to(device, protocol.DONE)
    assert [d[3]["n"] for d in done] == [6] and done[0][3]["text"] == "b0b1b2b3b4b5"
    assert len(api.streams()) == 1


def test_sync_of_a_waiting_turn_resends_its_prompt(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    ledger = ledger_module.Ledger(root)
    ledger.add_chat(ledger_module.Chat("api_w_chat", "laifu", guest.id, "shared", 1))
    ledger.begin("turn-0102", guest.id, "api_w_chat", "laifu")
    stream = protocol.stream_body("turn-0102", 0, [{"t": "delta", "text": "Let me check."}])
    prompt = protocol.prompt_body("turn-0102", 1, "p1", "approval", "Book it?", ["once", "always", "deny"])
    ledger.batch("turn-0102", 0, protocol.STREAM, stream)
    ledger.batch("turn-0102", 1, protocol.PROMPT, prompt)
    ledger.waiting("turn-0102")
    assert loop.lease()
    loop._recovered = True  # the turn is this process's own, waiting on the guest

    lane.deliver(peer("dev-a"), protocol.SYNC, sync("turn-0102", after=1))
    loop.poll_once(wait=0)

    assert [(s[1], s[2], s[3]) for s in lane.to(peer("dev-a"))] == [
        (protocol.PROMPT, protocol.message_id("turn-0102", 1), prompt)]


def test_a_repeated_send_of_a_running_turn_answers_like_a_sync(loop, lane, api, records, fast):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    frames = Paced([_frame("run.started", {"run_id": "run_1"}) + _delta("first"),
                    _frame("assistant.completed", {"content": "first"}) + _frame("done", {})])
    api.stream = lambda session_id, body: frames
    lane.deliver(device, protocol.SEND, send("turn-0103"))
    try:
        loop.poll_once(wait=0)
        assert _until(lambda: len(streams_sent(lane, device)) == 1)

        lane.deliver(device, protocol.SEND, send("turn-0103"))  # a double tap mid-turn
        loop.poll_once(wait=0)

        first, again = streams_sent(lane, device)
        assert again[2:] == first[2:]
        frames.go.release()
        settle(loop)
    finally:
        frames.release_all()
    assert len(api.streams()) == 1


# --- Recover ------------------------------------------------------------------------


def test_recover_resends_parts(loop, lane, api, records):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    long_text = "x" * 300_000
    api.stream = lambda session_id, body: reply_frames(long_text)
    lane.deliver(device, protocol.SEND, send("turn-0104"))
    loop.poll_once(wait=0)
    settle(loop)
    first = [(s[2], s[3]) for s in lane.to(device, protocol.DONE)]
    assert len(first) >= 2 and "".join(b["text"] for _, b in first) == long_text

    lane.deliver(device, protocol.SYNC, sync("turn-0104", after=-1))
    loop.poll_once(wait=0)

    again = [(s[2], s[3]) for s in lane.to(device, protocol.DONE)][len(first):]
    assert again == first
    assert len(api.streams()) == 1


def test_recover_sends_only_the_parts_after_after(loop, lane, api, records):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: reply_frames("y" * 300_000)
    lane.deliver(device, protocol.SEND, send("turn-0105"))
    loop.poll_once(wait=0)
    settle(loop)
    first = [(s[2], s[3]) for s in lane.to(device, protocol.DONE)]

    lane.deliver(device, protocol.SYNC, sync("turn-0105", after=first[0][1]["n"]))
    loop.poll_once(wait=0)
    assert [(s[2], s[3]) for s in lane.to(device, protocol.DONE)][len(first):] == first[1:]

    lane.deliver(device, protocol.SYNC, sync("turn-0105", after=first[-1][1]["n"], req="s-again-0105"))
    loop.poll_once(wait=0)  # the guest has it all: the last part again, never silence
    assert [(s[2], s[3]) for s in lane.to(device, protocol.DONE)][len(first) * 2 - 1:] == first[-1:]


def test_sync_of_a_failed_turn_resends_its_failed(loop, lane, api, records):
    add_guest(records, "dev-a")
    api.stream = lambda session_id, body: [_frame("run.started", {"run_id": "run_1"}),
                                           _frame("run.failed", {"error": "boom"}), _frame("done", {})]
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0106"))
    loop.poll_once(wait=0)
    settle(loop)
    (_, kind, message_id, body), = lane.to(peer("dev-a"))
    assert kind == protocol.FAILED

    lane.deliver(peer("dev-a"), protocol.SYNC, sync("turn-0106"))
    loop.poll_once(wait=0)

    assert lane.to(peer("dev-a"))[1:] == [("dev-a", protocol.FAILED, message_id, body)]


def test_sync_of_a_lost_turn_lists_its_tools(root, lane, api, records):
    guest = add_guest(records, "dev-a")
    ledger = _crash(root, guest.id, "turn-0107", "api_107_chat",
                    [(None, "web_search", "started"), (None, "web_search", "done"),
                     (None, "send_email", "started"), (None, "send_email", "failed"),
                     (None, "book_table", "started")])
    ledger.batch("turn-0107", 0, protocol.STREAM,
                 protocol.stream_body("turn-0107", 0, [{"t": "delta", "text": "On it."}]))
    restarted = make_loop(root, lane)
    try:
        lane.deliver(peer("dev-a"), protocol.SYNC, sync("turn-0107"))
        restarted.poll_once(wait=0)  # the restart ends it lost, then answers the sync
    finally:
        restarted.stop()

    (_, kind, message_id, body), = lane.to(peer("dev-a"))
    assert kind == protocol.FAILED and message_id == protocol.message_id("turn-0107", 1)
    assert body == {"turn": "turn-0107", "n": 1, "code": "lost",
                    "tools": [{"name": "web_search", "state": "done"},
                              {"name": "send_email", "state": "failed"},
                              {"name": "book_table", "state": "unknown"}]}
    assert api.streams() == []
    assert ledger.get("turn-0107").state == "lost"


def test_sync_of_an_unknown_turn_says_unknown(loop, lane, api, records):
    add_guest(records, "dev-a")
    lane.deliver(peer("dev-a"), protocol.SYNC, sync("turn-0108", req="sync0108"))
    loop.poll_once(wait=0)
    assert replies(lane, "dev-a") == [protocol.reply_body("sync0108", code="unknown")]

    # The app resends its send with the same turn id, then the same sync: not a kept "unknown".
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0108"))
    loop.poll_once(wait=0)
    settle(loop)
    lane.deliver(peer("dev-a"), protocol.SYNC, sync("turn-0108", req="sync0108"))
    loop.poll_once(wait=0)

    assert replies(lane, "dev-a") == [protocol.reply_body("sync0108", code="unknown")]
    done = lane.to(peer("dev-a"), protocol.DONE)
    assert len(done) == 2 and done[0] == done[1]
    assert len(api.streams()) == 1


def test_sync_of_another_guests_turn_is_not_theirs(loop, lane, api, records):
    add_guest(records, "dev-a")
    add_guest(records, "dev-b", name="Ben")
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0109"))
    loop.poll_once(wait=0)
    settle(loop)

    lane.deliver(peer("dev-b"), protocol.SYNC, sync("turn-0109", req="sync0109"))
    loop.poll_once(wait=0)

    assert lane.to(peer("dev-b")) == [("dev-b", protocol.REPLY, protocol.reply_id("sync0109"),
                                       protocol.reply_body("sync0109", code="not_yours"))]


# --- Retry ------------------------------------------------------------------------


def _turn(tools, state="lost"):
    return ledger_module.Turn(id="turn-0110", guest_id="g", chat_id="c", profile="laifu", run_id=None,
                              state=state, last_n=0, text=None, failure=None, tools=tuple(tools),
                              retry_of=None, started_at=0, ended_at=0, usage={})


def test_retry_framing_names_unknown_tools_as_unknown():
    turn = _turn([("0", "web_search", "done"), ("1", "send_email", "failed"), ("2", "book_table", "started"),
                  ("3", "web_search", "done")])
    assert handlers.retry_note(turn) == (
        "[An earlier attempt at this message stopped before it finished."
        " It finished: web_search, web_search."
        " It failed: send_email."
        " It started these, and whether they went through is unknown: book_table."
        " Check whether each happened before doing it again.]")
    assert handlers.retry_note(_turn([("0", "book_table", "started")])) == (
        "[An earlier attempt at this message stopped before it finished."
        " It started these, and whether they went through is unknown: book_table."
        " Check whether each happened before doing it again.]")
    assert handlers.retry_note(_turn([("0", "web_search", "done")])) == (
        "[An earlier attempt at this message stopped before it finished. It finished: web_search.]")
    assert handlers.retry_note(_turn([])) == (
        "[An earlier attempt at this message stopped before it finished, before running any tools.]")


def test_retry_after_a_lost_turn_tells_the_bot_what_ran(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    _crash(root, guest.id, "turn-0111", "api_111_chat",
           [(None, "web_search", "started"), (None, "web_search", "done"), (None, "book_table", "started")])
    loop.poll_once(wait=0)  # ends it lost
    lane.deliver(peer("dev-a"), protocol.SEND,
                 send("turn-0112", "Book us a table", chat="api_111_chat", bot=None, retry_of="turn-0111"))

    loop.poll_once(wait=0)
    settle(loop)

    stream_request, = api.streams()
    assert stream_request["path"] == "/api/sessions/api_111_chat/chat/stream"
    message = stream_request["body"]["message"]
    assert message == (
        "[Ayaka is writing.]\n"
        "[An earlier attempt at this message stopped before it finished. It finished: web_search."
        " It started these, and whether they went through is unknown: book_table."
        " Check whether each happened before doing it again.]\n"
        "Book us a table")
    assert "book_table" in message
    turn = ledger_module.Ledger(root).get("turn-0112")
    assert turn.prompt_sha == turns.prompt_digest(message)


def test_a_retry_is_its_own_turn_with_retry_of_set(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    ledger = _crash(root, guest.id, "turn-0113", "api_113_chat", [(None, "book_table", "started")])
    loop.poll_once(wait=0)
    lost = ledger.get("turn-0113")
    retry = send("turn-0114", "Book it", chat="api_113_chat", bot=None, retry_of="turn-0113")
    lane.deliver(peer("dev-a"), protocol.SEND, retry)
    loop.poll_once(wait=0)
    settle(loop)
    lane.deliver(peer("dev-a"), protocol.SEND, retry)  # the retry, delivered again: no third attempt
    loop.poll_once(wait=0)
    settle(loop)

    new = ledger.get("turn-0114")
    assert (new.retry_of, new.state, new.chat_id, new.guest_id) == ("turn-0113", "done", "api_113_chat", guest.id)
    assert ledger.get("turn-0113") == lost  # the earlier attempt keeps its own end
    assert len(api.streams()) == 1
    assert {s[3]["turn"] for s in lane.to(peer("dev-a"), protocol.DONE)} == {"turn-0114"}


def test_a_retry_of_a_new_chats_first_turn_runs_in_that_chat(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    _crash(root, guest.id, "turn-0115", "api_115_chat", [])
    loop.poll_once(wait=0)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0116", "Hi again", retry_of="turn-0115"))

    loop.poll_once(wait=0)
    settle(loop)

    assert [r for r in api.requests if r["path"] == "/api/sessions" and r["method"] == "POST"] == []
    stream_request, = api.streams()
    assert stream_request["path"] == "/api/sessions/api_115_chat/chat/stream"
    assert stream_request["body"]["message"] == (
        "[Ayaka is writing.]\n"
        "[An earlier attempt at this message stopped before it finished, before running any tools.]\n"
        "Hi again")
    assert ledger_module.Ledger(root).get("turn-0116").chat_id == "api_115_chat"


def test_retry_of_a_turn_still_running_is_refused(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    ledger = ledger_module.Ledger(root)
    ledger.add_chat(ledger_module.Chat("api_r_chat", "laifu", guest.id, "shared", 1))
    ledger.begin("turn-0117", guest.id, "api_r_chat", "laifu")
    ledger.begin("turn-0118", guest.id, "api_r_chat", "laifu")
    ledger.end("turn-0118", "done", text="Booked.", last_n=0)
    assert loop.lease()
    loop._recovered = True  # turn-0117 is this process's own, still running
    lane.deliver(peer("dev-a"), protocol.SEND,
                 send("turn-0119", chat="api_r_chat", bot=None, retry_of="turn-0117", req="retry0117"))
    lane.deliver(peer("dev-a"), protocol.SEND,
                 send("turn-0120", chat="api_r_chat", bot=None, retry_of="turn-0118", req="retry0118"))

    loop.poll_once(wait=0)

    assert replies(lane, "dev-a") == [protocol.reply_body("retry0117", code="not_ended"),
                                      protocol.reply_body("retry0118", code="not_ended")]
    assert api.requests == []
    assert ledger.get("turn-0119") is None and ledger.get("turn-0120") is None


def test_a_retry_of_someone_elses_turn_or_another_chat_is_not_theirs(loop, lane, api, records, root):
    a = add_guest(records, "dev-a")
    b = add_guest(records, "dev-b", name="Ben")
    _crash(root, b.id, "turn-0121", "api_b_chat", [])
    _crash(root, a.id, "turn-0122", "api_a_chat", [])
    ledger_module.Ledger(root).add_chat(ledger_module.Chat("api_a2_chat", "laifu", a.id, "shared", 1))
    loop.poll_once(wait=0)
    for number, (retry_of, chat) in enumerate([("turn-0121", "api_b_chat"), ("turn-0122", "api_a2_chat"),
                                               ("turn-0199", "api_a_chat")]):
        lane.deliver(peer("dev-a"), protocol.SEND,
                     send(f"turn-013{number}", chat=chat, bot=None, retry_of=retry_of, req=f"retry013{number}"))

    loop.poll_once(wait=0)

    assert replies(lane, "dev-a") == [protocol.reply_body(f"retry013{n}", code="not_yours") for n in range(3)]
    assert api.streams() == []


# --- A worker whose turn isn't its own any more ------------------------------------------


def _gone_turn(loop, lane, api, records, root, turn_id):
    """A turn whose first batch went, its stream held after it."""
    add_guest(records, "dev-a")
    frames = Paced([_frame("run.started", {"run_id": "run_1"}) + _delta("first"),
                    _delta(" second"),
                    _frame("assistant.completed", {"content": "first second"}) + _frame("done", {})])
    api.stream = lambda session_id, body: frames
    lane.deliver(peer("dev-a"), protocol.SEND, send(turn_id))
    loop.poll_once(wait=0)
    assert _until(lambda: len(streams_sent(lane, peer("dev-a"))) == 1)
    assert _until(lambda: ledger_module.Ledger(root).get(turn_id).run_id == "run_1")
    return frames


def _stopped(api, frames):
    """Waits for the worker's stop of the run, then ends the held stream, as
    Hermes ends a stopped run's (the fake server doesn't by itself)."""
    assert _until(lambda: any("/v1/runs/" in r["path"] for r in api.requests)), "the run wasn't stopped"
    frames.release_all()


def _assert_let_go(lane, api, turn_id):
    """The worker stopped the run, and sent nothing after the turn left it."""
    assert [r["path"] for r in api.requests if "/v1/runs/" in r["path"]] == ["/v1/runs/run_1/stop"]
    sent = lane.to(peer("dev-a"))
    assert [(s[1], s[3]["n"]) for s in sent if s[1] != protocol.FAILED] == [(protocol.STREAM, 0)]
    assert lane.to(peer("dev-a"), protocol.DONE) == []


def test_a_worker_whose_turn_another_holder_ended_lets_it_go(loop, lane, api, records, root, fast):
    frames = _gone_turn(loop, lane, api, records, root, "turn-0140")
    other = ledger_module.Ledger(root)
    try:
        assert other.end_lost("turn-0140")  # another lease holder's recovery
        frames.go.release()
        _stopped(api, frames)
        settle(loop)
    finally:
        frames.release_all()

    _assert_let_go(lane, api, "turn-0140")
    assert lane.to(peer("dev-a"), protocol.FAILED) == []
    turn = other.get("turn-0140")
    assert (turn.state, turn.last_n) == ("lost", 1)
    assert other.batches_after("turn-0140", -1) == []

    lane.deliver(peer("dev-a"), protocol.SYNC, sync("turn-0140"))
    loop.poll_once(wait=0)
    failed, = lane.to(peer("dev-a"), protocol.FAILED)
    assert failed[2] == protocol.message_id("turn-0140", 1) and failed[3]["code"] == "lost"
    assert [s[2] for s in lane.to(peer("dev-a"))].count(protocol.message_id("turn-0140", 1)) == 1


def test_a_worker_whose_loop_lost_the_lease_lets_its_turn_go(loop, lane, api, records, root, fast):
    frames = _gone_turn(loop, lane, api, records, root, "turn-0141")
    restarted = None
    try:
        loop.stop()  # this process lost the lease...
        restarted = make_loop(root, lane)
        restarted.poll_once(wait=0)  # ...and the next holder ended the turn lost
        frames.go.release()
        _stopped(api, frames)
        settle(loop)

        _assert_let_go(lane, api, "turn-0141")
        assert lane.to(peer("dev-a"), protocol.FAILED) == []
        lane.deliver(peer("dev-a"), protocol.SYNC, sync("turn-0141"))
        restarted.poll_once(wait=0)
    finally:
        frames.release_all()
        if restarted is not None:
            restarted.stop()
    failed, = lane.to(peer("dev-a"), protocol.FAILED)
    assert failed[2] == protocol.message_id("turn-0141", 1) and failed[3]["code"] == "lost"


def test_a_worker_without_the_lease_ends_its_turn_lost_and_sends_no_close(loop, lane, api, records, root, fast):
    frames = _gone_turn(loop, lane, api, records, root, "turn-0142")
    try:
        loop.stop()  # nobody else has taken the lease yet
        frames.go.release()
        _stopped(api, frames)
        settle(loop)
    finally:
        frames.release_all()

    _assert_let_go(lane, api, "turn-0142")
    assert lane.to(peer("dev-a"), protocol.FAILED) == []
    turn = ledger_module.Ledger(root).get("turn-0142")
    assert (turn.state, turn.last_n) == ("lost", 1)
