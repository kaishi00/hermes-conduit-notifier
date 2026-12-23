"""Progress-only tool intent never turns ordinary replies into completion opt-in."""
import json
from itertools import count

_call_ids = count()

import pytest

from test_turn_end_pushes import plugin, pushed, paired, homes
from test_explicit_progress_only import finish as _end


@pytest.fixture(autouse=True)
def fresh_progress(monkeypatch):
    plugin.explicit_progress.readiness.clear()
    monkeypatch.setattr(plugin.live_activity.reporter, "turn_started", lambda *args: None)
    monkeypatch.setattr(plugin.live_activity.reporter, "turn_ended", lambda *args: None)
    yield
    plugin.explicit_progress.readiness.clear()


def _registered_tool():
    definitions = []

    class Context:
        def register_tool(self, **definition):
            definitions.append(definition)

    plugin.notify_tool.register(Context(), is_child=plugin._is_child)
    handler = definitions[0]["handler"]
    def native_call(args, *, session_id=None, turn_id=None):
        # Semantic unit harness; test_progress_dispatch separately exercises the
        # full real producer and bounded PluginManager worker lifecycle.
        identity = dict(session_id=session_id, turn_id=turn_id, task_id="semantic-task",
                        tool_call_id="semantic-" + str(next(_call_ids)), tool_name="conduit_notify", args=args)
        plugin._pre_tool_call(**identity)
        result = handler(args, session_id=session_id, task_id="semantic-task")
        # Explicit semantic fixture status, not a replacement Hermes dispatcher.
        # Native observer derivation is exercised only by test_progress_dispatch.
        status = "error" if json.loads(result).get("error") else "ok"
        plugin._post_tool_call(**identity, result=result, status=status)
        return result
    return native_call


def _progress(handler, session="progress-parent", turn="progress-turn"):
    return json.loads(handler({"title": "Still working", "body": "Checking another source.", "progress_only": True},
                              session_id=session, turn_id=turn))


def test_a_registered_progress_only_call_keeps_the_reply_but_sends_no_ready_push(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    response = _progress(_registered_tool())
    assert response["ok"] is True
    _end(session="progress-parent", turn="progress-turn")
    assert pushed == []


def test_a_normal_notification_attempt_clears_only_the_progress_intent(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    handler = _registered_tool()
    assert _progress(handler)["ok"]
    response = json.loads(handler({"title": "", "body": "", "progress_only": False},
                                  session_id="progress-parent", turn_id="progress-turn"))
    assert response["ok"] is False
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_a_fresh_start_cannot_inherit_an_old_progress_marker(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    assert _progress(_registered_tool())["ok"]
    # Missing prior finalization must not make a fresh start silently quiet.
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_the_parent_receives_conservative_progress_instructions(pushed, paired):
    result = plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    context = result.get("context", "") if result else ""
    assert "progress_only" in context
    assert "commentary" in context
    assert "When uncertain" in context
    assert "Normal completed replies notify without" in context


def test_more_tool_work_after_the_flag_restores_normal_notifications(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    assert _progress(_registered_tool())["ok"]
    plugin._pre_tool_call(session_id="progress-parent", turn_id="progress-turn", tool_name="terminal", args={})
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_more_tool_work_after_compaction_retracts_the_original_progress_intent(pushed, paired, monkeypatch):
    plugin._pre_llm_call(session_id="progress-old", turn_id="progress-turn")
    assert _progress(_registered_tool(), session="progress-old")["ok"]
    monkeypatch.setattr(plugin, "_compaction_ancestors", lambda session: ["progress-old"])
    plugin._pre_tool_call(session_id="progress-new", turn_id="progress-turn", tool_name="terminal", args={})
    _end(session="progress-new", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_normal_completed_replies_need_no_notification_tool(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="normal-turn")
    _end(session="progress-parent", turn="normal-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_the_next_answer_notifies_without_any_flag(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    assert _progress(_registered_tool())["ok"]
    assert plugin.notify_tool.take("progress-parent", "progress-turn") is None
    _end(session="progress-parent", turn="progress-turn")
    plugin._pre_llm_call(session_id="progress-parent", turn_id="answer-turn")
    _end(session="progress-parent", turn="answer-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


@pytest.mark.parametrize("flag", [False, None, "true", 1, {}])
def test_false_or_malformed_flags_do_not_hide_an_answer(pushed, paired, flag):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    _registered_tool()({"title": "Answer", "body": "Ready.", "progress_only": flag},
                       session_id="progress-parent", turn_id="progress-turn")
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


@pytest.mark.parametrize("turn", [None, "", "other-turn"])
def test_missing_or_stale_turn_identity_refuses_suppression(pushed, paired, turn):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    reply = _progress(_registered_tool(), turn=turn)
    assert reply["ok"] is True
    assert reply["progress_requested"] is True
    assert "not yet applied" in reply["note"]
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_an_explicit_notification_wins_over_progress_intent(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    handler = _registered_tool()
    handler({"title": "Requested alert", "body": "Important."}, session_id="progress-parent", turn_id="progress-turn")
    assert _progress(handler)["ok"]
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]
    assert pushed[0]["title"] == "Requested alert"


def test_parent_failures_still_notify_when_the_turn_was_marked_progress(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    assert _progress(_registered_tool())["ok"]
    _end(session="progress-parent", turn="progress-turn", completed=False, failed=True)
    assert [event["type"] for event in pushed] == ["turn.failed"]


def test_approval_requests_still_notify_during_progress(pushed, paired, monkeypatch):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    assert _progress(_registered_tool())["ok"]
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin.calls, "note_waiting", lambda *args, **kwargs: False)
    plugin._pre_approval_request(session_key="progress-parent", session_id="progress-parent",
                                 turn_id="progress-turn", description="Synthetic approval")
    assert [event["type"] for event in pushed] == ["approval.needed"]


def test_input_requests_still_notify_during_progress(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    assert _progress(_registered_tool())["ok"]
    plugin._pre_tool_call(session_id="progress-parent", turn_id="progress-turn", tool_name="clarify",
                          args={"question": "Synthetic question?"})
    assert [event["type"] for event in pushed] == ["input.needed"]


def test_a_fork_cannot_mark_the_parent_as_progress(pushed, paired, monkeypatch):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    with monkeypatch.context() as patch:
        patch.setattr(plugin.forks, "inside", lambda: True)
        assert _progress(_registered_tool())["error"] == "subagent"
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_progress_is_profile_scoped(homes, pushed, paired):
    ambient, parent_home, launch_home, _ = homes
    ambient["home"] = parent_home
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    assert _progress(_registered_tool())["ok"]
    ambient["home"] = launch_home
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_a_branch_cannot_inherit_another_sessions_marker(pushed, paired, monkeypatch):
    plugin._pre_llm_call(session_id="progress-old", turn_id="progress-turn")
    assert _progress(_registered_tool(), session="progress-old")["ok"]
    monkeypatch.setattr(plugin, "_compaction_ancestors", lambda session: [])
    _end(session="progress-branch", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_unload_style_clear_forgets_progress_and_cannot_mute_later_answers(pushed, paired):
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    handler = _registered_tool()
    assert _progress(handler)["ok"]
    plugin.explicit_progress.readiness.clear()
    # A handler without a new native lifecycle can validate intent, never apply it.
    reply = json.loads(plugin.notify_tool.handle({"title": "Still working", "body": "Checking.", "progress_only": True}, session_id="progress-parent"))
    assert reply["progress_requested"] is True
    _end(session="progress-parent", turn="progress-turn")
    assert [event["type"] for event in pushed] == ["response.ready"]


def test_progress_suppression_is_exported_to_desktop(pushed, paired, monkeypatch):
    seen = []
    monkeypatch.setattr(plugin, "_note_quiet_turn", lambda session, quiet, place="", turn_id="", **kwargs: seen.append((session, quiet, place)))
    plugin._pre_llm_call(session_id="progress-parent", turn_id="progress-turn")
    assert _progress(_registered_tool())["ok"]
    _end(session="progress-parent", turn="progress-turn")
    assert seen == [("progress-parent", True, "")]
