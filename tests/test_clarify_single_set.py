"""One clarify yields exactly ONE visible set of questions, with the
recommended choice marked wherever the question is shown.

A single clarify tool call surfaces on two answerable surfaces: Hermes' own
native prompt (desktop/CLI, decorated by tools.clarify_tool.mark_recommended)
and the plugin-mirrored input.needed card on the phone. The regressions this
guards:

* the pre-tool hook pushing a SECOND input.needed beside the middleware's
  (double notification) -- it must stay silent while _clarify_loop_active;
* the mirrored payload dropping the "(Recommended)" hint the native set shows
  (fixed in events.py: the payload builder decorates, never the raw list);
* a native answer during a poll backoff sleep leaving the answered card on
  the Needs-you list for a Conduit on screen to draw a second time
  (notifier#965) -- the wait must drop as soon as the original returns;
* an answer on either surface releasing the other so it never redraws.

Run (alongside the plugin's other tests)::

    cd ~/.hermes/plugins/conduit_push && python3 -m pytest tests/test_clarify_single_set.py -q

Full clarify surface::

    python3 -m pytest tests/test_clarify_loop.py tests/test_clarify_single_set.py \
        tests/test_events.py tests/test_chat_on_screen.py tests/test_turn_end_pushes.py \
        tests/test_clarify_relay_e2e.py -q

UI-level automation of the phone card is not part of this suite: the phone
surfaces are exercised at the payload level (what the relay renders) plus the
existing relay end-to-end tests; the visible-set assertions here cover
everything the plugin controls.
"""
import json
import os
import importlib.util
import pathlib
import sys
import threading
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

# The plugin package, before anything imports it (same preamble as the
# other test modules, whichever one pytest collects first).
if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "tools.clarify_tool" not in sys.modules:
    _tools = sys.modules.setdefault("tools", types.ModuleType("tools"))
    _tools.__path__ = getattr(_tools, "__path__", [])
    _clarify_tool = types.ModuleType("tools.clarify_tool")

    def _strip_recommended(text):
        stripped = str(text).strip()
        suffix = "(Recommended)"
        if stripped.casefold().endswith(suffix.casefold()):
            return stripped[: -len(suffix)].strip()
        return stripped

    _clarify_tool.strip_recommended = _strip_recommended
    sys.modules["tools.clarify_tool"] = _clarify_tool
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg

sys.path.insert(0, str(ROOT / "tests"))

import test_clarify_loop as harness  # noqa: E402 — the middleware harness (loop, _FakeState, _install, _kwargs)
import test_turn_end_pushes as turn_ends  # noqa: E402 — the plugin as that file loads it, with its fixtures

plugin = turn_ends.plugin
loop = harness.loop

RECOMMENDED = "(Recommended)"


def _batch_args():
    """A three-question clarify invocation in the current wire shape."""
    return {
        "questions": [
            {"question": "Which environment?", "choices": ["staging", "prod"]},
            {"question": "Which tests should run?", "choices": ["unit", "ui"], "multi_select": True},
            {"question": "Who reviews?", "choices": ["sam", "the room"]},
        ]
    }


def _marked(labels):
    return bool(labels) and str(labels[0]).strip().casefold().endswith(RECOMMENDED.casefold())


# --- One scalar clarify: one card, one question set, the recommendation shown --


def test_one_scalar_clarify_pushes_exactly_one_card_with_the_recommendation_shown():
    fake = harness._FakeState([{"status": "answered", "answer": "Red"}])
    harness._install(fake)
    original, release = harness._blocking_original("never used")
    try:
        result = loop.middleware(**harness._kwargs(original, {"question": "Which color?", "choices": ["Red", "Blue"]}))
    finally:
        release.set()

    # Exactly one visible set: one event, one clarify decision, one question.
    cards = [e for e in fake.enqueued if e["type"] != "notifications.clear"]
    assert len(cards) == 1, "one clarify call must push exactly one card"
    event = cards[0]
    assert event["type"] == "input.needed"
    decision = event["decision"]
    assert decision["kind"] == "clarify"
    assert "questions" not in decision, "a scalar invocation pushes the scalar card, not a batch"
    assert decision["question"] == "Which color?"

    # The mirrored card marks the recommended choice wherever it is shown,
    # exactly as the native prompt does.
    assert _marked(decision["choices"]), decision["choices"]
    assert decision["choices"][0].replace(RECOMMENDED, "").strip() == "Red"

    # The answer stays clean: the suffix is stripped on the way back.
    parsed = json.loads(result)
    assert parsed["user_response"] == "Red"


def test_the_mirrored_card_is_decorated_by_hermes_own_helper_when_it_has_one(monkeypatch):
    # The native prompt is decorated by tools.clarify_tool.mark_recommended;
    # the card must use that same helper, not the local mirror, so the two
    # can't drift. A helper with its own spelling shows which one ran.
    clarify_tool = sys.modules["tools.clarify_tool"]
    calls = []

    def hermes_mark_recommended(labels):
        calls.append(list(labels))
        return [f"{labels[0]} (recommended)"] + list(labels[1:])

    monkeypatch.setattr(clarify_tool, "mark_recommended", hermes_mark_recommended, raising=False)
    fake = harness._FakeState([{"status": "answered", "answer": "Red (recommended)"}])
    harness._install(fake)
    original, release = harness._blocking_original("never used")
    try:
        result = loop.middleware(**harness._kwargs(original, {"question": "Which color?", "choices": ["Red", "Blue"]}))
    finally:
        release.set()

    assert calls and calls[0] == ["Red", "Blue"], calls
    assert fake.enqueued[0]["decision"]["choices"] == hermes_mark_recommended(["Red", "Blue"])
    assert json.loads(result)["user_response"] == "Red"


def test_the_local_mirror_decorates_like_hermes_when_its_helper_is_missing(monkeypatch):
    clarify_tool = sys.modules["tools.clarify_tool"]
    monkeypatch.delattr(clarify_tool, "mark_recommended", raising=False)
    assert sys.modules["conduit_push.events"].payload_choice_labels(["Red", "Blue"]) == ["Red (Recommended)", "Blue"]
    assert sys.modules["conduit_push.events"].payload_choice_labels(["Red"]) == ["Red"], "nothing to prefer it over"
    assert sys.modules["conduit_push.events"].payload_choice_labels(["Red (Recommended)", "Blue"]) == ["Red (Recommended)", "Blue"]


def test_a_batch_takes_hermes_normalizer_decorated_choices_not_the_raw_ones(monkeypatch):
    # Current Hermes normalizes a batch itself: its entries carry the raw
    # `choices_offered` and the decorated `choices` the native prompt shows.
    # The card takes the decorated ones, so a Hermes that stopped decorating
    # there would show here.
    clarify_tool = sys.modules["tools.clarify_tool"]

    def hermes_normalize(questions):
        return [
            {"qid": f"q{index}", "id": None, "question": q["question"],
             "choices_offered": list(q["choices"]), "choices": [f"{q['choices'][0]} (Recommended)", *q["choices"][1:]],
             "multi_select": bool(q.get("multi_select"))}
            for index, q in enumerate(questions)
        ], None

    monkeypatch.setattr(clarify_tool, "_normalize_questions", hermes_normalize, raising=False)
    events = sys.modules["conduit_push.events"]
    normalized = events.normalize_clarify_questions(_batch_args())
    assert [entry["choices"] for entry in normalized] == [
        ["staging (Recommended)", "prod"], ["unit (Recommended)", "ui"], ["sam (Recommended)", "the room"]]


# --- One multi-question clarify: one card, one batch, every question marked --


def test_one_batch_clarify_pushes_one_card_with_one_full_marked_set():
    fake = harness._FakeState([
        {"status": "pending", "remaining": ["q0", "q1", "q2"], "answers": {}},
        {"status": "answered", "answers": {"q0": "staging", "q1": '["ui"]', "q2": "sam"}, "remaining": []},
    ])
    harness._install(fake)
    original, release = harness._blocking_original("never used")
    try:
        result = loop.middleware(**harness._kwargs(original, _batch_args()))
    finally:
        release.set()

    # Exactly one visible set: one event, one decision, all three questions on
    # it -- never one card per question and never a second event.
    cards = [e for e in fake.enqueued if e["type"] != "notifications.clear"]
    assert len(cards) == 1
    questions = cards[0]["decision"]["questions"]
    assert [q["qid"] for q in questions] == ["q0", "q1", "q2"]
    for question in questions:
        assert _marked(question["choices"]), (question["qid"], question["choices"])
    assert questions[1]["multi_select"] is True

    # Each answer maps back clean, multi-select included.
    parsed = json.loads(result)
    assert [row["user_response"] for row in parsed["responses"]] == ["staging", ["ui"], "sam"]


def test_the_batch_wire_shape_stays_batch_even_for_one_question():
    # One-entry questions[] is batch protocol: one card, questions[] on it.
    fake = harness._FakeState([{"status": "answered", "answers": {"q0": "staging"}, "remaining": []}])
    harness._install(fake)
    original, release = harness._blocking_original("never used")
    try:
        result = loop.middleware(**harness._kwargs(original, {
            "questions": [{"question": "Which environment?", "choices": ["staging", "prod"]}],
        }))
    finally:
        release.set()
    decision = fake.enqueued[0]["decision"]
    assert [q["qid"] for q in decision["questions"]] == ["q0"]
    assert _marked(decision["questions"][0]["choices"])
    assert json.loads(result)["responses"][0]["user_response"] == "staging"


# --- Chat on screen: an answered card never draws twice (notifier#965) --


def test_a_native_answer_drops_the_wait_card_before_a_screen_can_redraw_it(monkeypatch):
    # The original (native prompt) returns during a long poll backoff sleep:
    # the wait card must leave the Needs-you list at once, so a Conduit with
    # the chat on screen cannot draw the answered question a second time.
    fake = harness._FakeState([])
    harness._install(fake)
    monkeypatch.setattr(loop, "_poll_delay", lambda polls: 30.0)
    monkeypatch.setattr(loop, "CALL_ANSWER_POLL_SECONDS", 0.01)
    forgotten = []
    monkeypatch.setattr(loop.calls, "forget_waiting_card", lambda request_id: forgotten.append(request_id))

    def original(args):
        time.sleep(0.1)
        return json.dumps({"question": "Q", "choices_offered": ["A"], "user_response": "A"})

    result = loop.middleware(**harness._kwargs(original, {"question": "Q"}))
    assert json.loads(result)["user_response"] == "A"
    request_id = fake.enqueued[0]["decision"]["request_id"]
    deadline = time.monotonic() + 2
    while not forgotten and time.monotonic() < deadline:
        time.sleep(0.01)
    assert forgotten == [request_id], "the answered card is forgotten the moment the native path resolves"


def test_after_a_native_answer_the_loop_serves_no_further_polls():
    # Once the original returns, the poll loop must release the decision at
    # the top of its next step instead of polling on: a pending poll with the
    # card still open would let an on-screen Conduit answer (or redraw) a
    # question Hermes has already had answered.
    fake = harness._FakeState([{"status": "pending", "remaining": ["q0"], "answers": {}}])
    harness._install(fake)

    def original(args):
        return json.dumps({"responses": [{"question": "native", "user_response": "x"}], "outcome": "submitted"})

    result = loop.middleware(**harness._kwargs(original, _batch_args()))
    assert json.loads(result)["responses"][0]["user_response"] == "x"
    assert len(fake.poll_ids) <= 1, fake.poll_ids
    assert fake.cancelled_ids == [fake.enqueued[0]["decision"]["request_id"]], (
        "the parked decision is released so a late device answer is rejected")


# --- The pre-tool hook never pushes a second card beside the middleware's --


@pytest.fixture
def hook_path(monkeypatch, tmp_path):
    # The pieces of test_turn_end_pushes' `pushed` fixture the pre-tool hook
    # needs, with the plugin's enqueue captured.
    sent = []
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(plugin.calls, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *args, **kwargs: False)
    monkeypatch.setattr(plugin, "_desktop_watched", lambda session_id, started: False)
    monkeypatch.setattr(plugin, "_session_title", lambda session_id: "")
    monkeypatch.setattr(plugin, "_titled", lambda title, session_id: title)
    monkeypatch.setattr(plugin, "_later", lambda delay, work: None)
    monkeypatch.setattr(plugin, "enqueue", sent.append)
    monkeypatch.setattr(plugin, "_room_tool_block", lambda kwargs: None)
    monkeypatch.setattr(plugin, "_work_tool_block", lambda kwargs: None)
    monkeypatch.setattr(plugin, "_screen_block", lambda kwargs: None)
    monkeypatch.setattr(plugin, "_is_child", lambda session_id: False)
    monkeypatch.setattr(plugin.pulse, "pre_tool_call", lambda *args, **kwargs: None)
    return sent


def test_the_pre_tool_hook_is_silent_while_the_clarify_loop_is_active(hook_path, monkeypatch):
    monkeypatch.setattr(plugin, "_clarify_loop_active", True)
    plugin._pre_tool_call(session_id="sess-1", turn_id="t", tool_call_id="c", tool_name="clarify",
                          args={"question": "Which color?", "choices": ["Red", "Blue"]})
    assert hook_path == [], "the middleware pushes the card; a second push here is the duplicate set"


def test_without_the_loop_the_pre_tool_hook_still_pushes_exactly_one_card(hook_path, monkeypatch):
    # Older Hermes without middleware support: the hook is the only pusher.
    monkeypatch.setattr(plugin, "_clarify_loop_active", False)
    plugin._pre_tool_call(session_id="sess-1", turn_id="t", tool_call_id="c", tool_name="clarify",
                          args={"question": "Which color?", "choices": ["Red", "Blue"]})
    assert len(hook_path) == 1
    assert hook_path[0]["type"] == "input.needed"
