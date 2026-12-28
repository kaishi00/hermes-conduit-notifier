"""Every copy of tool_dispatch.py in a process shares one inner-call flag: the
dashboard and a by-path load make copies of their own, and the plugin's hook
must see a call any of them marked (#1437's review)."""
import importlib.util
import pathlib
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _copy(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tool_dispatch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_call_one_copy_marks_inner_is_inner_to_every_copy(monkeypatch):
    first, second = _copy("tool_dispatch_copy_a"), _copy("tool_dispatch_copy_b")
    seen = []
    calls = types.ModuleType("tools.calls")
    calls.handle_function_call = lambda name, args, **ids: seen.append((name, second.inner())) or "{}"
    monkeypatch.setitem(sys.modules, "tools.calls", calls)
    first.run("web_search", {"query": "q"}, own_rules=False)
    first.run("web_search", {"query": "q"})
    assert seen == [("web_search", True), ("web_search", False)]
    assert not second.inner()


def test_a_call_inside_a_tool_call_is_in_its_turn(monkeypatch):
    dispatch = _copy("tool_dispatch_turns")
    seen = []
    monkeypatch.setattr(dispatch, "dispatcher", lambda: lambda name, args, **ids: seen.append(ids))
    dispatch.note_turn("chat-1", "task-1", "turn-1")
    dispatch.run("cronjob_manage", {}, session_id="chat-1", own_rules=False)
    dispatch.run("cronjob_manage", {}, session_id="chat-2", own_rules=False)
    dispatch.run("cronjob_manage", {}, session_id="chat-1", turn_id="turn-9", own_rules=False)
    dispatch.run("conduit_show", {}, session_id="chat-1")
    dispatch.note_turn("chat-1", "task-1", "")
    dispatch.run("cronjob_manage", {}, session_id="chat-1", own_rules=False)
    assert [ids.get("turn_id") for ids in seen] == ["turn-1", None, "turn-9", None, None]
