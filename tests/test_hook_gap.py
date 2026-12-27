"""The plugin's rules hold while Hermes reloads its plugins (hook_gap, notifier#1982)."""
import contextvars
import json
import sqlite3
import sys
import threading
import time
import types

import pytest

from test_guest_owner_chats import CHAT, TURN, _call, asked, gateway  # noqa: F401
from test_guest_rules import _blocked, home, ledger  # noqa: F401
from test_guest_shared_turns import _admit, _forget, _starts  # noqa: F401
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


def _load(manager, rule, refuse=lambda **kwargs: {"action": "block", "message": "gone"},
          unchecked=lambda **kwargs: "unchecked", gone={}):
    def load():
        assert gap.install(types.SimpleNamespace(_manager=manager), refuse, unchecked, gone)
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


def test_what_a_guests_turn_needs_is_asked_while_the_plugin_is_gone(hermes):
    asked_ = []
    gone = {name: lambda _name=name, **kwargs: asked_.append(_name) or (
        "no" if _name == "transform_tool_result" else None) for name in ("pre_approval_request", "transform_tool_result")}
    _load(hermes, lambda **kwargs: None, gone=gone)()
    assert hermes.invoke_hook("pre_approval_request") == [] and not asked_  # its own rules are there
    hermes.reload(lambda: None)
    assert hermes.invoke_hook("pre_approval_request") == [] and hermes.invoke_hook("transform_tool_result") == ["no"]
    assert hermes.invoke_hook("subagent_stop") == [] and asked_ == ["pre_approval_request", "transform_tool_result"]
    # A profile with an older copy of the plugin left nothing to ask.
    delattr(hermes, gap._GONE)
    assert hermes.invoke_hook("pre_approval_request") == [] and len(asked_) == 2
    assert hermes.invoke_hook("pre_tool_call", tool_name="a") == [{"action": "block", "message": "gone"}]


@pytest.mark.parametrize("order", ["first", "last"])
def test_what_a_search_leaves_out_stays_out_with_another_plugin_that_answers(hermes, order):
    def search(**kwargs):
        return "failed" if kwargs["tool_name"] == "session_search" else None
    _load(hermes, lambda **kwargs: None, unchecked=search, gone={"transform_tool_result": search})()
    own, other = gap.held(lambda **kwargs: "filtered"), lambda **kwargs: "as it was"
    hermes._hooks["transform_tool_result"] = [other, own] if order == "first" else [own, other]
    assert hermes.invoke_hook("transform_tool_result", tool_name="session_search")[0] == "filtered"
    # Any other result keeps the order the plugins are in.
    assert hermes.invoke_hook("transform_tool_result", tool_name="x")[0] == ("as it was" if order == "first" else "filtered")
    # Nothing to take out: the other plugin's say.
    hermes._hooks["transform_tool_result"] = [other, gap.held(lambda **kwargs: None)]
    assert hermes.invoke_hook("transform_tool_result", tool_name="session_search") == ["as it was"]
    # And with this plugin gone.
    hermes._hooks["transform_tool_result"] = [other]
    assert hermes.invoke_hook("transform_tool_result", tool_name="session_search")[0] == "failed"
    assert hermes.invoke_hook("transform_tool_result", tool_name="x") == ["as it was"]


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
    assert not gap.install(types.SimpleNamespace(), lambda **kwargs: None, lambda **kwargs: None, {})


BLOCK = {"action": "block", "message": "timed out or is still running"}


def test_a_rule_hermes_passed_over_isnt_asked_again(hermes, monkeypatch):
    """notifier#2005: after a timeout Hermes blocks the call itself, and asking again ran the slow rule on every call."""
    asked_ = []
    monkeypatch.setattr(type(hermes), "invoke_hook",
                        lambda self, hook_name, **kwargs: [BLOCK] if hook_name == "pre_tool_call" else [])
    _load(hermes, lambda **kwargs: asked_.append("tool"))()
    hermes._hooks["pre_llm_call"] = [gap.held(lambda **kwargs: asked_.append("llm"))]
    hermes._hooks["transform_tool_result"] = [gap.held(lambda **kwargs: asked_.append("result"))]
    assert hermes.invoke_hook("pre_tool_call", tool_name="a") == [BLOCK]
    assert hermes.invoke_hook("transform_tool_result") == ["unchecked"]
    assert asked_ == []
    # A turn's start is another turn's each time: asked once, for a room's rules and whether a guest may write.
    hermes.invoke_hook("pre_llm_call")
    assert asked_ == ["llm"]


def test_a_turns_start_asked_late_is_waited_for_so_long(hermes, monkeypatch):
    go, where = threading.Event(), contextvars.ContextVar("where", default="")
    monkeypatch.setattr(type(hermes), "invoke_hook", lambda self, hook_name, **kwargs: [])
    monkeypatch.setattr(gap, "LATE_S", 0.05)
    _load(hermes, lambda **kwargs: None)()
    where.set("this turn")
    hermes._hooks["pre_llm_call"] = [gap.held(lambda **kwargs: {"context": where.get()})]
    assert hermes.invoke_hook("pre_llm_call") == [{"context": "this turn"}]
    hermes._hooks["pre_llm_call"] = [gap.held(lambda **kwargs: go.wait(5) and {"context": "late"})]
    assert hermes.invoke_hook("pre_llm_call") == []
    go.set()

    def broken(**kwargs):
        raise RuntimeError("no")
    hermes._hooks["pre_llm_call"] = [gap.held(broken)]
    assert hermes.invoke_hook("pre_llm_call") == []


def test_a_profile_with_an_older_copy_still_has_its_search_checked(hermes, monkeypatch):
    """The guard serves every profile in the process, and an older copy left it nothing to answer with."""
    monkeypatch.setattr(type(hermes), "invoke_hook", lambda self, hook_name, **kwargs: [])
    _load(hermes, lambda **kwargs: None)()
    delattr(hermes, gap._UNCHECKED)
    hermes._hooks["transform_tool_result"] = [gap.held(lambda **kwargs: "filtered")]
    assert hermes.invoke_hook("transform_tool_result") == ["filtered"]


def test_a_call_nobody_blocked_is_asked_even_with_the_rules_in_place(hermes, monkeypatch):
    """Only a block settles a tool call: "approve", or a block Hermes ignores for want of a message, doesn't."""
    for results in ([], [{"action": "approve", "message": "ok?"}], [{"action": "block"}], [{"action": "block", "message": ""}]):
        gap.uninstall(hermes)
        monkeypatch.setattr(type(hermes), "invoke_hook", lambda self, hook_name, _=results, **kwargs: list(_))
        hermes._hooks.clear()
        _load(hermes, lambda **kwargs: {"action": "block", "message": "no"})()
        assert hermes.invoke_hook("pre_tool_call", tool_name="a") == [*results, {"action": "block", "message": "no"}]


@pytest.mark.parametrize("name", ["pre_llm_call", "transform_tool_result"])
def test_a_reload_that_starts_under_a_call_is_still_a_gap(hermes, name):
    """The rules were there as the call began and are again after it, but not when Hermes looked."""
    asked_ = []

    def load(which):
        def again():
            _load(hermes, lambda **kwargs: None)()
            hermes._hooks[name] = [gap.held(lambda **kwargs: asked_.append(which) or which)]
        return again
    load("old")()
    own = type(hermes).invoke_hook.__wrapped__
    hooks = hermes._hooks

    class Emptied(dict):
        def get(self, key, default=None):  # Hermes' look, after the guard's: the reload runs in between
            looks.append(key)
            if len(looks) == 2:
                hermes._hooks = hooks
                hermes.reload(load("new"))
                return ()
            return super().get(key, default)
    looks = []
    hermes._hooks = Emptied(hooks)
    assert hermes.invoke_hook(name) == ["new"] and asked_ == ["new"] and own is not None


def test_a_search_whose_check_hermes_didnt_wait_for_isnt_let_through(hermes, monkeypatch):
    go, late = threading.Event(), []

    def gives_up(self, hook_name, **kwargs):
        # As Hermes does: the callback on a thread of its own with this call's context, left running.
        for callback in self._hooks.get(hook_name, ()):
            context = contextvars.copy_context()
            thread = threading.Thread(target=lambda c=callback: context.run(c, **kwargs), daemon=True)
            thread.start()
            thread.join(kwargs["wait"])
        return []
    monkeypatch.setattr(type(hermes), "invoke_hook", gives_up)
    _load(hermes, lambda **kwargs: None)()
    hermes._hooks["transform_tool_result"] = [gap.held(lambda **kwargs: late.append(1) or go.wait(5) and "filtered")]
    assert hermes.invoke_hook("transform_tool_result", wait=0.05) == ["unchecked"] and late == [1]
    go.set()  # one that ends as Hermes gives up on it: its own answer, not a failed search
    assert hermes.invoke_hook("transform_tool_result", wait=5) == ["filtered"]
    hermes._hooks["transform_tool_result"] = [gap.held(lambda **kwargs: None)]
    assert hermes.invoke_hook("transform_tool_result", wait=5) == []


def test_a_checked_result_is_left_as_hermes_has_it(hermes):
    _load(hermes, lambda **kwargs: None, unchecked=lambda **kwargs: None)()  # any but a past-chat search
    hermes._hooks["transform_tool_result"] = [lambda **kwargs: "another plugin's", gap.held(lambda **kwargs: "filtered")]
    assert hermes.invoke_hook("transform_tool_result") == ["another plugin's", "filtered"]


def test_an_older_versions_guard_is_replaced_without_a_restart(hermes):
    own = type(hermes).invoke_hook
    _load(hermes, lambda **kwargs: None)()
    older = type(hermes).invoke_hook
    setattr(older, "__conduit_hook_gap__", True)
    _load(hermes, lambda **kwargs: None)()
    newer = type(hermes).invoke_hook
    assert newer is not older and newer.__wrapped__ is own
    # An older version's callback, in a profile with a copy of its own, says only that it was asked.
    def old(**kwargs):
        gap._shared().ran.get().append(old)
    hermes._hooks["transform_tool_result"] = [old]
    assert hermes.invoke_hook("transform_tool_result") == []


def test_a_search_that_wasnt_checked_fails_and_other_results_go_on():
    # Without a room's name in it, a hit can still be a room's helper: only the store tells.
    answer = json.loads(plugin._search_unchecked(tool_name="session_search", result='{"results": []}'))
    assert answer == {"success": False, "error": plugin.room_rules.SEARCH_FAILED}
    assert plugin._search_unchecked(tool_name="terminal", result="x") is None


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


def test_with_the_plugin_gone_the_owners_turn_is_read_about_once(home, asked, monkeypatch):  # noqa: F811
    with sqlite3.connect(home / "state.db") as db:
        db.execute("UPDATE session_admissions SET status='terminal'")
    _admit(home, CHAT, "uid:0", request="typed-1")
    ledger_, reads = sys.modules[gap.__package__ + ".guest_ledger"], []
    for module, name in ((plugin.guest_admissions, "sender"), (ledger_, "live_for_hooks")):
        monkeypatch.setattr(module, name, lambda *args, _own=getattr(module, name), _name=name: (
            reads.append(_name), _own(*args))[1])
    ask = dict(session_id=CHAT, turn_id="t-2", args={}, task_id="", tool_call_id="c")
    plugin._start_without_rules(session_id=CHAT, turn_id="t-2")
    assert [plugin._refuse_guests(tool_name=tool, **ask) for tool in ("terminal", "skills_list", "terminal")] == [None] * 3
    assert reads == ["sender"]


def test_with_the_plugin_gone_a_private_guests_chat_still_teaches_the_bot_nothing(home, asked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(plugin, "_guest_sandbox", lambda kwargs, **_: plugin.guest_rules.PRIVATE_CHAT)
    plugin._note_sender("t-o", ("owner", ""))
    ask = dict(session_id=CHAT, turn_id="t-o", args={}, task_id="", tool_call_id="c")
    assert _blocked(plugin._refuse_guests(tool_name="memory", **ask))
    assert plugin._refuse_guests(tool_name="terminal", **ask) is None


@pytest.mark.parametrize("route,found,fork,asks", [
    ("hold", True, False, True), ("hold", False, False, False), ("guest", True, True, False), ("owner", False, False, False)])
def test_with_the_plugin_gone_an_approval_is_put_to_a_guest_its_call_was_found_to_be(monkeypatch, route, found, fork, asks):
    asked_ = []
    monkeypatch.setattr(plugin, "_approval_route", lambda kwargs: (route, ()))
    monkeypatch.setattr(plugin, "_ask_the_guest", asked_.append)
    monkeypatch.setattr(plugin.forks, "inside", lambda: fork)
    monkeypatch.setattr(plugin, "_guest_calls", {"t-1": "turn-1"} if found else {})
    plugin._approval_without_rules(surface="gateway", turn_id="t-1")
    assert bool(asked_) is asks


@pytest.mark.parametrize("who", ["guest", "owner", "unread"])
def test_with_the_plugin_gone_a_search_answers_the_owner_alone(home, asked, monkeypatch, who):  # noqa: F811
    _starts(CHAT, "t-1")
    if who == "owner":
        plugin._note_sender("t-1", ("owner", ""))
        plugin._owner_chat_turns.clear()
    elif who == "unread":
        monkeypatch.setattr(plugin, "_refuse_guests", lambda **kwargs: (_ for _ in ()).throw(OSError("store")))
    call = dict(session_id=CHAT, turn_id="t-1", args={}, task_id="", tool_call_id="c", result="x")
    answer = plugin._search_without_rules(tool_name="session_search", **call)
    assert (answer is None) is (who == "owner")
    assert plugin._search_without_rules(tool_name="terminal", **call) is None


def test_a_helper_an_earlier_load_couldnt_place_stays_held(asked):
    plugin._child_guest_turns["kid"] = object()
    try:
        assert plugin._guest_child_turn(["kid"]) is plugin.guest_rules.UNKNOWN
    finally:
        plugin._child_guest_turns.clear()
