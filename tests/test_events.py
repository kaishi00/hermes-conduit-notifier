import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from events import REDACTED_APPROVAL_TEXT, REDACTED_QUESTION_TEXT, approval_decision, clarify_decision, clarification_text, event_id, is_silent_response, normalize_clarify_questions, push_event, redact_event, sanitize_call, sanitize_decision, sanitize_room, slot_token


def test_event_identifiers_are_stable_for_replayed_hooks():
    assert event_id("response", "turn-1", "session-1") == event_id("response", "turn-1", "session-1")
    assert event_id("response", "turn-1", "session-1") != event_id("response", "turn-2", "session-1")


def test_push_event_has_bounded_preview_and_session_context():
    event = push_event(
        "response.ready",
        identifier="response:12345678",
        session_id="session-1",
        profile="Furina",
        body="x" * 1200,
    )
    assert event["session_id"] == "session-1"
    assert event["profile"] == "Furina"
    # A reply says more, for the expanded notification (hermes-conduit issue 3607).
    assert len(event["body"]) == 1000
    failed = push_event("turn.failed", identifier="failed:12345678", session_id="session-1", body="x" * 1200)
    assert len(failed["body"]) == 500


def test_clarification_text_accepts_single_and_multiple_question_shapes():
    assert clarification_text({"question": "Choose one"}) == "Choose one"
    assert clarification_text({"questions": [{"question": "First question"}]}) == "First question"


def test_silent_response_matches_only_the_exact_sentinel():
    assert is_silent_response("[Silent]")
    assert is_silent_response("  [silent]\n")
    assert not is_silent_response("Response: [Silent]")
    assert not is_silent_response("")
    assert not is_silent_response(None)


def test_silent_response_follows_hermes_rule_when_it_has_one(monkeypatch):
    """Issue 2700: a reply Hermes reads as silence ("*[SILENT]*", NO_REPLY)
    sends no push, and a marker that closes a reply leaves the push's body."""
    import types

    import events

    filters = types.ModuleType("gateway.response_filters")
    markers = {"[SILENT]", "NO_REPLY"}
    filters.is_intentional_silence_response = lambda text: text.strip().strip("*.").upper() in markers
    filters.strip_trailing_silence_marker = (
        lambda text: text.rstrip().rpartition("\n")[0].rstrip()
        if filters.is_intentional_silence_response(text.rstrip().rpartition("\n")[2]) else text)
    gateway = types.ModuleType("gateway")
    gateway.response_filters = filters
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.response_filters", filters)

    assert is_silent_response("*[SILENT]*")
    assert is_silent_response("NO_REPLY")
    assert not is_silent_response("[SILENT] is what I say when nothing changed.")
    assert events.without_closing_silence_marker("Done.\n\n[SILENT]") == "Done."
    assert events.without_closing_silence_marker("Done.") == "Done."

    filters.is_intentional_silence_response = lambda text: 1 / 0
    assert is_silent_response("[silent]"), "a Hermes failure falls back to the exact sentinel"
    assert not is_silent_response("NO_REPLY")


def test_a_hermes_module_that_fails_to_import_costs_no_push(monkeypatch):
    """Not only a missing module: one that raises as it loads falls back too."""
    import importlib.abc

    import events

    class Broken(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name == "gateway.response_filters" or name == "gateway":
                raise RuntimeError("broken Hermes install")
            return None

    monkeypatch.delitem(sys.modules, "gateway", raising=False)
    monkeypatch.delitem(sys.modules, "gateway.response_filters", raising=False)
    monkeypatch.setattr(sys, "meta_path", [Broken(), *sys.meta_path])
    assert is_silent_response("[SILENT]")
    assert not is_silent_response("NO_REPLY")
    assert events.without_closing_silence_marker("Done.\n\n[SILENT]") == "Done.\n\n[SILENT]"


def test_push_event_attaches_sanitized_approval_decision():
    event = push_event(
        "approval.needed",
        identifier="approval:12345678",
        session_id="sess-1",
        profile="default",
        body="Hermes is waiting for your approval.",
        decision=approval_decision(session_key="sess-1", description="Run a dangerous shell command"),
    )
    decision = event["decision"]
    assert decision["kind"] == "approval"
    assert decision["session_key"] == "sess-1"
    assert decision["description"] == "Run a dangerous shell command"
    # once/deny are always-valid server-side; raw command is intentionally absent
    assert decision["choices"] == ["once", "deny"]
    assert "command" not in decision


def test_an_approvals_decision_carries_its_command_with_its_sha():
    import hashlib

    event = push_event(
        "approval.needed",
        identifier="approval:12345678",
        session_id="sess-1",
        decision=approval_decision(session_key="sess-1", description="Clear the cache", command="rm -rf  build\n"),
    )
    # As Hermes asked, never collapsed: what shows is what Approve names.
    assert event["decision"]["command"] == "rm -rf  build\n"
    assert event["decision"]["command_sha"] == hashlib.sha256("rm -rf  build\n".encode()).hexdigest()
    too_long = approval_decision(session_key="sess-1", description="Run it", command="x" * 601)
    assert "command" not in too_long and "command_sha" not in too_long


def test_a_command_without_its_own_sha_is_not_echoed():
    decision = {"kind": "approval", "session_key": "s", "description": "d", "choices": ["once", "deny"],
                "command": "rm -rf /", "command_sha": "0" * 64}
    assert "command" not in sanitize_decision(decision) and "command_sha" not in sanitize_decision(decision)


def test_the_push_and_the_store_cut_a_command_at_the_same_length():
    # A command the notification showed whole is one the store kept whole:
    # otherwise Approve on it is refused, or a command the store keeps loses
    # Approve (hermes-conduit issue 3548).
    import importlib.util

    import events

    spec = importlib.util.spec_from_file_location("conduit_push_test_events_store", Path(__file__).resolve().parents[1] / "calls_store.py")
    store = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = store
    spec.loader.exec_module(store)
    assert events.MAX_PUSH_COMMAND_CHARS == store.MAX_WAITING_COMMAND_CHARS


def test_push_event_omits_decision_when_session_key_missing():
    event = push_event(
        "approval.needed",
        identifier="approval:12345678",
        session_id="",
        decision=approval_decision(session_key="", description="something"),
    )
    # No session_key → not answerable → degrade to the plain routing stub.
    assert "decision" not in event


def test_push_event_omits_decision_for_non_decision_events():
    event = push_event(
        "response.ready",
        identifier="response:12345678",
        session_id="sess-1",
        decision={"kind": "approval", "description": "x", "session_key": "sess-1"},
    )
    assert "decision" not in event


def test_sanitize_decision_rejects_unknown_kind_and_oversized_fields():
    assert sanitize_decision({"kind": "sudo", "description": "x"}) == {}
    decision = sanitize_decision({
        "kind": "approval",
        "description": "d" * 900,
        "session_key": "k",
        "choices": ["once", "deny", "a" * 200, "", "b"],
        "command": "secret",
    })
    assert decision["kind"] == "approval"
    assert len(decision["description"]) == 500
    assert len(decision["choices"]) == 4  # empties dropped, all retained within cap
    assert all(len(c) <= 80 for c in decision["choices"])
    assert "command" not in decision  # unknown fields are not echoed


def test_sanitize_decision_does_not_coerce_none_into_strings():
    # A None session_key must be rejected (not become the truthy "None"), and
    # a None choice entry must be dropped rather than stringified.
    assert sanitize_decision({"kind": "approval", "session_key": None, "description": "x"}) == {}
    decision = sanitize_decision({
        "kind": "approval",
        "session_key": "s",
        "description": "x",
        "choices": ["once", None, "deny"],
    })
    assert decision["choices"] == ["once", "deny"]


def test_push_event_binds_decision_kind_to_event_type():
    # Approval rides approval.needed; clarify (relay-loop, plugin-minted id)
    # rides input.needed. Cross-pairings are dropped so the two contracts can
    # never disagree.
    clarify_payload = {"kind": "clarify", "request_id": "conduit-push-r1", "question": "Which?", "choices": ["a"]}
    approval_payload = {"kind": "approval", "session_key": "s", "description": "d", "choices": ["once"]}

    event = push_event(
        "approval.needed",
        identifier="approval:12345678",
        session_id="s",
        decision=clarify_payload,
    )
    assert "decision" not in event

    event = push_event(
        "input.needed",
        identifier="input:12345678",
        session_id="s",
        decision=approval_payload,
    )
    assert "decision" not in event


def test_push_event_attaches_clarify_decision_on_input_events():
    from events import clarify_decision as build_clarify_decision

    decision = build_clarify_decision(request_id="conduit-push-abc", question="Which?", choices=["Red", "Blue"])
    event = push_event(
        "input.needed",
        identifier="input:12345678",
        session_id="s",
        decision=decision,
    )
    assert event["decision"] == {
        "kind": "clarify",
        "request_id": "conduit-push-abc",
        "question": "Which?",
        "choices": ["Red", "Blue"],
    }

    # Open-ended clarifies (no choices) are valid too.
    open_ended = build_clarify_decision(request_id="conduit-push-def", question="What next?")
    event = push_event("input.needed", identifier="input:12345678", session_id="s", decision=open_ended)
    assert event["decision"]["question"] == "What next?"
    assert "choices" not in event["decision"]

    # The sanitizer requires the answerable plugin id.
    assert sanitize_decision({"kind": "clarify", "question": "Which?"}) == {}


def test_flatten_choice_labels_unwraps_llm_dict_shapes():
    from events import flatten_choice_labels

    assert flatten_choice_labels(["Ship it", {"label": "Hold"}, {"description": "Ask"}, {"unknown": "x"}, ""]) == [
        "Ship it",
        "Hold",
        "Ask",
    ]
    assert flatten_choice_labels("not-a-list") == []


def test_events_report_plugin_version_and_capabilities():
    from events import PLUGIN_CAPABILITIES, PLUGIN_VERSION

    event = push_event("response.ready", identifier="response:12345678", session_id="s")
    assert event["plugin_version"] == PLUGIN_VERSION
    assert event["plugin_capabilities"] == PLUGIN_CAPABILITIES
    assert "approval-decisions" in event["plugin_capabilities"]
    assert "clarify-loop" in event["plugin_capabilities"]


def test_plugin_hello_is_a_non_notifying_version_announcement():
    from events import PLUGIN_VERSION, plugin_hello

    hello = plugin_hello()
    assert hello["type"] == "plugin.hello"
    assert hello["plugin_version"] == PLUGIN_VERSION
    # Stable id per version: replays dedupe, a version bump re-announces.
    assert plugin_hello() == hello


def test_plugin_version_constant_matches_manifest():
    # PLUGIN_VERSION misreporting compatibility is the failure this feature
    # exists to prevent; events.py reads it from plugin.yaml, which the release
    # workflow bumps with dashboard/manifest.json (checked in
    # test_capabilities.py).
    import pathlib
    import re

    from events import PLUGIN_VERSION

    manifest = (pathlib.Path(__file__).resolve().parents[1] / "plugin.yaml").read_text()
    match = re.search(r"^version:\s*(\S+)", manifest, re.MULTILINE)
    assert match, "plugin.yaml must declare a version"
    assert match.group(1) == PLUGIN_VERSION


def test_sanitize_decision_requires_choices_and_mirrors_relay_contract():
    # The relay enforces session_key + description + non-empty whitelisted
    # choices; mirror that here so plugin-side tests describe the real contract.
    assert sanitize_decision({"kind": "approval", "session_key": "s", "description": "d"}) == {}
    assert sanitize_decision({"kind": "approval", "session_key": "s", "description": "d", "choices": ["  "]}) == {}


def test_normalize_clarify_questions_preserves_the_full_batch():
    batch = normalize_clarify_questions({
        "questions": [
            {"question": "Which environment?", "choices": ["staging", "prod"]},
            {"question": "Which tests?", "choices": [{"label": "unit"}, "ui"], "multi_select": True},
            "Just one word?",
        ]
    })
    assert [(entry["qid"], entry["question"]) for entry in batch] == [
        ("q0", "Which environment?"),
        ("q1", "Which tests?"),
        ("q2", "Just one word?"),
    ]
    assert batch[0]["choices"] == ["staging (Recommended)", "prod"]
    assert batch[1]["multi_select"] is True
    assert batch[1]["choices"] == ["unit (Recommended)", "ui"], "dict-shaped choices flatten to labels"
    assert batch[2]["multi_select"] is False


def test_normalize_clarify_questions_scalar_becomes_one_question_batch():
    batch = normalize_clarify_questions({
        "question": "Deploy now?",
        "choices": ["Ship it"],
        "multi_select": True,
    })
    assert len(batch) == 1
    assert batch[0] == {
        "qid": "q0",
        "id": None,
        "question": "Deploy now?",
        "choices": ["Ship it"],
        "multi_select": True,
    }
    # multi_select without choices degrades like the gateway does.
    assert normalize_clarify_questions({"question": "Notes?", "multi_select": True})[0]["multi_select"] is False


def test_normalize_clarify_questions_unparseable_yields_no_question():
    assert normalize_clarify_questions({}) == []
    assert normalize_clarify_questions({"questions": [{"no_question": True}]}) == []
    assert normalize_clarify_questions(None) == []


def test_clarify_decision_carries_batch_and_collapsed_summary():
    decision = clarify_decision(
        request_id="conduit-push-x",
        question="Which environment?",
        choices=["staging", "prod"],
        questions=[
            {"qid": "q0", "question": "Which environment?", "choices": ["staging", "prod"], "multi_select": False},
            {"qid": "q1", "question": "Notes?", "choices": [], "multi_select": False},
        ],
    )
    assert decision["kind"] == "clarify"
    assert decision["question"] == "Which environment?", "collapsed copy for pre-batch devices"
    assert [q["qid"] for q in decision["questions"]] == ["q0", "q1"]


def test_sanitize_decision_bounds_batch_questions():
    sanitized = sanitize_decision({
        "kind": "clarify",
        "request_id": "conduit-push-x",
        "question": "summary",
        "questions": [
            {"qid": "q0", "question": "x" * 900, "choices": [f"choice-{i}-" + "y" * 70 for i in range(20)], "multi_select": True},
            {"question": "no qid"},
            {"qid": "q1", "question": "kept", "multi_select": "truthy-coerced"},
        ],
    })
    assert sanitized["request_id"] == "conduit-push-x"
    assert len(sanitized["questions"]) == 2
    first = sanitized["questions"][0]
    assert first["question"] == "x" * 500
    assert len(first["choices"]) == 8, "choice count is bounded like the relay"
    assert len(set(first["choices"])) == 8
    assert first["multi_select"] is True
    assert sanitized["questions"][1]["qid"] == "q1"
    assert "multi_select" not in sanitized["questions"][1]


def test_sanitize_decision_qid_contract_mirrors_the_relay():
    # Same accepted charset, same reserved-name rejection, same
    # first-qid-wins dedup as the relay's sanitizeBatchQuestions: a batch
    # this plugin emits must never be silently shrunk by the relay.
    sanitized = sanitize_decision({
        "kind": "clarify",
        "request_id": "conduit-push-sym",
        "question": "summary",
        "questions": [
            {"qid": "q0", "question": "Kept", "choices": ["a", "a", "b"]},
            {"qid": "q0", "question": "Duplicate qid dropped"},
            {"qid": "__proto__", "question": "Reserved dropped"},
            {"qid": "constructor", "question": "Reserved dropped too"},
            {"qid": "bad charset!", "question": "Charset dropped"},
            {"qid": "q1", "question": "Also kept", "choices": ["x", "x"]},
        ],
    })
    assert [(question["qid"], question["question"]) for question in sanitized["questions"]] == [
        ("q0", "Kept"),
        ("q1", "Also kept"),
    ]
    assert sanitized["questions"][0]["choices"] == ["a", "b"], "duplicate choice values collapse"
    assert sanitized["questions"][1]["choices"] == ["x"]


def test_normalize_questions_locally_matches_upstream_raw_position_minting():
    # The local mirror follows the upstream normalizer exactly: qids come
    # from the RAW enumerate position and a malformed entry rejects the
    # whole batch (upstream returns an error, it never skips).
    batch = normalize_clarify_questions({
        "questions": [
            "Bare string question",
            {"question": "Second", "choices": ["a"]},
        ]
    })
    assert [entry["qid"] for entry in batch] == ["q0", "q1"]
    assert batch[0]["question"] == "Bare string question"


def test_normalize_questions_locally_rejects_whole_batch_on_malformed_entry():
    # A leading malformed entry mirrors upstream's whole-batch error — the
    # valid second question must NOT be renumbered onto the malformed slot.
    batch = normalize_clarify_questions({
        "questions": [
            {"no_question": True},
            {"question": "Valid second"},
        ]
    })
    assert batch == [], "upstream rejects the batch; the mirror must not skip-and-renumber"


def test_redact_event_strips_text_but_keeps_approval_routing():
    event = push_event(
        "approval.needed",
        identifier="approval:12345678",
        session_id="sess-1",
        title="Run rm -rf build",
        body="Run rm -rf build",
        decision=approval_decision(session_key="sess-1", description="Run rm -rf build", command="rm -rf build"),
    )
    redacted = redact_event(event)
    assert "title" not in redacted and "body" not in redacted
    # No command (so no Approve on its notification), but Reject still routes (issue 3548).
    assert redacted["decision"] == {
        "kind": "approval",
        "session_key": "sess-1",
        "description": REDACTED_APPROVAL_TEXT,
        "choices": ["once", "deny"],
        "push_answers": True,
    }
    assert redacted["session_id"] == "sess-1"
    # The original event is untouched.
    assert event["decision"]["description"] == "Run rm -rf build"
    assert event["body"] == "Run rm -rf build"
    # The redacted decision still passes the sanitizer the relay mirrors.
    assert sanitize_decision(redacted["decision"]) == redacted["decision"]


def test_redact_event_keeps_clarify_qids_and_omits_question_and_choice_text():
    decision = clarify_decision(
        request_id="conduit-push-abc123",
        question="Deploy to prod?",
        choices=["Yes, deploy now", "No, hold release"],
        questions=[
            {"qid": "q1", "question": "Deploy to prod?", "choices": ["Yes, deploy now", "No, hold release"]},
            {"qid": "q2", "question": "Which region?", "choices": ["eu-west-1", "us-east-1", "ap-south-1"], "multi_select": True},
            {"qid": "q3", "question": "Any notes?"},
        ],
    )
    event = push_event("input.needed", identifier="input:12345678", body="Deploy to prod?", decision=decision)
    redacted_event = redact_event(event)
    redacted = redacted_event["decision"]
    assert redacted == {
        "kind": "clarify",
        "request_id": "conduit-push-abc123",
        "question": REDACTED_QUESTION_TEXT,
        "questions": [
            {"qid": "q1", "question": "Question 1"},
            {"qid": "q2", "question": "Question 2"},
            {"qid": "q3", "question": "Question 3"},
        ],
    }
    assert "choices" not in redacted
    assert all("choices" not in q and "multi_select" not in q for q in redacted["questions"])
    serialized = json.dumps(redacted_event)
    for secret in ("Deploy to prod?", "Yes, deploy now", "No, hold release", "eu-west-1", "us-east-1", "ap-south-1", "Any notes?"):
        assert secret not in serialized
    assert sanitize_decision(redacted) == redacted
    # Original decision choices remain untouched.
    assert event["decision"]["choices"] == ["Yes, deploy now", "No, hold release"]


def test_redact_event_fails_closed_on_unexpected_shapes():
    assert "decision" not in redact_event({"type": "approval.needed", "decision": "Run rm -rf build"})
    assert "decision" not in redact_event({"type": "input.needed", "decision": {"kind": "other", "question": "secret"}})
    redacted = redact_event({
        "type": "input.needed",
        "decision": {"kind": "clarify", "request_id": "r", "question": "secret", "questions": ["secret", {"qid": "q1", "question": "secret"}]},
    })
    assert "secret" not in json.dumps(redacted)
    assert redacted["decision"]["questions"] == [{"qid": "q1", "question": "Question 1"}]
    # A clarify without its routing request id is not answerable: dropped whole.
    assert "decision" not in redact_event({"decision": {"kind": "clarify", "question": "secret", "questions": "secret"}})
    assert "questions" not in redact_event({"decision": {"kind": "clarify", "request_id": "r", "question": "secret", "questions": "secret"}})["decision"]


def test_redact_event_drops_unknown_keys_at_every_level():
    redacted = redact_event({
        "event_id": "approval:1",
        "type": "approval.needed",
        "extra": "secret",
        "decision": {"kind": "approval", "session_key": "s", "description": "x", "command": "rm -rf / secret", "choices": ["once", "deny"]},
    })
    assert "secret" not in json.dumps(redacted)
    assert redacted["decision"] == {"kind": "approval", "description": REDACTED_APPROVAL_TEXT, "session_key": "s", "choices": ["once", "deny"]}
    clarify = redact_event({"decision": {"kind": "clarify", "request_id": "r", "question": "q", "questions": [{"qid": "q1", "question": "q", "note": "secret"}]}})
    assert "secret" not in json.dumps(clarify)


def test_redact_event_applies_sanitizer_and_approval_vocabulary():
    approval = redact_event({"decision": {"kind": "approval", "session_key": "s", "description": "x", "choices": ["Run rm -rf / secret", "deny"]}})
    assert approval["decision"]["choices"] == ["deny"]
    fallback = redact_event({"decision": {"kind": "approval", "session_key": "s", "description": "x", "choices": ["secret"]}})
    assert fallback["decision"]["choices"] == ["once", "deny"]
    assert "secret" not in json.dumps(approval)
    clarify = redact_event({"decision": {"kind": "clarify", "request_id": "r", "question": "q", "questions": [
        {"qid": "__proto__", "question": "q", "choices": ["a"]},
        {"qid": "q1", "question": "q", "choices": ["a"]},
    ]}})
    assert [q["qid"] for q in clarify["decision"]["questions"]] == ["q1"]


CALL = {"id": "0123456789abcdef01234567", "kind": "done", "title": "Check the server", "session_ids": ["rt-1", "st-1"]}


def test_call_request_carries_a_sanitized_call():
    event = push_event(
        "call.requested",
        identifier="call:0123456789abcdef01234567",
        session_id="rt-1",
        profile="default",
        title="Hermes wants to talk",
        body="Check the server finished.",
        call={**CALL, "title": "Check\nthe server " + "x" * 300, "extra": "dropped"},
    )
    assert event["call"]["id"] == CALL["id"]
    assert event["call"]["kind"] == "done"
    assert event["call"]["session_ids"] == ["rt-1", "st-1"]
    assert len(event["call"]["title"]) == 120
    assert "extra" not in event["call"]


def test_call_is_only_attached_to_call_requests():
    event = push_event("response.ready", identifier="response:12345678", call=CALL)
    assert "call" not in event


@pytest.mark.parametrize("call", [
    {**CALL, "id": "short"},
    {**CALL, "id": "has space in it here"},
    {**CALL, "kind": "maybe"},
    {**CALL, "session_ids": ["bad\nid"]},
    {**CALL, "session_ids": []},
    "not a dict",
])
def test_a_malformed_call_is_dropped(call):
    assert sanitize_call(call) is None


def test_call_sessions_are_bounded():
    assert sanitize_call({**CALL, "session_ids": ["a", "b", "c", "d", "e"]})["session_ids"] == ["a", "b", "c", "d"]


def test_redact_event_keeps_only_the_call_routing():
    event = push_event(
        "call.requested",
        identifier="call:0123456789abcdef01234567",
        session_id="rt-1",
        title="Hermes wants to talk",
        body="Check the server finished.",
        call=CALL,
    )
    redacted = redact_event(event)
    assert redacted["call"] == {"id": CALL["id"], "kind": "done", "session_ids": ["rt-1", "st-1"]}
    assert "title" not in redacted
    assert "body" not in redacted


def test_a_call_carries_why_hermes_calls_and_redaction_drops_it():
    event = push_event(
        "call.requested",
        identifier="call:0123456789abcdef01234567",
        session_id="sk-1",
        title="Hermes wants to talk",
        body="Hermes needs your OK: Run the migration",
        call={**CALL, "kind": "approval", "reason": "Run\nthe migration " + "x" * 300},
    )
    assert event["call"]["kind"] == "approval"
    assert event["call"]["reason"].startswith("Run the migration ") and len(event["call"]["reason"]) == 200
    assert sanitize_call({**CALL, "kind": "question"})["kind"] == "question"
    assert sanitize_call({**CALL, "reason": 5}).get("reason") is None
    assert "reason" not in redact_event(event)["call"]


def test_push_event_names_its_title_and_sends_the_chat_title_on_its_own():
    # Conduit writes the title in its own language (#1144).
    event = push_event(
        "approval.needed",
        identifier="approval:1",
        session_id="sess-1",
        title="Approval needed · Deploy",
        title_label="approval.needed",
        session_title="Deploy\nthe app " + "x" * 200,
    )
    assert event["title_label"] == "approval.needed"
    assert event["session_title"].startswith("Deploy the app ") and len(event["session_title"]) == 120
    assert event["title"] == "Approval needed · Deploy"
    assert push_event("phone.changes", identifier="phone:1", title_label="phone.auto.add_event")["title_label"] == (
        "phone.auto.add_event")


def test_push_event_carries_the_bots_name_beside_its_profile_id():
    event = push_event("call.requested", identifier="call:1", profile="default", profile_name=" Nova\n" + "x" * 80)
    assert event["profile"] == "default"
    assert event["profile_name"].startswith("Nova x") and len(event["profile_name"]) == 64
    for name in ("", "  ", None, 5):
        assert "profile_name" not in push_event("call.requested", identifier="call:1", profile_name=name)
    # The name is content: sealed with the rest, and gone from a redacted copy.
    from e2e import INNER_FIELDS
    assert "profile_name" in INNER_FIELDS
    assert "profile_name" not in redact_event(event)


def test_a_pulse_push_says_how_many_things_it_brings():
    event = push_event("response.ready", identifier="response:1", title_label="pulse.noticed", count=3)
    assert event["title_label"] == "pulse.noticed" and event["count"] == 3
    for count in (0, -1, 101, True, "3", None):
        assert "count" not in push_event("response.ready", identifier="response:1", count=count)
    assert "count" not in push_event("approval.needed", identifier="approval:1", count=3)
    from e2e import INNER_FIELDS
    assert "count" in INNER_FIELDS  # sealed with the rest of the content



def test_a_pulse_push_says_how_many_cards_are_due():
    assert push_event("response.ready", identifier="response:1", pulse_due=0)["pulse_due"] == 0
    for count in (-1, 1001, True, "3", None):
        assert "pulse_due" not in push_event("response.ready", identifier="response:1", pulse_due=count)
    event = push_event("response.ready", identifier="response:1", pulse_due=3)
    assert event["pulse_due"] == 3 and "pulse_due" not in redact_event(event)
    assert "pulse_due" not in push_event("approval.needed", identifier="approval:1", pulse_due=3)


def test_a_pulse_push_says_how_much_it_may_interrupt_and_whether_its_private():
    event = push_event("response.ready", identifier="response:1", title_label="pulse.followup",
                       body="Pulse has something for you.", level="time-sensitive", private=True)
    assert (event["level"], event["private"]) == ("time-sensitive", True)
    for level in ("critical", "Active", "", None, 1):
        assert "level" not in push_event("response.ready", identifier="response:1", level=level)
    assert "private" not in push_event("response.ready", identifier="response:1", private="yes")
    # Only a reply carries them.
    other = push_event("approval.needed", identifier="approval:1", level="passive", private=True)
    assert "level" not in other and "private" not in other
    # Redaction keeps the level (routing) and drops `private` with the rest.
    redacted = redact_event(event)
    assert redacted["level"] == "time-sensitive" and "private" not in redacted
    assert "level" not in redact_event({**event, "level": "critical"})

@pytest.mark.parametrize("label", ["", "approval", "Approval.Needed", "a.b.c.d", "phone.add event", 5])
def test_push_event_drops_a_malformed_title_label(label):
    assert "title_label" not in push_event("approval.needed", identifier="approval:1", title_label=label)


def test_redact_event_keeps_a_pulse_report_count():
    event = push_event("response.ready", identifier="response:1", title="Pulse noticed 3 things",
                       title_label="pulse.noticed", count=3)
    redacted = redact_event(event)
    assert redacted["title_label"] == "pulse.noticed" and redacted["count"] == 3
    assert "count" not in redact_event({**event, "count": "3 secret things"})


def test_redact_event_keeps_the_title_label_but_not_the_chat_title():
    event = push_event(
        "turn.failed",
        identifier="failure:1",
        session_id="sess-1",
        title="Turn failed · Secret plan",
        title_label="turn.failed",
        session_title="Secret plan",
    )
    redacted = redact_event(event)
    assert redacted["title_label"] == "turn.failed"
    assert "session_title" not in redacted
    assert "title" not in redacted


def test_a_written_reply_title_is_content(monkeypatch):
    # conduit_notify's title (#1415): only on a reply, cut to 60, and gone with redaction.
    event = push_event("response.ready", identifier="response:1", title="Report finished",
                       headline="Report finished " + "x" * 80, title_label="response.ready")
    assert event["headline"].startswith("Report finished") and len(event["headline"]) == 60
    assert "headline" not in redact_event(event)
    assert "headline" not in push_event("turn.failed", identifier="failure:1", headline="Report finished")


def test_an_alert_call_says_so_and_keeps_it_through_redaction():
    event = push_event(
        "call.requested",
        identifier="call:0123456789abcdef01234567",
        session_id="rt-1",
        title="Hermes wants to talk",
        title_label="call.requested",
        body="Hermes ran into a problem with your request.",
        call={**CALL, "kind": "failed", "origin": "alert"},
    )
    assert event["call"]["origin"] == "alert"
    assert redact_event(event)["call"]["origin"] == "alert"
    assert "origin" not in sanitize_call({**CALL, "origin": "something else"})


def test_a_scheduled_runs_call_keeps_its_mark_through_redaction():
    # hermes-conduit issue 4376: the phone runs its requests in a new chat.
    event = push_event("call.requested", identifier="call:0123456789abcdef01234567", session_id="rt-1",
                       title="Hermes wants to talk", title_label="call.requested", call={**CALL, "scheduled": True})
    assert event["call"]["scheduled"] is True
    assert redact_event(event)["call"]["scheduled"] is True
    assert "scheduled" not in sanitize_call({**CALL, "scheduled": "yes"})


def test_redact_event_drops_a_hand_built_malformed_title_label():
    event = {"event_id": "approval:1", "type": "approval.needed", "title_label": "approval.needed\nINJECTED"}
    assert "title_label" not in redact_event(event)
    assert "session_title" not in push_event("approval.needed", identifier="approval:1", session_title=5)


def test_no_push_shows_a_media_path():
    from events import plain_text
    question = push_event("input.needed", identifier="q", title="Send MEDIA:/opt/data/x/report.pdf?",
                          body="Send this?\nMEDIA:/opt/data/cache/documents/doc_0123456789ab_Plan.pdf")
    assert question["title"] == "Send 📎 report.pdf?"
    assert question["body"] == "Send this? 📎 Plan.pdf"
    approval = push_event("approval.needed", identifier="a", body="Upload MEDIA:/tmp/out/chart.png to the web")
    assert approval["body"] == "Upload 📎 chart.png to the web"
    # Code keeps its text, whether a push reads it here or plain_text did.
    fenced = "Run:\n```\ncat MEDIA:/tmp/a.png\n```"
    assert push_event("approval.needed", identifier="f", body=fenced)["body"] == "Run: ``` cat MEDIA:/tmp/a.png ```"
    reply = push_event("response.ready", identifier="r", body=plain_text(fenced))
    assert reply["body"] == "Run: cat MEDIA:/tmp/a.png"


def test_cards_and_the_call_screen_show_no_media_path():
    from events import card_choice_labels
    approval = sanitize_decision({"kind": "approval", "session_key": "agent:main:abc",
                                  "description": "Upload MEDIA:/tmp/out/chart.png", "choices": ["once", "deny"]})
    assert approval["description"] == "Upload 📎 chart.png"
    clarify = sanitize_decision({
        "kind": "clarify", "request_id": "r1", "question": "Which one? MEDIA:/tmp/a/plan.pdf",
        "choices": ["MEDIA:/tmp/a/b.png", "Neither"],
        "questions": [{"qid": "q1", "question": "Send MEDIA:/tmp/a/plan.pdf?", "choices": ["MEDIA:/tmp/a/c.key"]}]})
    assert clarify["question"] == "Which one? 📎 plan.pdf"
    assert clarify["choices"] == ["📎 b.png", "Neither"]
    assert clarify["questions"][0] == {"qid": "q1", "question": "Send 📎 plan.pdf?", "choices": ["📎 c.key"]}
    # A tapped card label maps back to the choice Hermes offered.
    assert "📎 b.png" in card_choice_labels("MEDIA:/tmp/a/b.png")
    call = sanitize_call({**CALL,
                          "title": "Deck MEDIA:/opt/data/cache/documents/doc_0123456789ab_Q4.pptx",
                          "reason": "Send MEDIA:/tmp/x/notes.txt?"})
    assert call["title"] == "Deck 📎 Q4.pptx"
    assert call["reason"] == "Send 📎 notes.txt?"


def test_a_push_says_a_page_the_reply_wrote_and_drops_its_tags():
    # Eric, 2026-11-26: Conduit draws HTML a reply writes; a push says a page is there.
    from events import plain_text, starts_page
    reply = plain_text('Failures jumped:\n<div class="chart">\n<script>if (a < b) draw("</div>")</script>\n\n'
                       '<p>Thu: 9</p>\n</div>\nBuild is <span style="color:red">failing</span> on <kbd>main</kbd>.')
    assert push_event("response.ready", identifier="p", body=reply)["body"] == \
        "Failures jumped: 🗂 Page Build is failing on main."
    assert plain_text("<details>\n<summary>Log</summary>\n\nline 1\n</details>") == "Log\n\nline 1"
    # A fenced page is code, and a tag in a code span is what it shows.
    assert plain_text("```html\n<div>Hi</div>\n```") == "<div>Hi</div>"
    assert plain_text("Use `<br>` for a break, or <br>this.") == "Use <br> for a break, or  this."
    assert plain_text("Mail <me@example.com> or see <https://example.com>.") == "Mail <me@example.com> or see <https://example.com>."
    assert plain_text("A <video> tag and Vec<String>") == "A <video> tag and Vec<String>"
    assert plain_text("if a <b and y > z") == "if a <b and y > z"
    # Only tags that pair up go, as the chat draws only those.
    assert plain_text("An <b>unclosed tag") == "An <b>unclosed tag"
    assert plain_text("click <span hidden>secret</span> now") == "click secret now"
    # A pair around a code span still pairs; the span's own tags stay.
    from events import without_tags
    assert without_tags("Use <b>`make`</b> now.") == "Use `make` now."
    assert without_tags("Write `<b>` then <i>x</i>") == "Write `<b>` then x"
    # A second element opened on the closing line keeps the page going; a table row is the table's.
    from events import pages_said
    assert pages_said("<div>A</div><div>\nB\n</div>\nAfter") == "🗂 Page\nAfter"
    # Prose between them ends it: `Use <div> to wrap.` is prose, the next line too.
    assert pages_said("<div>x</div> Use <div> to wrap.\nMore prose") == "🗂 Page\nMore prose"
    table = "Tag | Meaning\n--- | ---\n<div> | container\n\nNext steps"
    assert pages_said(table) == table
    header = "Results:\n<div> | A\n--- | ---\n1 | 2"
    assert pages_said(header) == header
    assert starts_page("<table>") and starts_page("<!DOCTYPE html>") and not starts_page("<details>")
    assert not starts_page("<Conversation>") and not starts_page("say <div> here")


def test_no_push_shows_a_desktop_directive():
    # Hermes Desktop's directives (Conduit #1522): a preview reads as its
    # file, a plugin's card as a card, never as the raw line.
    from events import plain_text
    reply = plain_text('Rents below.\n::richui{id="ru-c91286278685"}\n::preview{file="/tmp/x/chart.html"}')
    assert push_event("response.ready", identifier="r", body=reply)["body"] == \
        "Rents below. 🗂 hermes-rich-ui card 📎 chart.html"
    board = plain_text('Your plan:\n::conduit-board{id="cb-0123456789ab"}')
    assert push_event("response.ready", identifier="b", body=board)["body"] == "Your plan: 🗂 Board"
    page = plain_text('Your tracker:\n::page{id="habits-3f2a9c" v="2"}')
    assert push_event("response.ready", identifier="g", body=page)["body"] == "Your tracker: 📄 Page"
    added = plain_text('Friday it is.\n\n::conduit-pulse{id="12" at="1796374800"}')
    assert push_event("response.ready", identifier="p", body=added)["body"] == "Friday it is. Added to Pulse"
    refused = plain_text('Hm.\n\n::conduit-pulse{error="pulse_off"}')
    assert push_event("response.ready", identifier="q", body=refused)["body"] == "Hm. Not added to Pulse"
    approval = push_event("approval.needed", identifier="a", body="Show ::widget{name='x'} now?")
    assert approval["body"] == "Show 🗂 widget card now?"
    # Prose, code and CSS stay as written.
    # A preview's file is named as a MEDIA tag's is: its file attribute
    # alone, a cache name without its prefix, a hash name as its type.
    assert push_event("approval.needed", identifier="v",
                      body='::preview{profile="work" file="/srv/out/chart.html"}')["body"] == "📎 chart.html"
    assert push_event("approval.needed", identifier="h",
                      body='::preview{file="/root/.hermes/cache/3f2a9c0d1e2b4a5f.html"}')["body"] == "📎 HTML"
    for text in ("::selection{color:red}", 'std::richui{id="x"}', "`::richui{id='x'}`", "::richui{}",
                 "Run `echo ::richui{id='x'}` here"):
        assert push_event("approval.needed", identifier="p", body=text)["body"] == text


# --- Room invites (room.invite) -------------------------------------------------

ROOM = {"link": "Lk3x9QwZ2b1c", "id": "conduit-0123abcd", "name": "Zoo trip", "from": "Furina"}


def test_a_room_invite_carries_its_room_bounded():
    event = push_event("room.invite", identifier=event_id("room-invite", ROOM["link"], ROOM["id"]), profile="",
                       title="Furina invited you to Zoo trip", title_label="room.invite",
                       room={**ROOM, "name": "Zoo\ntrip " + "x" * 300, "from": "F" * 100, "extra": "dropped"})

    assert event["type"] == "room.invite" and event["event_id"].startswith("room-invite:")
    assert "profile" not in event, "an invite is the installation's, not a profile's"
    assert event["room"]["link"] == ROOM["link"] and event["room"]["id"] == ROOM["id"]
    assert event["room"]["name"].startswith("Zoo trip ") and len(event["room"]["name"]) == 120
    assert event["room"]["from"] == "F" * 64
    assert "extra" not in event["room"]
    assert event["title_label"] == "room.invite"


def test_a_rooms_names_are_only_attached_to_room_invites():
    # A turn's reply, failure, background task or approval in a room this
    # Hermes hosts carries its id alone (hermes-conduit#2064); nothing else
    # carries a room.
    for kind in ("response.ready", "turn.failed", "background_task.finished", "approval.needed"):
        event = push_event(kind, identifier="response:12345678", room=ROOM)
        assert event["room"] == {"id": ROOM["id"]}
        assert redact_event(event)["room"] == {"id": ROOM["id"]}, "an id routes, so the plain copy keeps it"
        assert "room" not in push_event(kind, identifier="response:12345678", room={"id": "bad/id"})
    assert "room" not in push_event("input.needed", identifier="input:12345678", room=ROOM)


@pytest.mark.parametrize("room", [
    "conduit-0123abcd",
    [ROOM],
    {**ROOM, "link": ""},
    {**ROOM, "link": "has space"},
    {**ROOM, "link": "x" * 49},
    {**ROOM, "id": "-leading-dash"},
    {**ROOM, "id": "bad/id"},
    {**ROOM, "id": "x" * 129},
    {key: value for key, value in ROOM.items() if key != "id"},
])
def test_a_malformed_room_is_dropped(room):
    assert sanitize_room(room) is None


def test_a_room_without_names_keeps_its_ids():
    assert sanitize_room({"link": ROOM["link"], "id": ROOM["id"], "name": "  ", "from": 7}) == {
        "link": ROOM["link"], "id": ROOM["id"]}


def test_redact_event_keeps_only_the_rooms_ids():
    event = push_event("room.invite", identifier="room-invite:0123456789abcdef", profile="",
                       title="Furina invited you to Zoo trip", body="Choose which of your agents join, or decline.",
                       title_label="room.invite", room=ROOM)

    redacted = redact_event(event)

    assert redacted["room"] == {"link": ROOM["link"], "id": ROOM["id"]}
    assert "title" not in redacted and "body" not in redacted
    assert redacted["title_label"] == "room.invite"


def test_every_copy_of_the_room_kinds_agrees():
    # A turn's room id rides sealed (e2e), content-free and in the relay's
    # plain copy: each keeps its own list of the kinds (issue 2064).
    import re

    import e2e
    from events import ROOM_KINDS
    relay = (Path(__file__).resolve().parents[1] / "relay" / "src" / "server.mjs").read_text(encoding="utf-8")
    [listed] = re.findall(r"const ROOM_REPLY_TYPES = new Set\(\[([^\]]*)\]\)", relay)
    assert set(e2e._ROOM_KINDS) == set(ROOM_KINDS)
    assert set(re.findall(r"'([^']+)'", listed)) == set(ROOM_KINDS)


def test_a_slot_is_hashed_kept_through_redaction_and_only_on_a_turns_end():
    # #1579: which notification a push replaces, when it isn't the chat's.
    event = push_event("response.ready", identifier="response:1", session_id="s", slot="key:default:report")
    assert event["slot"] == slot_token("key:default:report")
    assert "report" not in event["slot"] and len(event["slot"]) == 16
    assert redact_event(event)["slot"] == event["slot"]
    assert push_event("turn.failed", identifier="failure:1", slot="cron:default:daily")["slot"]
    assert "slot" not in push_event("approval.needed", identifier="approval:1", slot="cron:default:daily")
    assert "slot" not in push_event("response.ready", identifier="response:2", session_id="s")


def test_no_push_shows_a_work_links_desktop_reference():
    # The work tools put Hermes Desktop's session reference right after a
    # work link (work_tool._link): Desktop's chip, never a push's words.
    from events import plain_text
    reply = plain_text("W1 is waiting on you. [Open W1](conduit://session/s1?profile=nahida) @session:nahida/s1")
    assert push_event("response.ready", identifier="r", body=reply)["body"] == "W1 is waiting on you. Open W1"
    # Another chat's reference, not after a work link, stays as written.
    assert plain_text("See @session:old1 too.") == "See @session:old1 too."


# --- Inbox feed reports (feed.report) -----------------------------------------------

FEED = {"id": "f_0123456789ab", "report": "r_0123456789abcdef", "name": "Backups", "severity": "critical"}


def test_a_feed_report_carries_its_feed_bounded_and_its_level():
    from events import sanitize_feed

    event = push_event("feed.report", identifier=event_id("feed-report", FEED["id"], FEED["report"]), profile="work",
                       title="Backups", body="Backup failed", title_label="feed.report", level="time-sensitive",
                       feed={**FEED, "name": "B" * 100, "extra": "dropped"})
    assert event["feed"] == {**FEED, "name": "B" * 60}
    assert event["level"] == "time-sensitive" and event["title_label"] == "feed.report"
    assert sanitize_feed({**FEED, "severity": "loud", "name": " "}) == {"id": FEED["id"], "report": FEED["report"]}
    for feed in ("f_0123456789ab", {**FEED, "id": "f_XYZ"}, {**FEED, "report": None}, [FEED]):
        assert sanitize_feed(feed) is None
    assert "feed" not in push_event("response.ready", identifier="response:12345678", feed=FEED)
    assert "level" not in push_event("turn.failed", identifier="failed:12345678", level="active")


def test_redact_event_keeps_only_a_feed_reports_ids_and_level():
    event = push_event("feed.report", identifier="feed-report:0123456789abcdef", profile="work", title="Backups",
                       body="Backup failed", title_label="feed.report", level="active", feed=FEED)
    redacted = redact_event(event)
    assert redacted["feed"] == {"id": FEED["id"], "report": FEED["report"]}
    assert redacted["level"] == "active"
    assert "title" not in redacted and "body" not in redacted


def test_every_copy_of_the_level_kinds_agrees():
    import re

    import e2e
    from events import LEVEL_KINDS
    relay = (Path(__file__).resolve().parents[1] / "relay" / "src" / "server.mjs").read_text(encoding="utf-8")
    [listed] = re.findall(r"const LEVEL_TYPES = new Set\(\[([^\]]*)\]\)", relay)
    assert tuple(re.findall(r"'([^']+)'", listed)) == LEVEL_KINDS
    for kind in LEVEL_KINDS:
        outgoing = {}
        e2e._copy_routing({"type": kind, "level": "active"}, outgoing)
        assert outgoing == {"level": "active"}, kind


def test_a_card_written_in_a_reply_is_its_title():
    from events import plain_text
    reply = 'Here you go.\n```ui\n<Card live="b" title="Bagels">\n<div>\n<Text>Hi</Text>\n</Card>\n```\nEnjoy.'
    assert plain_text(reply) == "Here you go.\n🗂 Bagels\nEnjoy."
    assert plain_text("```ui\n<Text>Hi</Text>") == "🗂 Card"
    # Only the first Card tag names it.
    assert plain_text('```ui\n<Card>\n<Card title="Second">\n</Card>\n```') == "🗂 Card"
    assert plain_text("````md\n```ui\nexample\n```\n````").count("example") == 1
