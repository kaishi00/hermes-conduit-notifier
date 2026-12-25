"""The plugin's rules hold while Hermes reloads its plugins (hook_gap, notifier#1982)."""
import sys
import threading
import time
import types

import pytest

from test_guest_owner_chats import CHAT, TURN, _call, asked, gateway  # noqa: F401
from test_guest_rules import _blocked, home, ledger  # noqa: F401
from test_guest_shared_turns import _forget, _starts  # noqa: F401
from test_turn_end_pushes import plugin, pushed  # noqa: F401

gap = plugin.hook_gap


@pytest.fixture
def hermes(monkeypatch):
    """Hermes' plugin manager as far as its hooks go: ``reload`` empties them, then loads again."""
    class PluginManager:
        def __init__(self):
            self._hooks, self._discovery_lock = {}, threading.RLock()

        def invoke_hook(self, hook_name, **kwargs):
            return [result for callback in list(self._hooks.get(hook_name, ()))
                    if (result := callback(**kwargs)) is not None]

        def has_hook(self, hook_name):
            return bool(self._hooks.get(hook_name))

        def reload(self, load, hold=None):
            with self._discovery_lock:
                self._hooks.clear()
                if hold is not None:
                    hold()
                load()

    module = types.ModuleType(gap.PLUGINS)
    module.PluginManager = PluginManager
    manager = PluginManager()
    module.get_plugin_manager = lambda: manager
    monkeypatch.setitem(sys.modules, gap.PLUGINS, module)
    yield manager
    gap.uninstall(manager)


def _load(manager, rule, refuse=lambda **kwargs: {"action": "block", "message": "gone"}):
    def load():
        assert gap.install(types.SimpleNamespace(_manager=manager), refuse)
        manager._hooks.setdefault("pre_tool_call", []).append(gap.held(rule))
        manager._hooks.setdefault("pre_llm_call", []).append(gap.held(lambda **kwargs: None))
        manager._hooks.setdefault("pre_approval_request", []).append(gap.held(lambda **kwargs: None))
    return load


def test_a_call_in_the_middle_of_a_reload_waits_and_is_asked(hermes):
    asked_ = []
    load = _load(hermes, lambda **kwargs: asked_.append(kwargs["tool_name"]) or {"action": "block", "message": "no"})
    load()
    assert hermes.invoke_hook("pre_tool_call", tool_name="a") == [{"action": "block", "message": "no"}]
    emptied, go = threading.Event(), threading.Event()
    reload = threading.Thread(target=hermes.reload, args=(load, lambda: (emptied.set(), go.wait(5))), daemon=True)
    reload.start()
    assert emptied.wait(5) and hermes.has_hook("pre_tool_call")
    answers = []
    call = threading.Thread(target=lambda: answers.append(hermes.invoke_hook("pre_tool_call", tool_name="b")), daemon=True)
    call.start()
    time.sleep(0.1)
    assert not answers
    go.set()
    call.join(5)
    assert answers == [[{"action": "block", "message": "no"}]] and asked_ == ["a", "b"]  # each asked once


def test_a_plugin_that_doesnt_come_back_leaves_its_refusal(hermes, monkeypatch):
    monkeypatch.setattr(gap, "WAIT_S", 0.05)
    _load(hermes, lambda **kwargs: None)()
    hermes.reload(lambda: None)
    assert hermes.invoke_hook("pre_tool_call", tool_name="a") == [{"action": "block", "message": "gone"}]
    assert not gap.watching()  # so no guest's message is taken into the owner's chats
    assert hermes.invoke_hook("pre_llm_call") == [] and hermes.invoke_hook("post_tool_call") == []
    # A reload that hangs isn't waited for forever.
    stuck, go = threading.Event(), threading.Event()
    threading.Thread(target=hermes.reload, args=(lambda: None, lambda: (stuck.set(), go.wait(5))), daemon=True).start()
    assert stuck.wait(5)
    assert hermes.invoke_hook("pre_tool_call", tool_name="a") == [{"action": "block", "message": "gone"}]
    go.set()


def test_a_late_rule_that_fails_blocks(hermes):
    def broken(**kwargs):
        raise OSError("store")
    _load(hermes, broken)()
    assert gap._asked_late(hermes, "pre_tool_call", {})[0]["action"] == "block"


def test_other_hooks_and_a_manager_without_the_plugin_are_hermes_own(hermes):
    other = type(hermes)()
    _load(hermes, lambda **kwargs: None)()
    assert other.invoke_hook("pre_tool_call") == [] and not other.has_hook("pre_tool_call")
    assert not hermes.has_hook("post_llm_call") and gap.watching()
    # A second load uses the guard that's there.
    guard = type(hermes).invoke_hook
    _load(hermes, lambda **kwargs: None)()
    assert type(hermes).invoke_hook is guard and not getattr(guard.__wrapped__, "__conduit_hook_gap__", False)
    assert not gap.install(types.SimpleNamespace(), lambda **kwargs: None)


def test_every_hook_that_carries_a_rule_is_held():
    source = open(plugin.__file__, encoding="utf-8").read()
    for name in gap.HOOKS:
        assert f'ctx.register_hook("{name}", hook_gap.held(' in source, name


def test_with_the_plugin_gone_nothing_in_a_guests_turn_runs_and_the_owners_does(home, asked):  # noqa: F811
    _starts(CHAT, "t-1")
    ask = dict(session_id=CHAT, tool_name="web_search", args={}, task_id="", tool_call_id="c")
    assert not _blocked(_call("web_search")) and _blocked(plugin._refuse_guests(turn_id="t-1", **ask))
    plugin._note_sender("t-owner", ("owner", ""))
    assert plugin._refuse_guests(turn_id="t-owner", **ask) is None


def test_a_helper_an_earlier_load_couldnt_place_stays_held(asked):
    plugin._child_guest_turns["kid"] = object()
    try:
        assert plugin._guest_child_turn(["kid"]) is plugin.guest_rules.UNKNOWN
    finally:
        plugin._child_guest_turns.clear()
