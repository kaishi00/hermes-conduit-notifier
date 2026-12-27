"""Two people in one Shared chat, on a Hermes that queues a chat's messages (its session authority):
whose turn runs is read from that queue (guest_admissions), so a guest's message waiting behind the
owner's turn neither holds the owner's tools nor takes the owner's prompt, and nothing uncertain is
ever read as the owner's."""
import importlib
import json
import sqlite3
import threading
import time

import pytest

from test_guest_loop import (WAIT, Waits, _frame, add_guest, api, approval_frame, handlers, lane, ledger_module,  # noqa: F401
                             loop, loop_module, make_loop, peer, protocol, records, records_module, replies, root,
                             send, settle, turns)
from test_guest_approvals import _until, answer, approvals, asking, fast, prompts  # noqa: F401
from test_guest_rules import NOW, SCHEMA, _blocked, _compress, _session, _tool, _write_guests, home, ledger  # noqa: F401
from test_turn_end_pushes import plugin, pushed  # noqa: F401

admissions = plugin.guest_admissions
CHAT = "api_shared_c"


def _admit(home, session, principal, *, status="started", request="r", payload=None, generation=1, admission=None):  # noqa: F811
    with sqlite3.connect(home / "state.db") as db:
        db.execute("INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id, "
                   "lineage_json, payload_json, payload_digest, intent, status, owner_epoch, generation) "
                   "VALUES (?,?,?,?,'[]',?,'d','queue',?,1,?)",
                   (admission or f"adm-{principal}-{request}", request, principal, session,
                    json.dumps(payload or {"text": "x"}), status, generation))


def _guest_payload(guest="g-c"):
    return {"text": "x", "api_turn_v1": {"turn_author": {"id": guest, "name": "Mei", "is_bot": False}}}


def _starts(session, turn_id):
    plugin._pre_llm_call(session_id=session, turn_id=turn_id, task_id="", user_message="hi",
                         conversation_history=[], platform="cli", model="m")


@pytest.fixture(autouse=True)
def _forget():
    yield
    plugin._owner_turns.clear()
    plugin._other_turns.clear()
    plugin._owner_chat_turns.clear()
    plugin._owner_children.clear()
    plugin._latest_turns.clear()
    plugin._guest_calls.clear()


@pytest.fixture
def waiting_guest(home, ledger):  # noqa: F811
    """The owner's turn runs in a Shared chat, and a guest's message waits behind it."""
    ledger.begin("turn-wait", "g-c", CHAT, "laifu")
    _admit(home, CHAT, "uid:0", request="owner-1")
    _admit(home, CHAT, "api", status="queued", request="run_g", payload=_guest_payload())
    return ledger


def _in(turn_id, tool="terminal", session=CHAT):
    return plugin._pre_tool_call(session_id=session, tool_name=tool, args={}, turn_id=turn_id, task_id="",
                                 tool_call_id="c1")


# --- The owner's tools --------------------------------------------------------------------


def test_the_owners_turn_keeps_its_tools_while_a_guests_message_waits(waiting_guest):
    assert _blocked(_in("t-owner"))  # not known to be the owner's yet: held
    _starts(CHAT, "t-owner")
    assert not _blocked(_in("t-owner"))
    assert not _blocked(_in("t-owner", "conduit_phone"))
    # Another turn of the same chat is still the guest's.
    assert _blocked(_in("t-guest")) and _blocked(_in("")) and _blocked(_in("t-guest", "conduit_phone"))


def test_the_guests_own_turn_is_never_read_as_the_owners(home, ledger):  # noqa: F811
    ledger.begin("turn-g", "g-c", CHAT, "laifu")
    _admit(home, CHAT, "api", request="run_g", payload=_guest_payload())
    _admit(home, CHAT, "uid:0", status="queued", request="owner-1")
    _starts(CHAT, "t-guest")
    assert _blocked(_in("t-guest")) and not plugin._owner_turns


@pytest.mark.parametrize("principal,request_id,payload", [
    ("api", "run_x", None),
    ("automation:agent:main", "note", {"text": "x", "local_automation_v1": {"identity": "i"}}),
    ("uid:0", "note", {"text": "x", "local_automation_v1": {"identity": "i"}}),
    ("uid:0", "note", {"text": "x", "native_text_v1": {"automation": {"identity": "i"}}}),
    ("uid:0", "conduit-plugin-" + "a" * 32, None),
    ("messaging:telegram", "m", None),
    ("cron-owner", "c", None),
    ("", "n", None),
])
def test_only_a_message_the_owner_sent_is_the_owners(home, ledger, principal, request_id, payload):  # noqa: F811
    ledger.begin("turn-g", "g-c", CHAT, "laifu")
    _admit(home, CHAT, principal, request=request_id, payload=payload)
    _starts(CHAT, "t-1")
    assert _blocked(_in("t-1"))


@pytest.mark.parametrize("broken", ["no table", "no turn", "two turns", "bad payload", "no store"])
def test_what_cant_be_told_stays_held(home, ledger, broken):  # noqa: F811
    ledger.begin("turn-g", "g-c", CHAT, "laifu")
    if broken == "no store":
        (home / "state.db").write_bytes(b"not a database" * 100)
    else:
        with sqlite3.connect(home / "state.db") as db:
            if broken == "no table":
                db.execute("DROP TABLE session_admissions")
        if broken in ("two turns", "bad payload"):
            _admit(home, CHAT, "uid:0", request="owner-1")
        if broken == "two turns":
            _admit(home, CHAT, "api", request="run_g", payload=_guest_payload())
        if broken == "bad payload":
            with sqlite3.connect(home / "state.db") as db:
                db.execute("UPDATE session_admissions SET payload_json='['")
    _starts(CHAT, "t-1")
    assert not plugin._owner_turns
    assert _blocked(_in("t-1"))


def test_a_compacted_chats_owner_turn_is_found_on_the_session_it_queues_on(home, waiting_guest):  # noqa: F811
    _compress(home, CHAT, "api_child")
    _starts("api_child", "t-owner")
    assert not _blocked(_in("t-owner", session="api_child"))


def test_the_owners_helper_keeps_its_tools_and_the_guests_doesnt(home, waiting_guest):  # noqa: F811
    _starts(CHAT, "t-owner")
    plugin._subagent_start(child_session_id="kid-o", parent_session_id=CHAT, parent_turn_id="t-owner")
    plugin._subagent_start(child_session_id="kid-g", parent_session_id=CHAT, parent_turn_id="t-guest")
    try:
        assert not _blocked(_in("t-kid", session="kid-o"))
        assert _blocked(_in("t-kid", session="kid-g"))
    finally:
        plugin._subagent_stop(child_session_id="kid-o", parent_session_id=CHAT)
        plugin._subagent_stop(child_session_id="kid-g", parent_session_id=CHAT)
    assert not plugin._owner_children


def test_a_fork_of_the_owners_turn_isnt_the_owners(waiting_guest, monkeypatch):
    _starts(CHAT, "t-owner")
    monkeypatch.setattr(plugin.forks, "inside", lambda: True)
    assert _blocked(_in("t-owner"))


def test_the_owners_approval_and_reply_reach_the_owner_past_a_waiting_guest(waiting_guest, pushed, monkeypatch):  # noqa: F811
    alerts = []
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: alerts.append(args))
    monkeypatch.setattr(plugin.calls, "note_waiting", lambda *args, **kwargs: False)
    _starts(CHAT, "t-owner")
    ask = dict(session_key="agent:main:x", session_id=CHAT, description="Delete it", command="rm x", pattern_key="d")
    plugin._pre_approval_request(turn_id="t-guest", **ask)
    assert not alerts and "approval.needed" not in [e["type"] for e in pushed]
    plugin._pre_approval_request(turn_id="t-owner", **ask)
    assert len(alerts) == 1 and [e["type"] for e in pushed].count("approval.needed") == 1


def test_a_branch_of_a_compacted_chat_isnt_that_chat(home, waiting_guest):  # noqa: F811
    _compress(home, CHAT, "api_branch")
    with sqlite3.connect(home / "state.db") as db:
        db.execute("UPDATE sessions SET model_config=? WHERE id='api_branch'", (json.dumps({"_branched_from": CHAT}),))
    assert not admissions.sender(home, "api_branch")[0] == "owner"
    assert admissions.waiting(home, "api_branch") == "" and admissions.waiting(home, CHAT) == "running"


def test_the_owners_failed_turn_is_said_even_when_its_end_names_no_turn(waiting_guest, pushed):  # noqa: F811
    def failed():
        del pushed[:]
        plugin._on_session_end(session_id=CHAT, completed=False, failed=True, interrupted=False)
        return [event["type"] for event in pushed].count("turn.failed")

    _starts(CHAT, "t-owner")
    assert failed() == 1
    with plugin._owner_turns_lock:
        plugin._latest_turns[CHAT] = "t-guest"  # a turn that isn't the owner's started since
    assert failed() == 0


# --- The guest's message waits -------------------------------------------------------------


@pytest.fixture
def queued(root, records, lane, api, fast, monkeypatch):  # noqa: F811
    """A guest with a chat, and the bot's own store beside the lane's."""
    monkeypatch.setattr(loop_module, "QUEUE_POLL_S", 0.02)
    add_guest(records, "dev-a")
    bot = root / "profiles" / "laifu"
    bot.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(bot / "state.db") as db:
        db.executescript(SCHEMA)
    made = make_loop(root, lane)
    device = peer("dev-a")
    lane.deliver(device, protocol.SEND, send("turn-first"))
    made.poll_once(wait=0)
    settle(made)
    chat = made.ledger.get("turn-first").chat_id
    _session(bot, chat)
    yield made, device, bot, chat, records.all()[0]
    made.stop()


def _say(made, lane, device, turn, chat):  # noqa: F811
    lane.deliver(device, protocol.SEND, send(turn, chat=chat, bot=None))
    made.poll_once(wait=0)


def test_a_guests_message_goes_to_hermes_once_the_running_turn_ends(queued, lane, api):  # noqa: F811
    made, device, bot, chat, _ = queued
    _admit(bot, chat, "uid:0")
    _say(made, lane, device, "turn-second", chat)
    time.sleep(0.2)
    assert len(api.streams()) == 1  # only the first turn's
    with sqlite3.connect(bot / "state.db") as db:
        db.execute("UPDATE session_admissions SET status='terminal', outcome='completed'")
    settle(made)
    assert len(api.streams()) == 2 and made.ledger.get("turn-second").state == "done"


def test_a_waiting_message_can_be_stopped_and_is_never_sent(queued, lane, api):  # noqa: F811
    made, device, bot, chat, _ = queued
    _admit(bot, chat, "uid:0")
    _say(made, lane, device, "turn-second", chat)
    assert made.stop_turn("turn-second")
    settle(made)
    ended = made.ledger.get("turn-second")
    assert (ended.state, ended.failure) == ("failed", "stopped") and len(api.streams()) == 1


def test_a_revoked_guests_waiting_message_is_never_sent(queued, lane, api, records):  # noqa: F811
    made, device, bot, chat, guest = queued
    _admit(bot, chat, "uid:0")
    _say(made, lane, device, "turn-second", chat)
    records.revoke(guest.id)
    settle(made)
    assert made.ledger.get("turn-second").state == "lost" and len(api.streams()) == 1


def test_a_chat_that_stays_busy_says_so(queued, lane, api, monkeypatch):  # noqa: F811
    made, device, bot, chat, _ = queued
    monkeypatch.setattr(loop_module, "QUEUE_WAIT_S", 0.1)
    _admit(bot, chat, "uid:0")
    _say(made, lane, device, "turn-second", chat)
    settle(made)
    (_, _, _, body), = [s for s in lane.to(device, protocol.FAILED) if s[3]["turn"] == "turn-second"]
    assert body["code"] == "busy" and len(api.streams()) == 1


def test_the_log_names_what_a_message_waits_behind(queued, lane, monkeypatch, caplog):  # noqa: F811
    made, device, bot, chat, _ = queued
    monkeypatch.setattr(loop_module, "QUEUE_POLL_S", 0.001)
    states = iter(["running", "running", "lost", "unread", "running", ""])
    monkeypatch.setattr(made, "_chat_state", lambda turn: next(states, ""))
    with caplog.at_level("INFO", logger=loop_module.logger.name):
        _say(made, lane, device, "turn-second", chat)
        settle(made)
    said = [record.getMessage() for record in caplog.records if "message waits" in record.getMessage()]
    assert said == ["A guest's message waits: " + loop_module.WAITS_FOR[state] for state in ("running", "lost", "unread")]


def test_a_guests_message_a_restart_cut_off_is_given_up_and_the_next_goes(queued, lane, api, monkeypatch):  # noqa: F811
    made, device, bot, chat, guest = queued
    _admit(bot, chat, "api", status="unknown", request="run_lost", payload=_guest_payload(guest.id), generation=3)
    gave = []

    def discard(session, profile, lost):
        gave.append((session, profile, lost))
        with sqlite3.connect(bot / "state.db") as db:
            db.execute("UPDATE session_admissions SET status='terminal', outcome='interrupted'")
        return True

    chats = importlib.import_module(loop_module.__package__ + ".gateway_chats")
    monkeypatch.setattr(chats, "session_api", lambda: object())
    monkeypatch.setattr(chats, "discard_lost", discard)
    _say(made, lane, device, "turn-second", chat)
    settle(made)
    assert gave == [(chat, "laifu", {"adm-api-run_lost": 3})]
    assert made.ledger.get("turn-second").state == "done"


def _lost(bot, chat, guest, request="run_lost"):
    _admit(bot, chat, "api", status="unknown", request=request, payload=_guest_payload(guest), generation=3)


def _gives_up(monkeypatch, bot, answers=(True,)):
    """The gateway's discard: each call's answer in turn (the last one again after), and what it was asked."""
    asked, left = [], list(answers)

    def settle(chat, profile, guests):
        asked.append((chat, profile, guests))
        done = left.pop(0) if len(left) > 1 else left[0]
        if done:
            with sqlite3.connect(bot / "state.db") as db:
                db.execute("UPDATE session_admissions SET status='terminal' WHERE status='unknown' AND principal_id='api'")
        return done

    monkeypatch.setattr(loop_module, "settle_on_gateway", settle)
    monkeypatch.setattr(loop_module, "SETTLE_RETRY_S", 0.02)
    return asked


def test_a_lane_outside_the_gateway_settles_through_it_and_tries_again(queued, lane, api, monkeypatch):  # noqa: F811
    made, device, bot, chat, guest = queued
    asked = _gives_up(monkeypatch, bot, (False, False, True))
    _lost(bot, chat, guest.id)
    _say(made, lane, device, "turn-second", chat)
    settle(made)
    assert len(asked) == 3 and asked[0][:2] == (chat, "laifu") and guest.id in asked[0][2]
    assert made.ledger.get("turn-second").state == "done"


def test_a_revoke_settles_what_a_restart_cut_off_while_it_can_still_be_told(queued, records, monkeypatch):  # noqa: F811
    made, _, bot, chat, guest = queued
    asked = _gives_up(monkeypatch, bot, (False, True))
    monkeypatch.setattr(made.lane, "forget", lambda device: None, raising=False)
    _lost(bot, chat, guest.id)
    with pytest.raises(records_module.GuestRecordError) as refused:
        handlers.revoke(made.root, guest.id, loop=made)
    assert refused.value.code == "run_still_going" and not records.get(guest.id).active
    handlers.revoke(made.root, guest.id, loop=made)
    assert asked == [(chat, "laifu", [guest.id])] * 2 and records.get(guest.id) is None


def test_a_gateway_that_died_under_the_lane_is_settled_without_a_new_message(queued, lane, api, monkeypatch):  # noqa: F811
    made, device, bot, chat, guest = queued
    asked = _gives_up(monkeypatch, bot)
    api.stream = lambda session_id, body: [_frame("run.started", {"run_id": "run_1"})]  # and then nothing
    _say(made, lane, device, "turn-second", chat)
    settle(made)
    assert made.ledger.get("turn-second").state == "failed" and not asked
    _lost(bot, chat, guest.id)
    made.poll_once(wait=0)
    assert [row[0] for row in asked] == [chat]


def test_an_unreadable_queue_is_never_read_as_nothing_lost(queued, lane, api, monkeypatch):  # noqa: F811
    made, device, bot, chat, guest = queued
    monkeypatch.setattr(loop_module, "LOST_WAIT_S", 0.1)

    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(loop_module.guest_admissions, "waiting", locked)
    monkeypatch.setattr(loop_module.guest_admissions, "lost_runs", locked)
    assert made._settle_lost_runs("laifu", [guest.id], chat) is False
    began = time.monotonic()
    _say(made, lane, device, "turn-second", chat)
    settle(made)
    assert time.monotonic() - began < 5  # the short wait, not the ten minutes
    assert made.ledger.get("turn-second").failure == "busy" and len(api.streams()) == 1


@pytest.mark.parametrize("then_free", [True, False])
def test_a_lane_that_lost_its_lease_while_waiting_neither_sends_nor_closes(queued, lane, api, then_free):  # noqa: F811
    made, device, bot, chat, _ = queued
    _admit(bot, chat, "uid:0")
    _say(made, lane, device, "turn-second", chat)
    time.sleep(0.1)
    made._stopped.set()
    if then_free:
        with sqlite3.connect(bot / "state.db") as db:
            db.execute("UPDATE session_admissions SET status='terminal'")
    settle(made)
    assert len(api.streams()) == 1
    assert not [s for s in lane.to(device, protocol.FAILED) if s[3]["turn"] == "turn-second"]
    assert made.ledger.get("turn-second").state in ("running", "lost")  # Recover says lost, never busy


def test_waiting_turns_never_hold_back_one_that_can_run():
    pool, order = loop_module._TurnPool(2), []
    gate, running = threading.Event(), threading.Event()

    def waits():
        with pool.idle():
            gate.wait(10)
        order.append("back")

    for name in "abcd":
        pool.submit(name, waits)
    pool.submit("free", running.set)
    assert running.wait(5), "four waiting turns held both places"
    peak, now, lock = [0], [0], threading.Lock()

    def busy():
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        time.sleep(0.05)
        with lock:
            now[0] -= 1

    for name in "efgh":
        pool.submit(name, busy)
    gate.set()
    assert pool.wait_idle(10) and len(order) == 4 and peak[0] <= 2
    assert pool._running == pool._returning == 0


def test_the_owners_cut_off_message_is_left_for_the_owner(queued, lane, api, monkeypatch):  # noqa: F811
    made, device, bot, chat, _ = queued
    monkeypatch.setattr(loop_module, "LOST_WAIT_S", 0.1)
    _admit(bot, chat, "uid:0", status="unknown")
    # Nor someone else's use of the API server, though it came the way a guest's does.
    _admit(bot, chat, "api", status="unknown", request="run_other", payload=_guest_payload("someone"))
    _say(made, lane, device, "turn-second", chat)
    settle(made)
    assert made.ledger.get("turn-second").failure == "busy" and len(api.streams()) == 1
    with sqlite3.connect(bot / "state.db") as db:
        assert db.execute("SELECT COUNT(*) FROM session_admissions WHERE status='unknown'").fetchone() == (2,)


def test_a_turn_that_couldnt_be_ended_yet_is_tried_again_soon(root, records, lane, api, fast, monkeypatch):  # noqa: F811
    add_guest(records, "dev-a")
    made = make_loop(root, lane)
    waits, ready = [], []
    read = lane.read_once
    monkeypatch.setattr(lane, "read_once", lambda wait: waits.append(wait) or read(wait))
    monkeypatch.setattr(made, "_settle_lost_runs", lambda *args: bool(ready))
    made.ledger.begin("turn-cut1", records.all()[0].id, "chat-1", "laifu")
    for _ in range(7):
        made.poll_once(wait=25)
    assert waits == [1, 2, 4, 8, 16, 25, 25]
    ready.append(True)
    made.poll_once(wait=25)
    assert waits[-1] == 25 and made.ledger.get("turn-cut1").state == "lost"
    made.stop()


# --- Approvals name the generation they were asked in ------------------------------------------


@pytest.mark.parametrize("named", [7, None])
def test_an_answer_names_the_generation_hermes_asked_in(loop, lane, api, records, fast, named):  # noqa: F811
    add_guest(records, "dev-a")
    device = peer("dev-a")
    frame = approval_frame("req_1")
    if named is not None:
        event, data = frame.decode().split("\ndata: ", 1)
        frame = (event + "\ndata: " + json.dumps({**json.loads(data), "execution_generation": named}) + "\n\n").encode()
    api.stream = lambda session_id, body: Waits(api, [
        _frame("run.started", {"run_id": "run_1"}), frame, WAIT,
        _frame("assistant.completed", {"content": "ok"}), _frame("done", {})])
    lane.deliver(device, protocol.SEND, send("turn-gen1"))
    loop.poll_once(wait=0)
    assert _until(lambda: prompts(lane, device))
    lane.deliver(device, protocol.ANSWER, answer("turn-gen1", "req_1", "once"))
    loop.poll_once(wait=0)
    settle(loop)
    expected = {"choice": "once", "request_id": "req_1"}
    if named is not None:
        expected["execution_generation"] = named
    assert [r["body"] for r in approvals(api)] == [expected]
