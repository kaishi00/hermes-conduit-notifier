import os
import importlib.util
import json
import pathlib
import re
import sys
import threading
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

# client.py imports the Hermes runtime for the state path; tests only exercise
# functions that never touch it, so provide a stub before loading the plugin.
if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

# _format_result imports the real strip_recommended from the Hermes runtime;
# mirror its exact semantics so formatting assertions match production.
if "tools" not in sys.modules:
    _tools = types.ModuleType("tools")
    _tools.__path__ = []
    sys.modules["tools"] = _tools
if "tools.clarify_tool" not in sys.modules:
    _clarify_tool = types.ModuleType("tools.clarify_tool")

    def _strip_recommended(text):
        stripped = str(text).strip()
        suffix = "(Recommended)"
        if stripped.casefold().endswith(suffix.casefold()):
            return stripped[: -len(suffix)].strip()
        return stripped

    _clarify_tool.strip_recommended = _strip_recommended
    sys.modules["tools.clarify_tool"] = _clarify_tool

# The repo directory name is hyphenated, so import the plugin modules under a
# synthetic package (the same trick Hermes's plugin loader performs).
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg
if "conduit_push.clarify_loop" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("conduit_push.clarify_loop", ROOT / "clarify_loop.py")
    _module = importlib.util.module_from_spec(_spec)
    sys.modules["conduit_push.clarify_loop"] = _module
    _spec.loader.exec_module(_module)

import conduit_push.clarify_loop as loop  # noqa: E402


class _FakeState:
    """Stand-in for client.load_state / poll_decision / enqueue / cancel_decision."""

    def __init__(self, poll_results):
        self.paired = True
        self.paused = False
        self.poll_results = list(poll_results)
        self.enqueued = []
        self.poll_ids = []
        self.cancelled_ids = []

    def load_state(self):
        return {"credential": "x"} if self.paired else None

    def notifications_paused(self):
        return self.paused

    def poll_decision(self, request_id):
        self.poll_ids.append(request_id)
        if self.poll_results:
            result = self.poll_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return {"status": "pending"}

    def enqueue(self, event):
        self.enqueued.append(event)
        # Match the real boundary: True = accepted by the delivery queue.
        return True

    def cancel_decision(self, request_id):
        # Stubbed so tests stay hermetic: the real client would attempt an
        # HTTPS call the moment the original clarify path wins the race.
        self.cancelled_ids.append(request_id)
        return True


def _install(fake):
    loop.client.load_state = fake.load_state
    loop.client.poll_decision = fake.poll_decision
    loop.client.notifications_paused = fake.notifications_paused
    loop.client.enqueue = fake.enqueue
    loop.client.cancel_decision = fake.cancel_decision
    loop.POLL_INTERVAL_SECONDS = 0.01


def _kwargs(next_call, args, **extra):
    return {"tool_name": "clarify", "args": args, "next_call": next_call, "session_id": "sess-1", **extra}


def _batch_args():
    """A two-question clarify invocation in the current wire shape."""
    return {
        "questions": [
            {"question": "Which environment?", "choices": ["staging", "prod"]},
            {"question": "Which tests should run?", "choices": ["unit", "ui"], "multi_select": True},
        ]
    }


def test_non_clarify_tools_pass_through_untouched():
    fake = _FakeState([])
    _install(fake)
    calls = []
    result = loop.middleware(tool_name="read_file", args={"path": "x"}, next_call=lambda a: calls.append(a) or "original")
    assert result == "original"
    assert fake.enqueued == []
    assert calls == [{"path": "x"}]


def test_an_unpaired_profile_pushes_nothing_and_returns_the_original_answer():
    fake = _FakeState([])
    fake.paired = False
    _install(fake)
    result = loop.middleware(**_kwargs(lambda a: "original", {"question": "Q?"}))
    assert result == "original"
    assert fake.enqueued == []


@pytest.mark.parametrize("no_push", ["unpaired", "dropped", "failed"])
def test_a_question_with_no_push_is_listed_while_it_waits(monkeypatch, no_push):
    # A phone on Direct Connection has no pairing, and reads what waits from
    # the Needs you list alone.
    fake = _FakeState([])
    fake.paired = no_push != "unpaired"
    if no_push == "dropped":
        fake.enqueue = lambda event: False
    if no_push == "failed":
        fake.enqueue = lambda event: (_ for _ in ()).throw(RuntimeError("no worker"))
    _install(fake)
    seen = []
    monkeypatch.setattr(loop.calls, "note_waiting", lambda *args, **kwargs: seen.append(("listed", args, kwargs)))
    monkeypatch.setattr(loop.calls, "cancel_alerts", lambda *args: seen.append(("dropped", args)))
    monkeypatch.setattr(loop.calls, "alert", lambda *args, **kwargs: seen.append(("alert", args)))
    result = loop.middleware(**_kwargs(lambda args: seen.append(("asked", args)) or "original", _batch_args()))
    assert result == "original"
    assert [step[0] for step in seen] == ["listed", "asked", "dropped"]
    _, args, kwargs = seen[0]
    assert args == ("sess-1", "question") and kwargs["listed_only"] is True
    assert [entry["question"] for entry in kwargs["questions"]] == ["Which environment?", "Which tests should run?"]
    assert seen[1] == ("asked", _batch_args())
    assert fake.poll_ids == []


def test_an_unpaired_question_leaves_the_list_when_its_prompt_raises(monkeypatch):
    fake = _FakeState([])
    fake.paired = False
    _install(fake)
    dropped = []
    monkeypatch.setattr(loop.calls, "note_waiting", lambda *args, **kwargs: True)
    monkeypatch.setattr(loop.calls, "cancel_alerts", lambda *args: dropped.append(args))

    def stopped(_args):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        loop.middleware(**_kwargs(stopped, {"question": "Q?"}))
    assert dropped == [("sess-1", "question")]


def test_an_unpaired_subagents_question_is_not_listed(monkeypatch):
    fake = _FakeState([])
    fake.paired = False
    _install(fake)
    monkeypatch.setattr(loop.calls, "note_waiting", lambda *args, **kwargs: pytest.fail("listed"))
    assert loop.middleware(is_child_session=lambda _id: True, **_kwargs(lambda a: "original", {"question": "Q?"})) == "original"


def test_a_pause_after_the_push_was_queued_stops_polling():
    # The relay refused the pairing after enqueue accepted the push: the push
    # is dropped, so the loop stops instead of polling the refusal.
    fake = _FakeState([])
    fake.paused = True
    _install(fake)
    result = loop.middleware(**_kwargs(lambda a: "original", {"question": "Q?"}))
    assert result == "original"
    assert [event["type"] for event in fake.enqueued] == ["input.needed", "notifications.clear"]
    assert fake.poll_ids == []


def test_queue_full_drop_uses_the_native_path_immediately_without_polling():
    # enqueue returning False means the event was dropped BEFORE delivery
    # (local queue full): the relay will never park the decision, so polling
    # is phantom work that can only burn the unknown grace before the
    # inevitable native fallback. The middleware must skip the race
    # entirely — no thread, no poll_decision calls, native answer now.
    fake = _FakeState([])
    dropped = []
    fake.enqueue = lambda event: dropped.append(event) or False
    _install(fake)
    threads = []

    def native(args):
        threads.append(threading.current_thread().name)
        return "native result"

    result = loop.middleware(**_kwargs(native, {
        "question": "Which environment?",
        "choices": ["staging", "prod"],
    }))
    assert result == "native result"
    # Deterministic regression proof: on the pre-fix code next_call ran on
    # the spawned "conduit-push-clarify" daemon thread; with the fix it runs
    # synchronously on the caller's thread.
    assert threads == [threading.current_thread().name]
    assert len(dropped) == 1, "the clarify event was attempted exactly once"
    assert fake.enqueued == []
    assert fake.poll_ids == [], "no phantom relay polling after a local drop"
    assert fake.cancelled_ids == []


def test_enqueue_exception_uses_the_native_path_without_polling():
    # An UNEXPECTED enqueue failure (worker startup, queue/runtime error) is
    # still just the optional push sidecar failing: the exception must not
    # abort the tool call, and the relay never parked a decision — so the
    # native path answers immediately, on the caller's thread, with no
    # phantom polling and no release attempt.
    fake = _FakeState([])

    def broken_enqueue(event):
        raise RuntimeError("worker startup failed")

    fake.enqueue = broken_enqueue
    _install(fake)
    threads = []

    def native(args):
        threads.append(threading.current_thread().name)
        return "native result"

    result = loop.middleware(**_kwargs(native, {
        "question": "Which environment?",
        "choices": ["staging", "prod"],
    }))
    assert result == "native result"
    assert threads == [threading.current_thread().name], "the native path must run on the caller's thread"
    assert fake.poll_ids == [], "no phantom relay polling after an enqueue failure"
    assert fake.cancelled_ids == []


def test_native_path_exceptions_propagate_through_the_enqueue_guard():
    # The guard exists only for the optional push sidecar: a failure raised
    # by the NATIVE clarify path itself must reach the caller even when
    # enqueue also failed — the fallback must never swallow it.
    fake = _FakeState([])

    def broken_enqueue(event):
        raise RuntimeError("queue down")

    fake.enqueue = broken_enqueue
    _install(fake)

    def broken_native(args):
        raise RuntimeError("native clarify failed")

    raised = None
    try:
        loop.middleware(**_kwargs(broken_native, {"question": "Q?"}))
    except RuntimeError as error:
        raised = error
    assert raised is not None and "native clarify failed" in str(raised)
    assert fake.poll_ids == []


def test_enqueue_reports_whether_the_event_was_queued():
    # The boundary the clarify loop depends on: True while the delivery
    # queue has capacity, False once it is full (event dropped) or the
    # profile lost its pairing.
    import queue as queue_module

    # Earlier tests in this file install fakes onto the shared client
    # module; reload so the GENUINE enqueue boundary is under test.
    importlib.reload(loop.client)
    original_load_state = loop.client.load_state
    original_events = loop.client._events
    original_worker_started = loop.client._worker_started
    loop.client._events = queue_module.Queue(maxsize=1)
    loop.client._worker_started = True  # keep the delivery worker unspawned
    try:
        loop.client.load_state = lambda: {"credential": "x"}  # paired, without touching the filesystem
        assert loop.client.enqueue({"type": "response.ready"}) is True
        assert loop.client.enqueue({"type": "response.ready"}) is False, "a full queue must drop and report False"
        loop.client.load_state = lambda: None  # unpaired: nothing can be delivered
        assert loop.client.enqueue({"type": "response.ready"}) is False, "an unpaired profile must report False"
    finally:
        loop.client.load_state = original_load_state
        loop.client._events = original_events
        loop.client._worker_started = original_worker_started


def test_relay_answer_wins_and_formats_like_the_builtin_tool():
    fake = _FakeState([{"status": "answered", "answer": "Red"}])
    _install(fake)
    release = threading.Event()

    def blocking_original(args):
        release.wait(5)
        return "never used"

    result = loop.middleware(**_kwargs(blocking_original, {
        "question": "Which color?",
        "choices": ["Red", "Blue"],
    }))
    release.set()
    parsed = json.loads(result)
    assert parsed == {
        "question": "Which color?",
        "choices_offered": ["Red (Recommended)", "Blue"],
        "user_response": "Red",
    }
    # The push carried the plugin-minted, answerable decision.
    event = fake.enqueued[0]
    assert event["type"] == "input.needed"
    assert event["body"] == "Which color?"
    decision = event["decision"]
    assert decision["kind"] == "clarify"
    assert decision["request_id"].startswith("conduit-push-")
    assert decision["question"] == "Which color?"
    assert decision["choices"] == ["Red (Recommended)", "Blue"]
    # A legacy scalar invocation pushes the SCALAR decision: no questions[],
    # so the relay parks it on the scalar path and answers {"answer": ...}.
    assert "questions" not in decision
    assert fake.poll_ids == [decision["request_id"]]


def test_original_answer_wins_when_gateway_responds_first():
    fake = _FakeState([])
    _install(fake)

    def original(args):
        return json.dumps({"question": "Q", "choices_offered": ["A"], "user_response": "A"})

    result = loop.middleware(**_kwargs(original, {"question": "Q"}))
    assert json.loads(result)["user_response"] == "A"


def test_a_native_answer_ends_the_poll_backoff_sleep_at_once(monkeypatch):
    # Answered on Hermes' own card during a long backoff sleep: the wait
    # (and its card on the Needs you list) must end within a step, not after
    # the sleep, or a Conduit on screen reading the list meanwhile draws the
    # answered question a second time (notifier#965).
    fake = _FakeState([])
    _install(fake)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 30.0)
    monkeypatch.setattr(loop, "CALL_ANSWER_POLL_SECONDS", 0.01)

    def original(args):
        time.sleep(0.1)
        return json.dumps({"question": "Q", "choices_offered": ["A"], "user_response": "A"})

    started = time.monotonic()
    result = loop.middleware(**_kwargs(original, {"question": "Q"}))
    assert json.loads(result)["user_response"] == "A"
    assert time.monotonic() - started < 5
    deadline = time.monotonic() + 2
    while not fake.cancelled_ids and time.monotonic() < deadline:
        time.sleep(0.01)
    assert fake.cancelled_ids == [fake.enqueued[0]["decision"]["request_id"]]


def _blocking_original(unused_value="unused"):
    release = threading.Event()
    holder = {}

    def original(args):
        release.wait(5)
        return unused_value

    return original, release


def _original_answered_once_released(fake, value):
    """Hermes' own prompt, answered as soon as the loop gives the relay up
    and releases the parked decision, so a test of a path that falls back
    doesn't wait out _blocking_original's 5 s."""

    def original(args):
        deadline = time.monotonic() + 5
        while not fake.cancelled_ids and time.monotonic() < deadline:
            time.sleep(0.005)
        return value

    return original


def test_poll_transport_errors_are_tolerated_until_answered():
    fake = _FakeState([
        RuntimeError("network down"),
        {"status": "pending"},
        {"status": "answered", "answer": "Blue"},
    ])
    _install(fake)
    original, release = _blocking_original()
    try:
        result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    finally:
        release.set()
    assert json.loads(result)["user_response"] == "Blue"


def test_recommended_label_is_stripped_from_relay_answer():
    fake = _FakeState([{"status": "answered", "answer": "Rebase onto main (Recommended)"}])
    _install(fake)
    original, release = _blocking_original()
    try:
        result = loop.middleware(**_kwargs(original, {
            "question": "How?",
            "choices": ["Rebase onto main", "Merge"],
        }))
    finally:
        release.set()
    assert json.loads(result)["user_response"] == "Rebase onto main"


def test_multi_select_answer_parses_json_and_csv():
    for raw in ('["Red", "Blue"]', "Red, Blue"):
        fake = _FakeState([{"status": "answered", "answer": raw}])
        _install(fake)
        original, release = _blocking_original()
        try:
            result = loop.middleware(**_kwargs(original, {
                "question": "Pick",
                "choices": ["Red", "Blue"],
                "multi_select": True,
            }))
        finally:
            release.set()
        assert json.loads(result)["user_response"] == ["Red", "Blue"]


def test_dict_shaped_choices_flatten_to_labels():
    fake = _FakeState([{"status": "answered", "answer": "Ship it"}])
    _install(fake)
    original, release = _blocking_original()
    try:
        loop.middleware(**_kwargs(original, {
            "question": "What now?",
            "choices": [{"label": "Ship it"}, {"description": "Hold"}, "Ask user"],
        }))
    finally:
        release.set()
    assert fake.enqueued[0]["decision"]["choices"] == ["Ship it (Recommended)", "Hold", "Ask user"]


def test_child_sessions_keep_the_original_path():
    fake = _FakeState([])
    _install(fake)
    kwargs = _kwargs(lambda a: "original", {"question": "Q?"}, session_id="child-1")
    result = loop.middleware(is_child_session=lambda session_id: session_id == "child-1", **kwargs)
    assert result == "original"
    assert fake.enqueued == []
    # The parent session still engages the loop.
    parent_kwargs = _kwargs(lambda a: "original", {"question": "Q?"}, session_id="parent-1")
    loop.middleware(is_child_session=lambda session_id: session_id == "child-1", **parent_kwargs)
    assert [event["type"] for event in fake.enqueued] == ["input.needed", "notifications.clear"]


def test_polling_stops_when_relay_expires_the_decision(monkeypatch):
    # pending once, then unknown: the relay's 2h TTL expired the decision.
    # The loop must stop polling (no third request) and wait for the
    # original path instead of hammering a request that can never succeed.
    fake = _FakeState([{"status": "pending"}, {"status": "unknown"}, {"status": "pending"}])
    _install(fake)
    cards = []
    monkeypatch.setattr(loop.calls, "keep_waiting_card", lambda request_id, card: cards.append(("keep", request_id, card)))
    monkeypatch.setattr(loop.calls, "forget_waiting_card", lambda request_id: cards.append(("forget", request_id)))
    original = _original_answered_once_released(fake, "late original result")
    result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    assert result == "late original result"
    assert len(fake.poll_ids) == 2, "polling must stop after unknown-following-pending"
    # The wait carries the card while the relay holds the decision, from its
    # first pending poll until it lets go (hermes-conduit#2556).
    decision = fake.enqueued[0]["decision"]
    assert cards == [("keep", decision["request_id"], decision), ("forget", decision["request_id"])]


def test_a_card_the_store_couldnt_keep_is_tried_again(monkeypatch):
    fake = _FakeState([{"status": "pending"}, {"status": "pending"}, {"status": "pending"},
                       {"status": "answered", "answer": "yes"}])
    _install(fake)
    writes = iter([False, True])
    kept = []
    monkeypatch.setattr(loop.calls, "keep_waiting_card", lambda request_id, card: kept.append(request_id) or next(writes))
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.0)
    original, release = _blocking_original("never used")
    try:
        loop.middleware(**_kwargs(original, {"question": "Q?"}))
    finally:
        release.set()
    assert len(kept) == 2, "once more after the failed write, then no more"


def test_a_push_that_never_parked_never_offers_its_card(monkeypatch):
    # Every poll unknown: the relay never held the decision, so the Needs
    # you list never hands Conduit a card whose answer it would refuse.
    fake = _FakeState([{"status": "unknown"}] * (loop.UNKNOWN_POLL_GRACE + 2))
    _install(fake)
    kept = []
    monkeypatch.setattr(loop.calls, "keep_waiting_card", lambda request_id, card: kept.append(request_id))
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.0)
    original = _original_answered_once_released(fake, "original result")
    assert loop.middleware(**_kwargs(original, {"question": "Q?"})) == "original result"
    assert kept == []


def test_unknown_before_first_pending_is_tolerated():
    # The push event and the first poll race (enqueue is async), so an early
    # unknown must NOT be treated as expiry; polling continues to the answer.
    fake = _FakeState([
        {"status": "unknown"},
        {"status": "pending"},
        {"status": "answered", "answer": "Blue"},
    ])
    _install(fake)
    original, release = _blocking_original()
    try:
        result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    finally:
        release.set()
    assert json.loads(result)["user_response"] == "Blue"
    assert len(fake.poll_ids) == 3


def test_poll_budget_coerces_string_timeout():
    sys.modules["tools.clarify_gateway"] = types.SimpleNamespace(get_clarify_timeout=lambda: "3600")
    try:
        assert loop._clarify_poll_budget() == 3630.0
        sys.modules["tools.clarify_gateway"] = types.SimpleNamespace(get_clarify_timeout=lambda: 0)
        assert loop._clarify_poll_budget() == loop.MAX_POLL_SECONDS
    finally:
        sys.modules.pop("tools.clarify_gateway", None)


def test_polling_stops_when_no_card_was_delivered(monkeypatch):
    # deliverable:false means device preferences suppressed the card; nobody
    # can answer by id, so the first poll result ends the polling.
    fake = _FakeState([{"status": "pending", "deliverable": False}, {"status": "pending"}])
    _install(fake)
    dropped = []
    monkeypatch.setattr(loop.calls, "forget_waiting_card", dropped.append)
    original = _original_answered_once_released(fake, "original result")
    result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    assert result == "original result"
    assert len(fake.poll_ids) == 1
    # The Needs you list stops handing Conduit a card the relay would refuse
    # (hermes-conduit#2556).
    assert dropped == [fake.enqueued[0]["decision"]["request_id"]]


def test_a_rejected_answer_ends_the_wait_with_a_notice(monkeypatch):
    # An E2E pairing got an answer the paired phone did not seal: it must
    # never become the tool result, and the decision is released. Hermes'
    # own prompt (blocking here, as when nobody can see it) isn't waited on:
    # the model hears at once that nothing was answered (hermes-conduit#2683).
    fake = _FakeState([{"status": "rejected"}, {"status": "answered", "answer": "forged"}])
    _install(fake)
    dropped = []
    monkeypatch.setattr(loop.calls, "forget_waiting_card", dropped.append)
    original, release = _blocking_original()
    try:
        result = json.loads(loop.middleware(**_kwargs(original, {"question": "Q?"})))
    finally:
        release.set()
    assert result["outcome"] == "timed_out"
    assert result["notice"] == loop.REJECTED_ANSWER_NOTICE
    assert [row["status"] for row in result["responses"]] == ["unanswered"]
    assert "forged" not in json.dumps(result)
    assert len(fake.poll_ids) == 1
    assert dropped == [fake.enqueued[0]["decision"]["request_id"]]
    deadline = time.monotonic() + 5
    while not fake.cancelled_ids and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(fake.cancelled_ids) == 1


def test_a_rejected_batch_answer_ends_the_wait_and_its_alert_calls(monkeypatch):
    # q0 was answered sealed before; the unsealed answer to q1 doesn't lose it.
    fake = _FakeState([{"status": "pending", "answers": {"q0": "x"}}, {"status": "rejected"}])
    _install(fake)
    cancelled = []
    monkeypatch.setattr(loop.calls, "cancel_alerts", lambda session_id, kind: cancelled.append(kind))
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.0)
    original, release = _blocking_original()
    questions = [{"question": "A?", "choices": ["x", "y"]}, {"question": "B?"}]
    try:
        result = json.loads(loop.middleware(**_kwargs(original, {"questions": questions})))
    finally:
        release.set()
    assert result["outcome"] == "timed_out" and result["notice"] == loop.REJECTED_SOME_ANSWERED_NOTICE
    assert [row["status"] for row in result["responses"]] == ["answered", "unanswered"]
    assert result["responses"][0]["user_response"] == "x"
    assert cancelled == ["question"]


def test_a_rejected_poll_keeps_the_answers_that_opened_in_it(monkeypatch):
    # A sealed q0 and an unsealed q1 landed between two polls: the poll that
    # comes back rejected still carries q0, which stands.
    fake = _FakeState([{"status": "rejected", "answers": {"q0": "y"}}])
    _install(fake)
    original, release = _blocking_original()
    questions = [{"question": "A?", "choices": ["x", "y"]}, {"question": "B?"}]
    try:
        result = json.loads(loop.middleware(**_kwargs(original, {"questions": questions})))
    finally:
        release.set()
    assert result["notice"] == loop.REJECTED_SOME_ANSWERED_NOTICE
    assert [(row["status"], row["user_response"]) for row in result["responses"]] == [("answered", "y"), ("unanswered", None)]


def test_consecutive_unknown_polls_stop_after_grace_window():
    # The push was never parked (dropped at enqueue or delivery): tolerate a
    # short grace for the delivery race, then stop instead of polling the
    # entire budget. The later "answered" must never be reached.
    fake = _FakeState([{"status": "unknown"}] * 5 + [{"status": "answered", "answer": "late"}])
    _install(fake)
    original = _original_answered_once_released(fake, "original result")
    old_grace = loop.UNKNOWN_POLL_GRACE
    loop.UNKNOWN_POLL_GRACE = 3
    try:
        result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    finally:
        loop.UNKNOWN_POLL_GRACE = old_grace
    assert result == "original result"
    assert len(fake.poll_ids) == 3, "polling must stop at the grace boundary"


def test_a_poll_answer_that_is_not_an_object_is_tolerated_until_answered():
    # A misbehaving relay or proxy answers 200 with a list, null or a string:
    # an unproductive poll, like a transport error, not a crash.
    fake = _FakeState([[], None, "ok", {"status": "answered", "answer": "Blue"}])
    _install(fake)
    original, release = _blocking_original("original result")
    try:
        result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    finally:
        release.set()
    assert json.loads(result)["user_response"] == "Blue"
    assert len(fake.poll_ids) == 4


def test_poll_answers_that_are_never_objects_fall_back_after_grace_window():
    fake = _FakeState([[], None, "ok", 7, ["answered"]])
    _install(fake)

    def original(args):
        # Hermes' own prompt is answered once the relay has been given up on.
        deadline = time.monotonic() + 5
        while len(fake.poll_ids) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        return "original result"

    old_grace = loop.UNKNOWN_POLL_GRACE
    loop.UNKNOWN_POLL_GRACE = 3
    try:
        result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    finally:
        loop.UNKNOWN_POLL_GRACE = old_grace
    assert result == "original result"
    assert len(fake.poll_ids) == 3, "polling stops at the grace boundary"
    deadline = time.monotonic() + 5
    while not fake.cancelled_ids and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(fake.cancelled_ids) == 1, "the parked decision is released"


def test_a_batch_answers_map_that_is_not_an_object_is_tolerated_until_answered():
    # A string or a list answers map is unproductive like a body that isn't
    # an object (#165), not a TypeError that leaves the decision parked.
    for answers in ("q0", ["q0"]):
        fake = _FakeState([
            {"status": "answered", "answers": answers, "remaining": []},
            {"status": "answered", "answers": {"q0": "staging"}, "remaining": []},
        ])
        _install(fake)
        original, release = _blocking_original("never used")
        try:
            result = loop.middleware(**_kwargs(original, {
                "questions": [{"question": "Which environment?", "choices": ["staging", "prod"]}],
            }))
        finally:
            release.set()
        assert json.loads(result)["responses"][0]["user_response"] == "staging", answers
        assert len(fake.poll_ids) == 2, answers


def test_persistent_transport_errors_stop_after_grace_window():
    # A persistently unreachable relay must not poll the full budget: errors
    # count against the same grace as unknowns.
    fake = _FakeState([RuntimeError("relay down")] * 5)
    _install(fake)
    original = _original_answered_once_released(fake, "original result")
    old_grace = loop.UNKNOWN_POLL_GRACE
    loop.UNKNOWN_POLL_GRACE = 3
    try:
        result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    finally:
        loop.UNKNOWN_POLL_GRACE = old_grace
    assert result == "original result"
    assert len(fake.poll_ids) == 3


def test_transport_error_after_pending_does_not_stop_immediately():
    # A transient blip after the decision was parked keeps polling to the
    # answer (the grace counter resets on a successful pending/answered view).
    fake = _FakeState([
        {"status": "pending"},
        RuntimeError("blip"),
        {"status": "answered", "answer": "Blue"},
    ])
    _install(fake)
    original, release = _blocking_original()
    try:
        result = loop.middleware(**_kwargs(original, {"question": "Q?"}))
    finally:
        release.set()
    assert json.loads(result)["user_response"] == "Blue"


def test_non_question_arg_shapes_still_produce_a_card():
    # LLMs deviate from the clarify schema; the hook path handled prompt /
    # message / questions[0] and the loop must too.
    fake = _FakeState([{"status": "answered", "answer": "Ship it"}])
    _install(fake)
    original, release = _blocking_original()
    try:
        loop.middleware(**_kwargs(original, {"prompt": "Deploy now?", "choices": ["Ship it"]}))
    finally:
        release.set()
    event = fake.enqueued[0]
    assert event["body"] == "Deploy now?"
    assert event["decision"]["question"] == "Deploy now?"


def test_poll_delay_backs_off_and_caps():
    old_base, old_cap = loop.POLL_INTERVAL_SECONDS, loop.MAX_POLL_BACKOFF_SECONDS
    loop.POLL_INTERVAL_SECONDS = 2.0
    loop.MAX_POLL_BACKOFF_SECONDS = 10.0
    try:
        assert loop._poll_delay(1) == 2.0
        assert loop._poll_delay(2) == 4.0
        assert loop._poll_delay(3) == 8.0
        assert loop._poll_delay(4) == 10.0
        assert loop._poll_delay(500) == 10.0
    finally:
        loop.POLL_INTERVAL_SECONDS, loop.MAX_POLL_BACKOFF_SECONDS = old_base, old_cap


def test_one_question_questions_array_is_batch_protocol_and_formats_batch_result():
    # A ONE-entry questions[] call is still batch protocol: the relay's
    # answers map must format into the upstream batch result shape, never
    # the legacy scalar shape.
    fake = _FakeState([
        {"status": "answered", "answers": {"q0": "staging"}, "remaining": []},
    ])
    _install(fake)
    original, release = _blocking_original("never used")
    try:
        result = loop.middleware(**_kwargs(original, {
            "questions": [{"question": "Which environment?", "choices": ["staging", "prod"]}],
        }))
    finally:
        release.set()
    parsed = json.loads(result)
    assert parsed == {
        "responses": [
            {"question": "Which environment?", "choices_offered": ["staging (Recommended)", "prod"], "status": "answered",
             "user_response": "staging"},
        ],
        "outcome": "submitted",
    }
    # Guard against "fixing" scalar by collapsing every single-question case:
    # a one-entry questions[] invocation pushes the BATCH wire shape.
    decision = fake.enqueued[0]["decision"]
    assert [q["qid"] for q in decision["questions"]] == ["q0"]
    assert decision["questions"][0]["question"] == "Which environment?"


def test_legacy_scalar_single_question_still_formats_scalar_result():
    # Provenance, not cardinality: this invocation used `question`, so the
    # push must be the scalar decision (no questions[]) — even though the
    # normalized internal batch has one entry. The relay then answers in the
    # scalar shape ({status, answer}); a batch-parked decision would return
    # {status, answers: {q0: ...}} and this branch would format an empty
    # answer, which is exactly the regression the wire shape prevents.
    fake = _FakeState([{"status": "answered", "answer": "staging"}])
    _install(fake)
    original, release = _blocking_original()
    try:
        result = loop.middleware(**_kwargs(original, {
            "question": "Which environment?",
            "choices": ["staging", "prod"],
        }))
    finally:
        release.set()
    decision = fake.enqueued[0]["decision"]
    assert decision["question"] == "Which environment?"
    assert decision["choices"] == ["staging (Recommended)", "prod"]
    assert "questions" not in decision, "a scalar invocation must push a scalar decision"
    parsed = json.loads(result)
    assert parsed["user_response"] == "staging"
    assert "responses" not in parsed, "the legacy scalar shape must not gain batch wrapping"


def test_native_result_returns_without_waiting_for_a_slow_release():
    # The release DELETE rides a daemon thread: a relay that hangs the
    # cancellation must never delay the user's native answer.
    fake = _FakeState([])
    _install(fake)
    cancel_started = threading.Event()
    release_cancel = threading.Event()

    def slow_cancel(request_id):
        cancel_started.set()
        release_cancel.wait(5)
        fake.cancelled_ids.append(request_id)
        return True

    loop.client.cancel_decision = slow_cancel

    def original(args):
        return "native result"

    started = threading.Event()
    result_holder = {}

    def run_middleware():
        started.set()
        result_holder["result"] = loop.middleware(**_kwargs(original, {"question": "Q?"}))

    worker = threading.Thread(target=run_middleware, daemon=True)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive(), "middleware returned while cancellation was still hanging"
    assert result_holder["result"] == "native result"
    assert cancel_started.wait(5), "the release must still be fired, just off-thread"
    release_cancel.set()


def test_batch_push_preserves_every_question_and_relay_completion_wins():
    fake = _FakeState([
        {"status": "pending", "remaining": ["q0", "q1"], "answers": {}},
        {"status": "answered", "answers": {"q0": "staging", "q1": '["unit"]'}, "remaining": []},
    ])
    _install(fake)
    original, release = _blocking_original("never used")
    try:
        result = loop.middleware(**_kwargs(original, _batch_args()))
    finally:
        release.set()

    # The pushed decision carried the FULL batch with gateway-style qids.
    event = fake.enqueued[0]
    decision = event["decision"]
    assert decision["request_id"].startswith("conduit-push-")
    assert [(q["qid"], q["question"]) for q in decision["questions"]] == [
        ("q0", "Which environment?"),
        ("q1", "Which tests should run?"),
    ]
    assert decision["questions"][1]["multi_select"] is True
    assert event["body"] == "Which environment?", "the body stays the collapsed summary"
    assert decision["question"] == "Which environment?"

    # The relay completion formatted exactly like the built-in batch result.
    parsed = json.loads(result)
    assert parsed == {
        "responses": [
            {"question": "Which environment?", "choices_offered": ["staging (Recommended)", "prod"], "status": "answered",
             "user_response": "staging"},
            {"question": "Which tests should run?", "choices_offered": ["unit (Recommended)", "ui"], "status": "answered",
             "user_response": ["unit"]},
        ],
        "outcome": "submitted",
    }
    # The completed decision must not be cancelled after the relay won.
    assert fake.cancelled_ids == []


def test_native_answer_wins_and_releases_the_batch_decision():
    fake = _FakeState([])
    _install(fake)

    def original(args):
        return json.dumps({"responses": [{"question": "native", "user_response": "x"}]})

    result = loop.middleware(**_kwargs(original, _batch_args()))
    assert json.loads(result)["responses"][0]["question"] == "native"
    assert len(fake.cancelled_ids) == 1, "the parked decision is released so late device answers are rejected"
    assert fake.cancelled_ids[0].startswith("conduit-push-")


def test_batch_legacy_collapsed_answer_formats_absences():
    # An old relay/pre-batch device answers only the collapsed copy: the
    # result keeps every row, with the other questions unanswered and a null
    # response (upstream absence semantics), never a fake full-batch success.
    fake = _FakeState([{"status": "answered", "answer": "staging"}])
    _install(fake)
    original, release = _blocking_original()
    try:
        result = loop.middleware(**_kwargs(original, _batch_args()))
    finally:
        release.set()
    parsed = json.loads(result)
    assert [(row["status"], row["user_response"]) for row in parsed["responses"]] == [
        ("answered", "staging"), ("unanswered", None)]
    assert parsed["responses"][1]["question"] == "Which tests should run?"


def test_batch_progress_resets_the_poll_backoff():
    # A shrinking remaining set means answers are landing: the loop must
    # return to the short interval instead of compounding the capped backoff
    # while the user is mid-batch (each subsequent answer would otherwise
    # wait out the growing, capped delay).
    fake = _FakeState([
        {"status": "pending", "remaining": ["q0", "q1"]},
        {"status": "pending", "remaining": ["q1"], "answers": {"q0": "staging"}},
        {"status": "answered", "answers": {"q1": "ui"}, "remaining": []},
    ])
    _install(fake)
    sleeps = []
    real_sleep = loop.time.sleep
    # time.sleep is the module's, so another test's thread still winding down
    # in this worker would land here too: count only this loop's own sleeps.
    caller = threading.get_ident()

    def fake_sleep(seconds):
        if threading.get_ident() == caller:
            sleeps.append(seconds)
        else:
            real_sleep(seconds)

    loop.time.sleep = fake_sleep
    original, release = _blocking_original("never used")
    try:
        result = loop.middleware(**_kwargs(original, _batch_args()))
    finally:
        loop.time.sleep = real_sleep
        release.set()
    assert json.loads(result)["responses"][1]["user_response"] == ["ui"]
    # Poll 1 sleeps the base interval; poll 2 saw remaining shrink (2 -> 1),
    # so its sleep RESETS to base instead of backing off to 2x base.
    assert sleeps == [loop.POLL_INTERVAL_SECONDS, loop.POLL_INTERVAL_SECONDS]


def test_unparseable_clarify_args_keep_the_original_path_without_a_card():
    fake = _FakeState([])
    _install(fake)
    result = loop.middleware(**_kwargs(lambda a: "original", {"questions": [{"no_question": True}]}))
    assert result == "original"
    assert fake.enqueued == []


def test_single_question_decision_never_cancels_when_relay_wins():
    fake = _FakeState([{"status": "answered", "answer": "Red"}])
    _install(fake)
    original, release = _blocking_original()
    try:
        result = loop.middleware(**_kwargs(original, {"question": "Which color?", "choices": ["Red", "Blue"]}))
    finally:
        release.set()
    assert json.loads(result)["user_response"] == "Red"
    assert fake.cancelled_ids == []

def test_user_agent_derives_from_the_plugin_version():
    # One source of truth: bumping PLUGIN_VERSION updates the relay UA
    # automatically instead of leaving a stale hand-written constant.
    assert loop.client.USER_AGENT == f"Hermes-Conduit-Notifier/{loop.client.PLUGIN_VERSION}"
    manifest = re.search(r"^version:\s*(\S+)", (ROOT / "plugin.yaml").read_text(), re.M).group(1)
    assert loop.client.PLUGIN_VERSION == manifest


def test_send_now_redacts_only_when_the_profile_opts_in(monkeypatch, tmp_path):
    client = loop.client
    sent = []
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append(kwargs["payload"]) or {})
    # Redacting mints a redact_key and saves it with the pairing.
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")
    event = {"event_id": "approval:12345678", "type": "approval.needed", "body": "Run rm -rf build"}

    monkeypatch.setattr(client, "load_state", lambda: {"relay_url": "https://relay", "credential": "x"})
    client.send_now(event)
    monkeypatch.setattr(client, "load_state", lambda: {"relay_url": "https://relay", "credential": "x", "redact_content": True})
    client.send_now(event)

    assert sent[0]["body"] == "Run rm -rf build"
    assert "body" not in sent[1]


def test_enqueued_events_are_redacted_once_on_delivery(monkeypatch, tmp_path):
    # Other tests replace loop.client.enqueue with a fake for good, so load a
    # private copy of the real client module to exercise the real queue.
    spec = importlib.util.spec_from_file_location("conduit_push._client_under_test", ROOT / "client.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")
    sent = []
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append(kwargs["payload"]) or {})
    monkeypatch.setattr(client, "load_state", lambda: {"relay_url": "https://relay", "credential": "x", "redact_content": True})
    event = {
        "event_id": "input:12345678",
        "type": "input.needed",
        "body": "Deploy to prod?",
        "decision": {"kind": "clarify", "request_id": "conduit-push-abc123", "question": "Deploy to prod?", "choices": ["Yes", "No"]},
    }

    assert client.enqueue(event)
    client._events.join()

    assert len(sent) == 1
    assert "body" not in sent[0]
    assert "Deploy to prod?" not in json.dumps(sent[0])
    assert "choices" not in sent[0]["decision"]
    assert "Yes" not in json.dumps(sent[0]) and "No" not in json.dumps(sent[0])


def test_redacted_event_ids_are_keyed_but_stable(monkeypatch):
    client = loop.client
    sent = []
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append(kwargs["payload"]) or {})
    event = {"event_id": "approval:0123456789abcdef0123456789abcdef", "type": "approval.needed"}
    for key in ("a", "a", "b"):
        monkeypatch.setattr(client, "load_state", lambda k=key: {"relay_url": "https://relay", "credential": "c", "redact_content": True, "redact_key": k})
        client.send_now(event)
    assert sent[0]["event_id"] == sent[1]["event_id"]  # replays still dedupe
    assert sent[0]["event_id"] != event["event_id"]
    assert sent[0]["event_id"] != sent[2]["event_id"]
    assert sent[0]["event_id"].startswith("approval:")


def test_set_redact_content_and_repairing_keep_the_flag(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("conduit_push._client_state_under_test", ROOT / "client.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")

    assert client.set_redact_content(True) is False  # unpaired: nothing to configure

    monkeypatch.setattr(client, "_request", lambda url, **kwargs: {"credential": "c", "installation_id": "i"})
    client.claim_pairing("CODE")
    assert client.set_redact_content(True) is True
    assert client.load_state()["redact_content"] is True
    key = client.load_state()["redact_key"]
    assert key and key != "c"

    client.claim_pairing("CODE")  # re-pair
    assert client.load_state()["redact_content"] is True
    assert client.load_state()["redact_key"] == key
    client.set_redact_content(False)
    assert not client.load_state().get("redact_content")


def test_missing_redact_key_is_minted_once_and_reused(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("conduit_push._client_key_under_test", ROOT / "client.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")
    client.save_state({"relay_url": "https://relay", "credential": "c", "redact_content": True})
    sent = []
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append(kwargs["payload"]) or {})
    event = {"event_id": "approval:0123456789abcdef", "type": "approval.needed"}
    client.send_now(event)
    client.send_now(event)
    assert sent[0]["event_id"] == sent[1]["event_id"] != event["event_id"]
    assert client.load_state()["redact_key"]


def _client_racing(monkeypatch, tmp_path, name, meanwhile):
    """A fresh client whose first key minting lets another process (``meanwhile``,
    on a thread) change the pairing; returns the client and that thread."""
    spec = importlib.util.spec_from_file_location(name, ROOT / "client.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")
    other = threading.Thread(target=meanwhile, args=(client,))
    real_token_hex = client.secrets.token_hex

    def token_hex(size):
        if not other.ident:
            other.start()
            other.join(0.5)  # done at once, unless the pairing is locked
        return real_token_hex(size)

    monkeypatch.setattr(client, "secrets", types.SimpleNamespace(token_hex=token_hex))
    return client, other


def _repair(client):
    client.save_state({"relay_url": "https://relay", "credential": "new", "installation_id": "phone-B"})


def test_the_redaction_switch_keeps_a_pairing_replaced_meanwhile(monkeypatch, tmp_path):
    client, other = _client_racing(monkeypatch, tmp_path, "conduit_push._client_switch_repaired", _repair)
    client.save_state({"relay_url": "https://relay", "credential": "old", "installation_id": "phone-A"})
    assert client.set_redact_content(True) is True
    other.join(5)
    saved = client.load_state()
    assert (saved["credential"], saved["installation_id"]) == ("new", "phone-B")


def test_the_redaction_switch_doesnt_restore_a_pairing_removed_meanwhile(monkeypatch, tmp_path):
    client, other = _client_racing(monkeypatch, tmp_path, "conduit_push._client_switch_unpaired",
                                   lambda client: client.remove_state())
    client.save_state({"relay_url": "https://relay", "credential": "revoked", "installation_id": "phone-A"})
    client.set_redact_content(True)
    other.join(5)
    assert client.load_state() is None


def test_a_minted_redact_key_doesnt_restore_a_pairing_replaced_meanwhile(monkeypatch, tmp_path):
    client, other = _client_racing(monkeypatch, tmp_path, "conduit_push._client_key_repaired", _repair)
    client.save_state({"relay_url": "https://relay", "credential": "old", "installation_id": "phone-A",
                       "redact_content": True})
    sent = []
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append(kwargs["payload"]) or {})
    event = {"event_id": "approval:0123456789abcdef", "type": "approval.needed"}
    client.send_now(event)
    other.join(5)
    saved = client.load_state()
    assert (saved["credential"], saved["installation_id"]) == ("new", "phone-B")
    assert sent[0]["event_id"] != event["event_id"], "this send is still re-keyed"


# --- Relay answers in Hermes' clarify result shape ---------------------------

RESULT_VECTOR = json.loads((ROOT / "tests" / "clarify_result_vector.json").read_text(encoding="utf-8"))


def _relay_answers(args, answers):
    fake = _FakeState([{"status": "answered", "answers": answers, "remaining": []}])
    _install(fake)
    original, release = _blocking_original("never used")
    try:
        return loop.middleware(**_kwargs(original, args)), fake
    finally:
        release.set()


def test_the_local_result_matches_hermes_clarify_result():
    # Each case's result was produced by Hermes' own tools.clarify_tool._result
    # (see the vector's source); the fallback for a Hermes without it must
    # answer byte for byte the same.
    for case in RESULT_VECTOR["cases"]:
        assert loop._local_result(case["normalized"], case["reply"]) == case["result"], case["name"]


def test_relay_answers_are_built_by_hermes_clarify_result_when_it_exists(monkeypatch):
    seen = []

    def hermes_result(normalized, reply):
        seen.append((normalized, reply))
        return "built by hermes"

    monkeypatch.setattr(sys.modules["tools.clarify_tool"], "_result", hermes_result, raising=False)
    result, _ = _relay_answers(_batch_args(), {"q0": "staging", "q1": '["unit", "ui"]'})
    assert result == "built by hermes"
    [(normalized, reply)] = seen
    assert normalized == [
        {"qid": "q0", "question": "Which environment?", "choices_offered": ["staging (Recommended)", "prod"], "multi_select": False},
        {"qid": "q1", "question": "Which tests should run?", "choices_offered": ["unit (Recommended)", "ui"], "multi_select": True},
    ]
    assert reply == {"answers": {"q0": "staging", "q1": '["unit", "ui"]'}, "outcome": "submitted"}


def test_a_relay_answered_batch_has_status_outcome_and_null_absences():
    result, _ = _relay_answers({"questions": [
        {"question": "Which environment?", "choices": ["staging", "prod"]},
        {"question": "Name for the branch?"},
    ]}, {"q0": "staging", "q1": "fix-login"})
    assert json.loads(result) == {"responses": [
        {"question": "Which environment?", "choices_offered": ["staging (Recommended)", "prod"], "status": "answered",
         "user_response": "staging"},
        {"question": "Name for the branch?", "choices_offered": None, "status": "answered",
         "user_response": "fix-login"},
    ], "outcome": "submitted"}


def test_a_typed_multi_select_answer_is_one_item():
    result, _ = _relay_answers(_batch_args(), {"q0": "staging", "q1": "unit, ui"})
    assert json.loads(result)["responses"][1]["user_response"] == ["unit, ui"]


LONG_CHOICE = "Rewrite the importer to stream rows in batches of 500 and keep the old path behind a flag"


def test_a_card_label_cut_from_a_long_choice_answers_with_the_full_choice():
    args = {"questions": [{"question": "How should we fix the import?", "choices": [LONG_CHOICE, "Leave it"]}]}
    _, fake = _relay_answers(args, {"q0": "Leave it"})
    label = fake.enqueued[0]["decision"]["questions"][0]["choices"][0]
    assert label != LONG_CHOICE and len(label) == 80, "the card shows a cut label"
    result, _ = _relay_answers(args, {"q0": label})
    [row] = json.loads(result)["responses"]
    assert row["user_response"] == LONG_CHOICE
    assert row["user_response"] == row["choices_offered"][0][: -len(" (Recommended)")], (
        row["user_response"], row["choices_offered"])


def test_a_cut_label_maps_back_on_the_relay_s_utf16_cut_and_in_multi_select():
    emoji_choice = "🚀" * 50 + " launch"  # the relay cuts 80 UTF-16 units: 40 rockets
    args = {"questions": [{"question": "Which?", "choices": [emoji_choice, LONG_CHOICE, "Leave it"],
                           "multi_select": True}]}
    answer = json.dumps(["🚀" * 40, LONG_CHOICE[:80], "Leave it"], ensure_ascii=False)
    result, _ = _relay_answers(args, {"q0": answer})
    assert json.loads(result)["responses"][0]["user_response"] == [emoji_choice, LONG_CHOICE, "Leave it"]


def test_an_ambiguous_or_unknown_label_is_kept_as_typed():
    twin = LONG_CHOICE + " (and log it)"
    args = {"questions": [{"question": "How?", "choices": [LONG_CHOICE, twin]}]}
    result, _ = _relay_answers(args, {"q0": LONG_CHOICE[:80]})
    assert json.loads(result)["responses"][0]["user_response"] == LONG_CHOICE[:80]
    result, _ = _relay_answers(args, {"q0": "Something else"})
    assert json.loads(result)["responses"][0]["user_response"] == "Something else"


def test_a_legacy_scalar_answer_maps_a_cut_label_back_too():
    fake = _FakeState([{"status": "answered", "answer": LONG_CHOICE[:80]}])
    _install(fake)
    original, release = _blocking_original()
    try:
        result = loop.middleware(**_kwargs(original, {"question": "How?", "choices": [LONG_CHOICE, "Leave it"]}))
    finally:
        release.set()
    assert json.loads(result)["user_response"] == LONG_CHOICE


def test_a_call_answer_wins_and_formats_like_a_device_answer(monkeypatch):
    # Answered on a call from Hermes with no chat open (the Watch): the
    # batch's answers come from the calls store, and the parked decision is
    # released as after a native answer.
    fake = _FakeState([{"status": "pending"}] * 5)
    _install(fake)
    noted = []
    taken = iter([None, {"q0": "staging", "q1": json.dumps(["unit", "ui"])}])
    monkeypatch.setattr(loop.calls, "note_waiting", lambda *args, **kwargs: noted.append((args, kwargs)) or True)
    monkeypatch.setattr(loop.calls, "taken_answers", lambda request_id: next(taken, None))
    monkeypatch.setattr(loop.calls, "has_call_answers", lambda request_id: True)
    original, release = _blocking_original("never used")
    try:
        result = loop.middleware(**_kwargs(original, _batch_args()))
    finally:
        release.set()
    parsed = json.loads(result)
    assert [row["user_response"] for row in parsed["responses"]] == ["staging", ["unit", "ui"]]
    request_id = fake.enqueued[0]["decision"]["request_id"]
    (args, kwargs), = noted
    assert args == ("sess-1", "question") and kwargs["request_id"] == request_id
    # The card joins the wait only once the relay holds the decision.
    assert "decision" not in kwargs
    assert [entry["question"] for entry in kwargs["questions"]] == ["Which environment?", "Which tests should run?"]
    deadline = time.monotonic() + 2
    while request_id not in fake.cancelled_ids and time.monotonic() < deadline:
        time.sleep(0.01)
    assert fake.cancelled_ids == [request_id]


def test_a_question_left_blank_on_a_call_comes_back_skipped():
    # "Skip" on a call leaves a question blank (calls_store.is_skip):
    # Hermes reads it as skipped, as a field left empty on the card.
    batch = [{"qid": "q0", "question": "Leaving from?", "choices": [], "multi_select": False},
             {"qid": "q1", "question": "Your kind of escape?", "choices": ["Beach", "City"], "multi_select": False}]
    result = json.loads(loop._call_answer_result(batch, True, {"q0": "Toronto", "q1": ""}))
    assert [(row["status"], row["user_response"]) for row in result["responses"]] == [
        ("answered", "Toronto"), ("skipped", None)]


def test_a_calls_pick_of_a_choice_longer_than_the_store_keeps_answers_with_the_full_choice():
    long_choice = "Deploy to staging and " + "run every integration suite " * 12
    offered = [long_choice, "prod"]
    assert loop._full_choice(long_choice[:200], offered) == long_choice
    assert loop._full_choice("Deploy", offered) == "Deploy", "a short prefix names no choice"


def test_a_written_answer_still_answers_once_polling_stopped(monkeypatch):
    # No card was shown (or the relay is gone), so the loop stopped polling;
    # the user's answer passed on from the Bot Chat to a workstream
    # (calls_store.answer_in_writing) still answers the question.
    fake = _FakeState([{"status": "pending", "deliverable": False}])
    _install(fake)
    taken = iter([None, None, {"q0": "Shelly"}])
    monkeypatch.setattr(loop.calls, "taken_answers", lambda request_id: next(taken, None))
    monkeypatch.setattr(loop, "POLL_INTERVAL_SECONDS", 0.01)
    original, release = _blocking_original("never used")
    try:
        result = loop.middleware(**_kwargs(original, {"questions": [
            {"qid": "q0", "question": "Which source?", "choices": ["Netatmo", "Shelly"]}]}))
    finally:
        release.set()
    assert [row["user_response"] for row in json.loads(result)["responses"]] == ["Shelly"]


# --- A host that could not show the question ---------------------------------
# Hermes answers a clarify it could not deliver at once, with outcome
# "undelivered" (a Bot Chat's automation turn with nobody looking). That is no
# answer: the card on the device is then the only way to ask, so the loop keeps
# waiting for it.

UNDELIVERED_NOTICE = "[clarify prompt could not be delivered: destination refused]"


def _undelivered_result(args):
    entries = args.get("questions") or [{"question": args.get("question"), "choices": args.get("choices")}]
    return json.dumps({
        "responses": [{"question": entry["question"], "choices_offered": entry.get("choices"), "status": "unanswered",
                       "user_response": None} for entry in entries],
        "outcome": "undelivered",
        "notice": UNDELIVERED_NOTICE,
    })


def _undelivered_original(returned=None):
    """Hermes' own clarify, refused by the host at once."""

    def original(args):
        if returned is not None:
            returned.set()
        return _undelivered_result(args)

    return original


def _wait_for_release(fake, seconds=5):
    deadline = time.monotonic() + seconds
    while not fake.cancelled_ids and time.monotonic() < deadline:
        time.sleep(0.01)
    return fake.cancelled_ids


def test_an_undelivered_original_waits_for_the_device_answer():
    fake = _FakeState([{"status": "pending"}, {"status": "pending"},
                       {"status": "answered", "answers": {"q0": "staging", "q1": '["unit"]'}, "remaining": []}])
    _install(fake)
    result = loop.middleware(**_kwargs(_undelivered_original(), _batch_args()))
    parsed = json.loads(result)
    assert parsed["outcome"] == "submitted"
    assert [row["user_response"] for row in parsed["responses"]] == ["staging", ["unit"]]
    assert len(fake.poll_ids) == 3
    assert fake.cancelled_ids == [], "the device answered: nothing to release"


def test_an_undelivered_scalar_original_waits_for_the_device_answer():
    fake = _FakeState([{"status": "pending"}, {"status": "answered", "answer": "Blue"}])
    _install(fake)
    result = loop.middleware(**_kwargs(_undelivered_original(), {"question": "Q?", "choices": ["Red", "Blue"]}))
    assert json.loads(result)["user_response"] == "Blue"


def test_an_unanswered_card_after_an_undelivered_original_times_out(monkeypatch):
    fake = _FakeState([])  # pending forever
    _install(fake)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 0.3)
    started = time.monotonic()
    result = loop.middleware(**_kwargs(_undelivered_original(), _batch_args()))
    assert time.monotonic() - started < 5
    parsed = json.loads(result)
    assert parsed["outcome"] == "timed_out"
    assert "not answered within" in parsed["notice"]
    assert "Conduit device" in parsed["notice"]
    assert [(row["status"], row["user_response"]) for row in parsed["responses"]] == [
        ("unanswered", None), ("unanswered", None)]
    assert [row["question"] for row in parsed["responses"]] == ["Which environment?", "Which tests should run?"]
    assert len(fake.poll_ids) >= 2
    assert _wait_for_release(fake) == [fake.enqueued[0]["decision"]["request_id"]]


def test_an_unattended_wait_keeps_its_backoff_once_the_original_returned(monkeypatch):
    # The original came back undelivered, so it has returned: its done
    # signal must not cut the unattended wait's sleeps short, or a 30 min
    # wait would poll the relay every step instead of on its backoff
    # (notifier#970 review).
    fake = _FakeState([])  # pending forever
    _install(fake)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 1.2)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.5)
    monkeypatch.setattr(loop, "CALL_ANSWER_POLL_SECONDS", 0.05)
    result = loop.middleware(**_kwargs(_undelivered_original(), _batch_args()))
    assert json.loads(result)["outcome"] == "timed_out"
    # About one poll per 0.5 s sleep, not one per 0.05 s step.
    assert 2 <= len(fake.poll_ids) <= 6


def test_the_timed_out_batch_is_built_by_hermes_clarify_result_when_it_exists(monkeypatch):
    seen = []
    monkeypatch.setattr(sys.modules["tools.clarify_tool"], "_result",
                        lambda normalized, reply: seen.append(reply) or "built by hermes", raising=False)
    fake = _FakeState([])
    _install(fake)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 0.2)
    assert loop.middleware(**_kwargs(_undelivered_original(), _batch_args())) == "built by hermes"
    [reply] = seen
    assert reply["answers"] == {} and reply["outcome"] == "timed_out"
    assert "not answered within" in reply["notice"]


def test_an_unanswered_scalar_card_after_an_undelivered_original_returns_the_original(monkeypatch):
    fake = _FakeState([])
    _install(fake)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 0.2)
    args = {"question": "Q?", "choices": ["Red", "Blue"]}
    result = loop.middleware(**_kwargs(_undelivered_original(), args))
    assert result == _undelivered_result(args)
    assert len(fake.poll_ids) >= 2
    assert _wait_for_release(fake)


def test_an_undelivered_original_with_no_card_shown_returns_the_original():
    fake = _FakeState([{"status": "pending", "deliverable": False}, {"status": "answered", "answer": "late"}])
    _install(fake)
    returned = threading.Event()
    result = loop.middleware(**_kwargs(_undelivered_original(returned), _batch_args()))
    assert json.loads(result)["outcome"] == "undelivered"
    assert json.loads(result)["notice"] == UNDELIVERED_NOTICE
    assert len(fake.poll_ids) == 1
    assert _wait_for_release(fake)


def test_an_undelivered_original_waits_no_longer_than_the_unattended_cap(monkeypatch):
    fake = _FakeState([])
    _install(fake)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 60.0)
    monkeypatch.setattr(loop, "MAX_UNATTENDED_WAIT_SECONDS", 0.3)
    started = time.monotonic()
    result = loop.middleware(**_kwargs(_undelivered_original(), _batch_args()))
    assert time.monotonic() - started < 10, "the cap, not the 60 s budget, ends the wait"
    assert json.loads(result)["outcome"] == "timed_out"
    assert _wait_for_release(fake)


def test_the_unattended_cap_is_thirty_minutes():
    assert loop.MAX_UNATTENDED_WAIT_SECONDS == 30 * 60


@pytest.mark.parametrize("module", ["tools.context", "tools.interrupt"])  # Hermes 0.23.6 on, and before
def test_an_interrupt_ends_the_wait_after_an_undelivered_original(monkeypatch, module):
    fake = _FakeState([])
    _install(fake)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 60.0)
    interrupted = threading.Event()
    monkeypatch.delitem(sys.modules, "tools.context", raising=False)
    monkeypatch.delitem(sys.modules, "tools.interrupt", raising=False)
    monkeypatch.setitem(sys.modules, module, types.SimpleNamespace(is_interrupted=interrupted.is_set))
    threading.Timer(0.2, interrupted.set).start()
    started = time.monotonic()
    result = loop.middleware(**_kwargs(_undelivered_original(), _batch_args()))
    assert 0.1 <= time.monotonic() - started < 5, "it waited for the device until the interrupt"
    assert json.loads(result)["outcome"] == "undelivered"
    assert _wait_for_release(fake)


def test_a_hermes_without_interrupts_still_waits_for_the_device(monkeypatch):
    fake = _FakeState([{"status": "pending"}, {"status": "answered", "answer": "Blue"}])
    _install(fake)
    monkeypatch.delitem(sys.modules, "tools.context", raising=False)
    monkeypatch.delitem(sys.modules, "tools.interrupt", raising=False)
    result = loop.middleware(**_kwargs(_undelivered_original(), {"question": "Q?", "choices": ["Red", "Blue"]}))
    assert json.loads(result)["user_response"] == "Blue"


def test_an_original_that_ended_any_other_way_still_wins_at_once():
    for outcome in ("submitted", "cancelled", "timed_out"):
        fake = _FakeState([])
        _install(fake)
        native = json.dumps({"responses": [{"question": "Which environment?", "choices_offered": ["staging", "prod"],
                                            "status": "unanswered", "user_response": None}],
                             "outcome": outcome, "notice": "[closed]"})
        result = loop.middleware(**_kwargs(lambda args, native=native: native, _batch_args()))
        assert result == native, outcome
        assert _wait_for_release(fake), outcome


def test_a_call_answer_wins_while_waiting_after_an_undelivered_original(monkeypatch):
    fake = _FakeState([])
    _install(fake)
    returned = threading.Event()
    polls_after = []

    def taken_answers(request_id):
        if not returned.is_set():
            return None
        polls_after.append(request_id)
        return {"q0": "prod", "q1": json.dumps(["ui"])} if len(polls_after) >= 2 else None

    monkeypatch.setattr(loop.calls, "taken_answers", taken_answers)
    monkeypatch.setattr(loop.calls, "has_call_answers", lambda request_id: False)
    result = loop.middleware(**_kwargs(_undelivered_original(returned), _batch_args()))
    parsed = json.loads(result)
    assert parsed["outcome"] == "submitted"
    assert [row["user_response"] for row in parsed["responses"]] == ["prod", ["ui"]]
    assert _wait_for_release(fake)


def test_an_undelivered_original_in_a_group_room_returns_at_once(monkeypatch):
    # Hermes declines questions in hosted rooms: the owner's card is no way
    # to ask the room, so the card goes at once, as before.
    fake = _FakeState([])  # pending forever
    _install(fake)
    monkeypatch.setattr(loop.room_rules, "in_a_room", lambda session_id, home=None: True)
    args = _batch_args()
    started = time.monotonic()
    result = loop.middleware(**_kwargs(_undelivered_original(), args))
    assert time.monotonic() - started < 5
    assert result == _undelivered_result(args)
    assert _wait_for_release(fake)


def test_an_undelivered_original_whose_room_cant_be_told_yet_returns_at_once(monkeypatch):
    fake = _FakeState([])
    _install(fake)

    def unknown(session_id, home=None):
        raise loop.room_rules.RoomStoreError("not titled yet")

    monkeypatch.setattr(loop.room_rules, "in_a_room", unknown)
    result = loop.middleware(**_kwargs(_undelivered_original(), _batch_args()))
    assert json.loads(result)["outcome"] == "undelivered"
    assert _wait_for_release(fake)


def test_an_undelivered_original_in_a_peers_forwarded_chat_returns_at_once(monkeypatch, tmp_path):
    import sqlite3
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT)")
        conn.execute("INSERT INTO sessions VALUES ('sess-1', 'a2a', '')")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(loop.room_rules, "in_a_room", lambda session_id, home=None: False)
    assert loop._session_source("sess-1") == "a2a"
    fake = _FakeState([])
    _install(fake)
    result = loop.middleware(**_kwargs(_undelivered_original(), _batch_args()))
    assert json.loads(result)["outcome"] == "undelivered"
    assert _wait_for_release(fake)


def test_a_bot_chat_session_in_the_store_still_waits_for_the_card(monkeypatch, tmp_path):
    import sqlite3
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT)")
        conn.execute("INSERT INTO sessions VALUES ('sess-1', 'cron', '')")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(loop.room_rules, "in_a_room", lambda session_id, home=None: False)
    fake = _FakeState([{"status": "pending"}, {"status": "answered", "answers": {"q0": "prod", "q1": '["ui"]'},
                                               "remaining": []}])
    _install(fake)
    result = loop.middleware(**_kwargs(_undelivered_original(), _batch_args()))
    assert [row["user_response"] for row in json.loads(result)["responses"]] == ["prod", ["ui"]]


def test_a_half_answered_card_that_times_out_keeps_the_locked_answers(monkeypatch):
    fake = _FakeState([{"status": "pending", "remaining": ["q1"], "answers": {"q0": "staging"}}] * 1000)
    _install(fake)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 0.3)
    parsed = json.loads(loop.middleware(**_kwargs(_undelivered_original(), _batch_args())))
    assert parsed["outcome"] == "timed_out"
    assert [(row["status"], row["user_response"]) for row in parsed["responses"]] == [
        ("answered", "staging"), ("unanswered", None)]


def test_an_answer_locked_on_a_device_that_leaves_the_poll_still_counts(monkeypatch):
    # hermes-conduit#2758: the device that answered q0 errors or pauses on a
    # later poll, and the other device reports no answers yet.
    fake = _FakeState([{"status": "pending", "remaining": ["q1"], "answers": {"q0": "staging"}}]
                      + [{"status": "pending", "remaining": ["q0", "q1"], "answers": {}}] * 1000)
    _install(fake)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 0.3)
    parsed = json.loads(loop.middleware(**_kwargs(_undelivered_original(), _batch_args())))
    assert parsed["outcome"] == "timed_out"
    assert [(row["status"], row["user_response"]) for row in parsed["responses"]] == [
        ("answered", "staging"), ("unanswered", None)]


def test_an_answer_locked_during_the_last_sleep_of_the_unattended_wait_still_counts(monkeypatch):
    # The card is pending at every poll the deadline allows, then the answer
    # arrives in the last backoff sleep: the one more poll at the deadline
    # reads it. The first poll waits for Hermes' undelivered result, and the
    # first sleep is short, so the wait is unattended before the deadline.
    fake = _FakeState([{"status": "pending"}, {"status": "pending"},
                       {"status": "answered", "answers": {"q0": "prod", "q1": '["ui"]'}, "remaining": []}])
    _install(fake)
    returned = threading.Event()
    polled = fake.poll_decision

    def poll_after_original(request_id):
        if not fake.poll_ids:
            returned.wait(5)
            time.sleep(0.02)
        return polled(request_id)

    loop.client.poll_decision = poll_after_original
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 1.0)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.05 if polls == 1 else 1.5)
    parsed = json.loads(loop.middleware(**_kwargs(_undelivered_original(returned), _batch_args())))
    assert parsed["outcome"] == "submitted"
    assert [row["user_response"] for row in parsed["responses"]] == ["prod", ["ui"]]


def test_a_real_ordinary_chat_session_keeps_the_card_waiting(monkeypatch, tmp_path):
    import sqlite3
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT)")
        conn.execute("INSERT INTO sessions VALUES ('sess-1', 'cron', 'Daily digest')")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: str(tmp_path), raising=False)
    assert loop._card_asks_instead("sess-1")


def _first_poll_after_original(fake, returned):
    polled = fake.poll_decision

    def poll(request_id):
        if not fake.poll_ids:
            returned.wait(5)
            time.sleep(0.02)
        return polled(request_id)

    loop.client.poll_decision = poll


def test_a_scalar_answer_locked_during_the_last_sleep_still_counts(monkeypatch):
    fake = _FakeState([{"status": "pending"}, {"status": "pending"}, {"status": "answered", "answer": "Blue"}])
    _install(fake)
    returned = threading.Event()
    _first_poll_after_original(fake, returned)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 1.0)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.05 if polls == 1 else 1.5)
    result = loop.middleware(**_kwargs(_undelivered_original(returned), {"question": "Q?", "choices": ["Red", "Blue"]}))
    assert json.loads(result)["user_response"] == "Blue"


def test_a_last_look_that_finds_no_card_still_ends_as_timed_out(monkeypatch):
    # The one more poll at the deadline sees the card gone undeliverable: the
    # wait had run out already, so a batch still gets timed_out with what it
    # locked, not the undelivered original.
    fake = _FakeState([{"status": "pending", "remaining": ["q1"], "answers": {"q0": "staging"}},
                       {"status": "pending", "remaining": ["q1"], "answers": {"q0": "staging"}},
                       {"status": "pending", "deliverable": False}])
    _install(fake)
    returned = threading.Event()
    _first_poll_after_original(fake, returned)
    monkeypatch.setattr(loop, "_clarify_poll_budget", lambda: 1.0)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.05 if polls == 1 else 1.5)
    parsed = json.loads(loop.middleware(**_kwargs(_undelivered_original(returned), _batch_args())))
    assert parsed["outcome"] == "timed_out"
    assert [row["user_response"] for row in parsed["responses"]] == ["staging", None]


def test_a_sessions_source_is_read_once(monkeypatch, tmp_path):
    # Notifier issue 983: the asked note asks before every model call. Hermes
    # never changes a session's source, so what was found is kept; a session
    # not there yet is read again.
    import sqlite3
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT)")
        conn.execute("INSERT INTO sessions VALUES ('sess-1', 'a2a', '')")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: str(tmp_path), raising=False)
    assert loop._session_source("sess-1") == "a2a" and loop._session_source("sess-2") == ""
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE sessions SET source = 'cli'")
        conn.execute("INSERT INTO sessions VALUES ('sess-2', 'a2a', '')")
    assert loop._session_source("sess-1") == "a2a", "kept"
    assert loop._session_source("sess-2") == "a2a", "one not found is read again"


# A message the user writes over an open question (issue 3105)

class _Agent:
    def __init__(self, steers=()):
        self._pending_steer_parts = [(None, text) for text in steers]
        self._pending_steer = "\n".join(steers) or None

    def steer(self, text):
        self._pending_steer_parts.append((None, text))
        self._pending_steer = "\n".join(part for _, part in self._pending_steer_parts)


def _app_gateway(monkeypatch, record, busy_mode="steer"):
    """Hermes' app gateway as the loop reads it: the chat's record on this
    thread, the sessions it's listed under, and server_requests.cancel,
    which here lets Hermes' own prompt return as the real one does."""
    cancelled = []
    released = threading.Event()
    server = types.ModuleType("tui_gateway.server")
    server._sessions = {"sid-1": record}
    server._load_busy_input_mode = lambda: busy_mode
    requests = types.ModuleType("tui_gateway.server_requests")

    def cancel(sid, reason="interrupted", *, method=None):
        cancelled.append((sid, reason, method))
        released.set()
        return 1

    requests.cancel = cancel
    monkeypatch.setitem(sys.modules, "tui_gateway.server", server)
    monkeypatch.setitem(sys.modules, "tui_gateway.server_requests", requests)
    monkeypatch.setattr(loop.turn_surface, "current_session", lambda: record)

    def original(args):
        released.wait(5)
        return json.dumps({"responses": [], "outcome": "cancelled"})

    return original, cancelled


def test_a_message_written_over_a_question_withdraws_it(monkeypatch):
    fake = _FakeState([])
    _install(fake)
    monkeypatch.setattr(loop, "CALL_ANSWER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 30.0)
    agent = _Agent()
    record = {"agent": agent}
    original, cancelled = _app_gateway(monkeypatch, record)
    threading.Timer(0.2, agent.steer, args=("Actually, let's do something else",)).start()

    started = time.monotonic()
    result = json.loads(loop.middleware(**_kwargs(original, _batch_args())))
    assert time.monotonic() - started < 5
    assert result["outcome"] == "cancelled"
    assert result["notice"] == loop.SUPERSEDED_NOTICE
    assert [row["status"] for row in result["responses"]] == ["unanswered", "unanswered"]
    # Hermes' own card goes for every client, and the phone's card with it.
    assert cancelled == [("sid-1", "superseded", "clarify")]
    deadline = time.monotonic() + 2
    while not fake.cancelled_ids and time.monotonic() < deadline:
        time.sleep(0.01)
    assert fake.cancelled_ids == [fake.enqueued[0]["decision"]["request_id"]]


def test_a_steer_waiting_before_the_question_doesnt_withdraw_it(monkeypatch):
    fake = _FakeState([{"status": "pending"}, {"status": "answered", "answers": {"q1": "staging", "q2": ["unit"]}}])
    _install(fake)
    record = {"agent": _Agent(["sent during an earlier tool"])}
    original, cancelled = _app_gateway(monkeypatch, record)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.01)

    result = json.loads(loop.middleware(**_kwargs(original, _batch_args())))
    assert result["outcome"] == "submitted"
    # The phone's answer won: Hermes' own card is withdrawn as answered elsewhere.
    assert cancelled == [("sid-1", "resolved", "clarify")]


def test_a_queued_message_withdraws_it_only_under_the_queue_busy_mode(monkeypatch):
    fake = _FakeState([])
    _install(fake)
    monkeypatch.setattr(loop, "CALL_ANSWER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 30.0)
    record = {"agent": _Agent()}
    original, cancelled = _app_gateway(monkeypatch, record, busy_mode="queue")
    threading.Timer(0.2, lambda: record.__setitem__("queued_prompt", {"text": "next"})).start()

    result = json.loads(loop.middleware(**_kwargs(original, _batch_args())))
    assert result["notice"] == loop.SUPERSEDED_QUEUED_NOTICE
    assert cancelled == [("sid-1", "superseded", "clarify")]

    # Under steer, a message the user queued themselves runs after the turn.
    writes = loop._UserWrites()
    monkeypatch.setattr(sys.modules["tui_gateway.server"], "_load_busy_input_mode", lambda: "steer")
    record["queued_prompts"] = [{"text": "after"}]
    assert writes.wrote() == ""

    # A plugin's hidden send (a workstream's wake, Pulse) isn't the user writing.
    monkeypatch.setattr(sys.modules["tui_gateway.server"], "_load_busy_input_mode", lambda: "queue")
    writes = loop._UserWrites()
    record["queued_prompts"].append({"text": "wake", "_queued_display_kind": "hidden"})
    assert writes.wrote() == ""


def test_a_chat_without_an_app_gateway_record_is_never_written_in(monkeypatch):
    monkeypatch.setattr(loop.turn_surface, "current_session", lambda: None)
    assert loop._UserWrites().wrote() == ""


def test_a_relay_answer_cancels_the_messaging_gateways_own_question(monkeypatch):
    fake = _FakeState([{"status": "pending"}, {"status": "answered", "answer": "Red"}])
    _install(fake)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.01)
    monkeypatch.setattr(loop.turn_surface, "current_session", lambda: None)
    gateway = types.ModuleType("tools.clarify_gateway")
    gateway.CANCELLED = "\x00cancelled"
    gateway._entries = {"old": types.SimpleNamespace(question="Which color?")}
    resolved = []
    gateway.get_pending = lambda clarify_id: gateway._entries.get(clarify_id)
    gateway.resolve_gateway_clarify = lambda clarify_id, response: resolved.append((clarify_id, response)) or True
    monkeypatch.setitem(sys.modules, "tools.clarify_gateway", gateway)
    release = threading.Event()

    def original(args):
        # The gateway registers its question as the original runs.
        gateway._entries["new"] = types.SimpleNamespace(question="Which color?")
        gateway._entries["other"] = types.SimpleNamespace(question="Something else?")
        release.wait(5)
        return "never used"

    result = loop.middleware(**_kwargs(original, {"question": "Which color?", "choices": ["Red", "Blue"]}))
    release.set()
    assert json.loads(result)["user_response"] == "Red"
    # Only the question this call registered: one open before it is another's.
    assert resolved == [("new", "\x00cancelled")]


def test_two_new_questions_with_the_same_wording_are_left_alone(monkeypatch):
    """Two chats asking the same thing at once: which card is this call's
    can't be told, so neither is cancelled."""
    gateway = types.ModuleType("tools.clarify_gateway")
    gateway.CANCELLED = "\x00cancelled"
    gateway._entries = {"a": types.SimpleNamespace(question="Which color?"),
                        "b": types.SimpleNamespace(question="Which color?"),
                        "c": types.SimpleNamespace(question="Which size?")}
    resolved = []
    gateway.get_pending = lambda clarify_id: gateway._entries.get(clarify_id)
    gateway.resolve_gateway_clarify = lambda clarify_id, response: resolved.append(clarify_id) or True
    monkeypatch.setitem(sys.modules, "tools.clarify_gateway", gateway)
    batch = [{"question": "Which color?"}, {"question": "Which size?"}]
    loop._close_hermes_prompt(None, frozenset(), batch, loop.RESOLVED)
    assert resolved == ["c"]


def test_approval_clarify_gateway_is_resolved_before_legacy_tools_shim(monkeypatch):
    # Hermes 1.0+ moved tools.clarify_gateway to approval.clarify_gateway; active prompts
    # must be seen and cancelled when the legacy shim is unloaded, AND preferred when both exist.
    fake = _FakeState([{"status": "pending"}, {"status": "answered", "answer": "Blue"}])
    _install(fake)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 0.01)
    monkeypatch.setattr(loop.turn_surface, "current_session", lambda: None)
    monkeypatch.delitem(sys.modules, "tools.clarify_gateway", raising=False)
    approval_pkg = types.ModuleType("approval")
    approval_pkg.__path__ = []
    gateway = types.ModuleType("approval.clarify_gateway")
    gateway.CANCELLED = "\x00cancelled"
    gateway._entries = {"old": types.SimpleNamespace(question="Which color?")}
    resolved = []
    gateway.get_pending = lambda clarify_id: gateway._entries.get(clarify_id)
    gateway.resolve_gateway_clarify = lambda clarify_id, response: resolved.append((clarify_id, response)) or True
    gateway.get_clarify_timeout = lambda: 120
    approval_pkg.clarify_gateway = gateway
    monkeypatch.setitem(sys.modules, "approval", approval_pkg)
    monkeypatch.setitem(sys.modules, "approval.clarify_gateway", gateway)

    assert loop._clarify_poll_budget() == 150.0
    release = threading.Event()

    def original(args):
        gateway._entries["new"] = types.SimpleNamespace(question="Which color?")
        release.wait(5)
        return "never used"

    result = loop.middleware(**_kwargs(original, {"question": "Which color?", "choices": ["Red", "Blue"]}))
    release.set()
    assert json.loads(result)["user_response"] == "Blue"
    assert resolved == [("new", "\x00cancelled")]

    # When BOTH approval.clarify_gateway and legacy tools.clarify_gateway are loaded,
    # approval.clarify_gateway takes precedence for prompts, cancellation, and timeout.
    legacy = types.ModuleType("tools.clarify_gateway")
    legacy.CANCELLED = "\x00cancelled"
    legacy._entries = {"legacy-id": types.SimpleNamespace(question="Which color?")}
    legacy_resolved = []
    legacy.get_pending = lambda clarify_id: legacy._entries.get(clarify_id)
    legacy.resolve_gateway_clarify = lambda clarify_id, response: legacy_resolved.append(clarify_id) or True
    legacy.get_clarify_timeout = lambda: 999
    monkeypatch.setitem(sys.modules, "tools.clarify_gateway", legacy)

    assert loop._clarify_poll_budget() == 150.0
    assert "new" in loop._gateway_prompt_ids() and "legacy-id" not in loop._gateway_prompt_ids()
    resolved.clear()
    loop._close_hermes_prompt(None, frozenset({"old"}), [{"question": "Which color?"}], loop.RESOLVED)
    assert resolved == [("new", "\x00cancelled")]
    assert legacy_resolved == []
