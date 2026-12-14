"""What a self-improvement review changed (review_changes, hermes-conduit-desktop#1757).

review_notices wraps Hermes' summary of a review,
``agent.background_review.summarize_background_review_actions``, which the
review's worker calls by its module name, and reads the same messages for the
writes the review applied. These tests pin both: the worker still looks the
summary up on the module, and Hermes' summary and the plugin's list agree on
which writes count.
"""

from __future__ import annotations

import importlib.util
import inspect
import json

from conftest import ROOT


def _review_changes():
    spec = importlib.util.spec_from_file_location("conduit_review_changes_upstream", ROOT / "review_changes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_review_worker_calls_the_summary_by_its_module_name():
    from agent import background_review

    assert callable(background_review.summarize_background_review_actions)
    assert "summarize_background_review_actions(" in inspect.getsource(background_review._run_review_in_thread)


def test_hermes_summary_and_the_plugin_list_count_the_same_writes():
    from agent.background_review import summarize_background_review_actions

    def call(call_id, tool, **args):
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}]}

    def result(call_id, **data):
        return {"role": "tool", "tool_call_id": call_id, "content": json.dumps(data)}

    messages = [
        call("a", "memory", action="add", target="memory", content="Eric uses pnpm"),
        result("a", success=True, target="memory", message="Entry added."),
        call("b", "memory", action="remove", target="user", old_text="likes tea"),
        result("b", success=True, target="user", message="Entry removed."),
        call("c", "memory", action="add", target="memory", content="refused"),
        result("c", success=False, error="too long"),
        call("d", "skill_manage", action="patch", name="deploy", old_string="npm", new_string="pnpm"),
        result("d", success=True, message="Patched skill 'deploy'."),
    ]
    hermes = summarize_background_review_actions(messages, [], notification_mode="verbose")
    ours = _review_changes().changes_from(messages, [])
    assert len(hermes) == len(ours) == 3
    assert [c["area"] for c in ours] == ["memory", "user", "skill"]


def test_a_skill_change_finds_its_file_through_hermes_find_skill(tmp_path, monkeypatch):
    """with_paths reads ``_find_skill``'s answer for a skill's folder; the
    Open button under a skill change rests on that shape."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    folder = tmp_path / "skills" / "tidy-notes"
    (folder / "references").mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: tidy-notes\ndescription: Tidy notes.\n---\nTidy them.\n")
    (folder / "references" / "style.md").write_text("Short lines.\n")
    from tools.skill_manager_tool import _find_skill

    changes = _review_changes().with_paths([
        {"area": "skill", "action": "changed", "name": "tidy-notes"},
        {"area": "skill", "action": "added", "name": "tidy-notes", "file": "references/style.md"},
    ], tmp_path / "memories", _find_skill)
    assert [c.get("path") for c in changes] == [str(folder / "SKILL.md"), str(folder / "references" / "style.md")]
    assert {c.get("folder") for c in changes} == {str(folder)}
