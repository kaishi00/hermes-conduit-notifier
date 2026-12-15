"""What a self-improvement review changed, kept for the chat it ran for
(hermes-conduit-desktop#1757)."""
import importlib.util
import json
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rc = _load("conduit_review_changes_test", "review_changes.py")


def _call(call_id, tool, **args):
    return {"role": "assistant", "tool_calls": [
        {"id": call_id, "function": {"name": tool, "arguments": json.dumps(args)}}]}


def _result(call_id, **data):
    return {"role": "tool", "tool_call_id": call_id, "content": json.dumps(data)}


def test_reads_memory_profile_and_skill_writes():
    messages = [
        _call("a", "memory", action="add", target="memory", content="Eric uses pnpm"),
        _result("a", success=True, message="Entry added."),
        _call("b", "memory", target="user", operations=[
            {"action": "replace", "old_text": "lives in NY", "content": "lives in Boston"},
            {"action": "remove", "old_text": "likes tea"}]),
        _result("b", success=True, message="Applied."),
        _call("c", "skill_manage", action="patch", name="deploy", old_string="npm", new_string="pnpm"),
        _result("c", success=True, message="Patched."),
        _call("d", "skill_manage", action="write_file", name="deploy", file_path="references/ci.md"),
        _result("d", success=True, message="File written."),
    ]
    assert rc.changes_from(messages) == [
        {"area": "memory", "action": "added", "text": "Eric uses pnpm"},
        {"area": "user", "action": "changed", "text": "lives in Boston", "before": "lives in NY"},
        {"area": "user", "action": "removed", "text": "likes tea"},
        {"area": "skill", "action": "changed", "name": "deploy", "text": "pnpm", "before": "npm"},
        {"area": "skill", "action": "changed", "name": "deploy", "file": "references/ci.md"},
    ]


def test_leaves_out_failed_staged_inherited_and_other_tools():
    messages = [
        _call("old", "memory", action="add", content="from before"),
        _result("old", success=True),
        _call("f", "memory", action="add", content="refused"),
        _result("f", success=False, error="too long"),
        _call("s", "memory", action="add", content="waiting"),
        _result("s", success=True, staged=True),
        _call("t", "terminal", command="ls"),
        _result("t", success=True),
    ]
    prior = [{"role": "tool", "tool_call_id": "old", "content": "{}"}]
    assert rc.changes_from(messages, prior) == []


def test_skill_batches_count_only_what_hermes_applied():
    messages = [
        _call("b", "skill_manage", operations=[{"action": "create", "name": "a"}, {"action": "delete", "name": "b"}]),
        _result("b", success=True, operations_applied=True, results=[
            {"action": "create", "name": "a", "success": True},
            {"action": "delete", "name": "b", "success": False}]),
        _call("r", "skill_manage", operations=[{"action": "create", "name": "c"}]),
        _result("r", success=True, operations_applied=False, results=[{"action": "create", "name": "c", "success": True}]),
    ]
    assert rc.changes_from(messages) == [{"area": "skill", "action": "added", "name": "a"}]


def test_paths_name_the_file_each_change_landed_in(tmp_path):
    skill = tmp_path / "skills" / "ops" / "deploy"
    found = lambda name: {"path": skill} if name == "deploy" else None
    changes = rc.with_paths([
        {"area": "memory", "action": "added"},
        {"area": "user", "action": "removed"},
        {"area": "skill", "action": "changed", "name": "deploy"},
        {"area": "skill", "action": "changed", "name": "deploy", "file": "references/ci.md"},
        {"area": "skill", "action": "removed", "name": "deploy", "file": "references/old.md"},
        {"area": "skill", "action": "removed", "name": "gone"},
    ], tmp_path / "memories", found)
    assert [c.get("path") for c in changes] == [
        str(tmp_path / "memories" / "MEMORY.md"), str(tmp_path / "memories" / "USER.md"),
        str(skill / "SKILL.md"), str(skill / "references" / "ci.md"), str(skill / "SKILL.md"), None]
    assert changes[2]["folder"] == str(skill)


def test_store_keeps_reviews_per_chat_newest_first(tmp_path):
    clock = [1000.0]
    store = rc.ReviewChanges(tmp_path, now=lambda: clock[0])
    assert store.record("s1", ["Memory updated"], []) is None
    store.record("s1", ["Memory updated", "Memory updated", "Skill 'x' patched"], [{"area": "memory", "action": "added"}])
    clock[0] += 5
    store.record("s2", ["Memory updated"], [{"area": "user", "action": "added"}])
    clock[0] += 5
    store.record("s1", ["Memory updated"], [{"area": "skill", "action": "removed", "name": "x"}])
    reviews = store.for_sessions(["s1", "other"])
    assert [r["at"] for r in reviews] == [1010.0, 1000.0]
    assert reviews[1]["summary"] == "Memory updated · Skill 'x' patched"
    assert reviews[0]["changes"] == [{"area": "skill", "action": "removed", "name": "x"}]
    assert store.for_sessions([]) == []
    # A month on, the old ones go with the next review kept.
    clock[0] += rc.KEEP_S + 1
    # Past the month, a read leaves them out before any review comes.
    assert store.for_sessions(["s1"]) == []
    store.record("s3", [], [{"area": "memory", "action": "added"}])
    assert len(json.loads((tmp_path / rc.FILE_NAME).read_text())["reviews"]) == 1


def test_store_survives_a_damaged_file(tmp_path):
    (tmp_path / rc.FILE_NAME).write_text("{not json")
    store = rc.ReviewChanges(tmp_path)
    assert store.for_sessions(["s"]) == []
    (tmp_path / rc.FILE_NAME).write_text(json.dumps({"reviews": [
        {"session_id": "s", "at": 1, "changes": [{"area": "bad"}, {"area": "skill", "action": "added"}]},
        {"session_id": "s", "at": 2, "changes": [{"area": "memory", "action": "added", "text": 5}]}]}))
    store = rc.ReviewChanges(tmp_path, now=lambda: 10.0)
    assert store.for_sessions(["s"]) == [{"id": "", "at": 2, "summary": "", "changes": [{"area": "memory", "action": "added"}]}]


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    """Hermes' review, which sums up its actions on the review's thread."""
    background_review = types.ModuleType("agent.background_review")
    background_review.finish_background_review_run = lambda agent, run: None

    def summarize_background_review_actions(review_messages, prior_snapshot, notification_mode="on"):
        return [] if notification_mode == "off" else ["Memory updated"]

    def _run_review_in_thread(agent, messages_snapshot, prompt, **kwargs):
        # Resolved off the module, as Hermes' own call is.
        agent.published = background_review.summarize_background_review_actions(
            agent.review_messages, messages_snapshot, notification_mode=agent.memory_notifications)

    background_review._run_review_in_thread = _run_review_in_thread
    background_review.summarize_background_review_actions = summarize_background_review_actions
    agent_package = types.ModuleType("agent")
    agent_package.background_review = background_review
    monkeypatch.setitem(sys.modules, "agent", agent_package)
    monkeypatch.setitem(sys.modules, "agent.background_review", background_review)
    server = types.ModuleType("tui_gateway.server")
    server._sessions, server._sessions_lock, server._hermes_home = {}, threading.RLock(), None
    monkeypatch.setitem(sys.modules, "tui_gateway.server", server)
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: tmp_path
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    for name in ("conduit_push_review_notice_wrappers", "conduit_push_review_summary_wrappers"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = _load("conduit_review_notices_changes", "review_notices.py")
    monkeypatch.setattr(module, "_fenced", lambda agent, args, kwargs: (args, kwargs))
    assert module.install()
    yield types.SimpleNamespace(module=module, review=background_review, home=tmp_path, own=summarize_background_review_actions)
    module.uninstall()


class Agent:
    def __init__(self, mode="on"):
        self.memory_notifications = mode
        self.session_id = "chat-1"
        self.review_messages = [_call("a", "memory", action="add", content="Eric uses pnpm"),
                                _result("a", success=True, message="Entry added.")]


def test_a_review_keeps_what_it_changed_for_its_chat(hermes):
    agent = Agent()
    hermes.review._run_review_in_thread(agent, [], "prompt")
    assert agent.published == ["Memory updated"]
    [review] = rc.ReviewChanges(hermes.home).for_sessions(["chat-1"])
    assert review["summary"] == "Memory updated"
    assert review["changes"] == [{"area": "memory", "action": "added", "text": "Eric uses pnpm",
                                  "path": str(hermes.home / "memories" / "MEMORY.md")}]


def test_a_review_that_shows_nothing_keeps_nothing(hermes):
    hermes.review._run_review_in_thread(Agent("off"), [], "prompt")
    assert rc.ReviewChanges(hermes.home).for_sessions(["chat-1"]) == []
    # Hermes' summary outside a review thread is left alone too.
    assert hermes.review.summarize_background_review_actions([], []) == ["Memory updated"]
    assert rc.ReviewChanges(hermes.home).for_sessions([""]) == []


def test_a_review_another_load_sums_up_is_kept(hermes, monkeypatch):
    # A second load (another profile's) puts its wrapper on while the review runs.
    second = _load("conduit_review_notices_changes_2", "review_notices.py")
    monkeypatch.setattr(second, "_fenced", lambda agent, args, kwargs: (args, kwargs))
    assert second._reviewing is hermes.module._reviewing
    second.install()
    try:
        hermes.review._run_review_in_thread(Agent(), [], "prompt")
        assert len(rc.ReviewChanges(hermes.home).for_sessions(["chat-1"])) == 1
    finally:
        second.uninstall()


def test_uninstall_puts_hermes_summary_back(hermes):
    assert hermes.review.summarize_background_review_actions is not hermes.own
    hermes.module.uninstall()
    assert hermes.review.summarize_background_review_actions is hermes.own


def test_a_holder_published_without_its_local_is_shared(monkeypatch):
    # Plugin 0.271.0 published the holder before attaching the local; a load importing then shares one all the same.
    name = "conduit_push_reviewing_agent"
    monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    first = _load("conduit_review_notices_bare_1", "review_notices.py")
    second = _load("conduit_review_notices_bare_2", "review_notices.py")
    assert isinstance(first._reviewing, threading.local)
    assert second._reviewing is first._reviewing is sys.modules[name].local
