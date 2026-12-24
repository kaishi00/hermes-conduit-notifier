"""One notice per turn: a failed turn's error text isn't a reply, and a
subagent that ends inside its parent's turn is part of that reply."""
import json
import os
import importlib.util
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "tools.clarify_tool" not in sys.modules:
    _tools = sys.modules.setdefault("tools", types.ModuleType("tools"))
    _tools.__path__ = getattr(_tools, "__path__", [])
    _clarify_tool = types.ModuleType("tools.clarify_tool")

    def _strip_recommended(text):
        # Same semantics as test_clarify_loop's stub, whichever module loads first.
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


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


plugin = _load("conduit_push.__init__", ROOT / "__init__.py")
events = sys.modules["conduit_push.events"]


@pytest.fixture
def pushed(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(plugin.calls, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *args, **kwargs: False)
    monkeypatch.setattr(plugin, "_desktop_watched", lambda session_id, started: False)
    monkeypatch.setattr(plugin, "_session_title", lambda session_id: "")
    monkeypatch.setattr(plugin, "_titled", lambda title, session_id: title)
    monkeypatch.setattr(plugin, "_later", lambda delay, work: None)
    monkeypatch.setattr(plugin, "_pending_ready", {})
    monkeypatch.setattr(plugin, "_parent_turns", {})
    monkeypatch.setattr(plugin, "_routing_turns", {})
    sent = []
    monkeypatch.setattr(plugin, "enqueue", sent.append)
    return sent


def _types(sent):
    return [event["type"] for event in sent]


def test_a_finished_turn_sends_its_reply_when_it_ends(pushed):
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="**Done**, see [log](https://x/1).")
    assert pushed == [], "the reply waits for the turn's end"
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    [event] = pushed
    assert event["type"] == "response.ready"
    assert event["body"] == "Done, see log."


def test_a_failed_turn_sends_only_its_failure(pushed):
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="The provider returned an error.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=False, failed=True, interrupted=False)
    assert _types(pushed) == ["turn.failed"]


def test_an_older_hermes_without_failed_counts_an_unfinished_turn_failed(pushed):
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Error.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=False, interrupted=False)
    assert _types(pushed) == ["turn.failed"]


# A member's hidden chat for a room someone else hosts (room_rules.ROOM_SESSION_ID).
REMOTE_ROOM = "room_" + "0123456789abcdef" * 2


def test_a_turn_in_a_room_someone_else_hosts_sends_no_reply(pushed):
    # The room shows it, on its home's side: the hidden chat it's named by isn't one the phone opens.
    plugin._post_llm_call(session_id=REMOTE_ROOM, turn_id="t", assistant_response="Lions at 3.")
    plugin._on_session_end(session_id=REMOTE_ROOM, turn_id="t", completed=True, failed=False, interrupted=False)
    assert pushed == []


def test_a_failed_turn_in_a_room_someone_else_hosts_sends_no_failure(pushed, monkeypatch):
    alerts = []
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *args, **kwargs: alerts.append(args) or False)
    plugin._post_llm_call(session_id=REMOTE_ROOM, turn_id="t", assistant_response="The provider returned an error.")
    plugin._on_session_end(session_id=REMOTE_ROOM, turn_id="t", completed=False, failed=True, interrupted=False)
    assert pushed == [] and alerts == [], "nor an alert call"


def test_a_turn_in_a_room_this_hermes_hosts_still_notifies(pushed, monkeypatch):
    hosted = plugin.room_rules.RoomTurn(room_id="conduit-1", side="home", with_others=True, session_id="s")
    monkeypatch.setattr(plugin.room_rules, "room_turn", lambda session_id, home: hosted)
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Done.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready"]


def _hosted_room(monkeypatch, name="Zoo trip"):
    hosted = plugin.room_rules.RoomTurn(room_id="conduit-1", side="home", with_others=False, session_id="s")
    monkeypatch.setattr(plugin.room_rules, "room_turn", lambda session_id, home: hosted)
    monkeypatch.setattr(plugin.room_rules, "room_name", lambda room_id, home=None: name)
    monkeypatch.setattr(plugin, "_session_title", lambda session_id: "Group: conduit-1")


def test_a_reply_in_a_room_this_hermes_hosts_opens_the_room_under_its_name(pushed, monkeypatch):
    # hermes-conduit#2064: the hidden chat the bot answered in isn't one to open.
    _hosted_room(monkeypatch)
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Lions at 3.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    [event] = pushed
    assert event["room"] == {"id": "conduit-1"}
    assert event["session_id"] == "s", "an app that knows no rooms still opens the chat"
    assert (event["title"], event["session_title"]) == ("Zoo trip", "Zoo trip")


def test_a_failure_in_a_room_this_hermes_hosts_opens_the_room_too(pushed, monkeypatch):
    _hosted_room(monkeypatch)
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="The provider returned an error.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=False, failed=True, interrupted=False)
    [event] = pushed
    assert event["type"] == "turn.failed" and event["room"] == {"id": "conduit-1"}
    assert (event["title"], event["session_title"]) == ("Turn failed · Zoo trip", "Zoo trip")


def test_a_hosted_room_whose_name_cant_be_read_keeps_the_chats_title(pushed, monkeypatch):
    _hosted_room(monkeypatch, name="")
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Lions at 3.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    [event] = pushed
    assert event["room"] == {"id": "conduit-1"} and event["session_title"] == "Group: conduit-1"


def test_a_legacy_desktop_group_and_an_ordinary_chat_carry_no_room(pushed, monkeypatch):
    legacy = plugin.room_rules.RoomTurn(room_id="", side="home", with_others=False, session_id="s")
    monkeypatch.setattr(plugin.room_rules, "room_turn", lambda session_id, home: legacy)
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Done.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    monkeypatch.setattr(plugin.room_rules, "room_turn", lambda session_id, home: None)
    plugin._post_llm_call(session_id="c", turn_id="t", assistant_response="Done.")
    plugin._on_session_end(session_id="c", turn_id="t", completed=True, failed=False, interrupted=False)
    assert [event.get("room") for event in pushed] == [None, None]


def test_a_turn_whose_room_cant_be_told_still_notifies(pushed, monkeypatch):
    def unread(session_id, home):
        raise plugin.room_rules.SessionStoreError("couldn't read session s")

    monkeypatch.setattr(plugin.room_rules, "room_turn", unread)
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="The provider returned an error.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=False, failed=True, interrupted=False)
    assert _types(pushed) == ["turn.failed"]


def test_a_turn_stopped_at_the_step_limit_still_answered(pushed):
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="I ran out of steps; here's where I got.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=False, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready"]


def test_a_reply_whose_turn_end_never_comes_goes_out_after_the_grace(pushed, monkeypatch):
    later = []
    monkeypatch.setattr(plugin, "_later", lambda delay, work: later.append((delay, work)))
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Done.")
    [(delay, work)] = later
    assert delay == plugin.READY_GRACE_S
    work()
    assert _types(pushed) == ["response.ready"]
    # The late end finds nothing held, so nothing goes out twice.
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    work()
    assert _types(pushed) == ["response.ready"]


def test_a_pulse_turn_whose_end_never_comes_ends_no_live_activity(pushed, monkeypatch):
    later, ended = [], []
    monkeypatch.setattr(plugin, "_later", lambda delay, work: later.append((delay, work)))
    monkeypatch.setattr(plugin.pulse, "is_pulse_turn", lambda session_id, turn_id: True)
    monkeypatch.setattr(plugin.live_activity.reporter, "turn_ended", lambda *args: ended.append(args))
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="1 item.")
    [(_, work)] = later
    work()
    assert pushed == [] and ended == []


def test_held_replies_are_per_chat(pushed):
    plugin._post_llm_call(session_id="a", turn_id="t", assistant_response="For A.")
    plugin._post_llm_call(session_id="b", turn_id="t", assistant_response="For B.")
    plugin._on_session_end(session_id="b", turn_id="t", completed=False, failed=True, interrupted=False)
    plugin._on_session_end(session_id="a", turn_id="t", completed=True, failed=False, interrupted=False)
    assert [(event["type"], event.get("body")) for event in pushed] == [
        ("turn.failed", None), ("response.ready", "For A.")]


def test_the_grace_timer_stops_once_the_turn_ends(pushed, monkeypatch):
    class Timer:
        cancelled = False

        def cancel(self):
            self.cancelled = True

    timer = Timer()
    monkeypatch.setattr(plugin, "_later", lambda delay, work: timer)
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Done.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    assert timer.cancelled


def test_too_many_held_replies_send_the_oldest(pushed, monkeypatch):
    monkeypatch.setattr(plugin, "MAX_TURN_STARTS", 2)
    for turn in ("t1", "t2", "t3"):
        plugin._post_llm_call(session_id="s", turn_id=turn, assistant_response=turn)
    assert [event["body"] for event in pushed] == ["t1"]


def test_an_end_without_its_turn_id_settles_the_chats_held_reply(pushed):
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Error text.")
    plugin._on_session_end(session_id="s", completed=False, failed=True, interrupted=False)
    assert _types(pushed) == ["turn.failed"]
    assert plugin._pending_ready == {}


def test_a_turn_reported_twice_keeps_one_timer(pushed, monkeypatch):
    class Timer:
        cancelled = False

        def cancel(self):
            self.cancelled = True

    timers = []
    monkeypatch.setattr(plugin, "_later", lambda delay, work: timers.append(Timer()) or timers[-1])
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="First.")
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Second.")
    assert timers[0].cancelled and not timers[1].cancelled
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    assert [event["body"] for event in pushed] == ["Second."]


def test_a_turn_without_an_id_pushes_at_once(pushed):
    plugin._post_llm_call(session_id="s", assistant_response="Done.")
    assert _types(pushed) == ["response.ready"]


def _subagent(parent="p", parent_turn="t", child="c"):
    plugin._subagent_start(child_session_id=child)
    plugin._subagent_stop(parent_session_id=parent, parent_turn_id=parent_turn, child_session_id=child,
                          child_summary="Found **three** results.", child_status="completed")


def test_a_subagent_inside_its_parents_turn_sends_nothing(pushed):
    plugin._pre_llm_call(session_id="p", turn_id="t")
    _subagent()
    _subagent(child="c2")
    assert pushed == []
    plugin._post_llm_call(session_id="p", turn_id="t", assistant_response="All three agree.")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready"]


def test_a_background_task_that_outlives_its_turn_notifies(pushed):
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    _subagent()
    [event] = pushed
    assert event["type"] == "background_task.finished"
    assert event["body"] == "Found three results."
    # It ends during a later turn of the same chat: still its own news.
    pushed.clear()
    plugin._pre_llm_call(session_id="p", turn_id="t2")
    _subagent(child="c3")
    assert _types(pushed) == ["background_task.finished"]


@pytest.mark.parametrize("status, label, body", [
    ("completed", "background_task.finished", None),
    (None, "background_task.finished", None),
    ("failed", None, "A delegated task failed."),
    ("timeout", None, "A delegated task timeout."),
])
def test_a_summaryless_background_task_lets_the_phone_word_only_a_finish(pushed, status, label, body):
    # Conduit writes a finish's title and line in its own language (#1144);
    # any other ending keeps the host's words, which say how it ended.
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    plugin._subagent_start(child_session_id="c")
    plugin._subagent_stop(parent_session_id="p", parent_turn_id="t", child_session_id="c",
                          **({"child_status": status} if status else {}))
    [event] = pushed
    assert event.get("title_label") == label
    assert event.get("body") == body


def test_a_subagent_without_a_parent_turn_id_notifies(pushed):
    plugin._pre_llm_call(session_id="p", turn_id="t")
    _subagent(parent_turn="")
    assert _types(pushed) == ["background_task.finished"]


def test_a_nested_subagent_sends_nothing(pushed):
    plugin._subagent_start(child_session_id="p-child")
    try:
        _subagent(parent="p-child")
    finally:
        plugin._child_sessions.discard("p-child")
    assert pushed == []


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    """Hermes' session store, with a writer for its lineage columns."""
    import sqlite3

    monkeypatch.setattr(plugin, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(plugin, "_not_child_lineage", set())
    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, end_reason TEXT)")

    def add(session_id, parent=None, end_reason=None):
        db.execute("INSERT INTO sessions VALUES (?, ?, ?)", (session_id, parent, end_reason))
        db.commit()

    yield add
    db.close()
    plugin._child_sessions.clear()
    plugin._compacted_children.clear()


@pytest.fixture(autouse=True)
def no_delegation_flag(monkeypatch):
    """This Hermes has no delegation flag unless a test sets one."""
    monkeypatch.setattr(plugin, "_delegated_child_check", False)


@pytest.fixture
def delegation_flag(monkeypatch):
    state = {"set": False}
    monkeypatch.setattr(plugin, "_delegated_child_check", lambda: state["set"])
    return state


def test_the_delegation_flag_marks_the_running_session_a_child(delegation_flag):
    health = sys.modules["conduit_push.health_tool"]
    delegation_flag["set"] = True
    assert health._handle({"action": "overview"}, "rotated", plugin._is_child, None)["error"] == "subagent"
    delegation_flag["set"] = False
    assert not plugin._is_child("rotated")


def test_a_background_task_ending_inside_its_childs_run_still_notifies(pushed, delegation_flag):
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    delegation_flag["set"] = True
    _subagent()
    assert _types(pushed) == ["background_task.finished"]


def test_the_delegation_flag_is_resolved_once(monkeypatch):
    module = types.ModuleType("agent.delegation_context")
    module.is_delegated_child_context = lambda: True
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.delegation_context", module)
    monkeypatch.setattr(plugin, "_delegated_child_check", None)
    assert plugin._is_child("x")
    assert plugin._delegated_child_check is module.is_delegated_child_context


@pytest.mark.parametrize("broken", [None, "raises"])
def test_a_missing_or_broken_delegation_module_leaves_ids_to_answer(monkeypatch, broken):
    if broken:
        module = types.ModuleType("agent.delegation_context")
        module.__getattr__ = lambda name: (_ for _ in ()).throw(RuntimeError("half initialised"))
        monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
        monkeypatch.setitem(sys.modules, "agent.delegation_context", module)
    else:
        monkeypatch.setitem(sys.modules, "agent.delegation_context", None)
    monkeypatch.setattr(plugin, "_delegated_child_check", None)
    assert not plugin._is_child("x")
    assert plugin._delegated_child_check is False


def test_a_delegation_check_that_raises_falls_back_to_ids(monkeypatch):
    def broken():
        raise TypeError("changed signature")

    monkeypatch.setattr(plugin, "_delegated_child_check", broken)
    plugin._subagent_start(child_session_id="known")
    try:
        assert plugin._is_child("known") and not plugin._is_child("x")
    finally:
        plugin._child_sessions.discard("known")


def _compacted_child(add):
    """Parent "p" delegated "c", which compacted twice: c → c2 → c3."""
    add("p")
    add("c", parent="p", end_reason="compression")
    add("c2", parent="c", end_reason="compression")
    add("c3", parent="c2")
    plugin._subagent_start(child_session_id="c")


def test_a_child_whose_compaction_replaced_its_id_is_still_a_child(pushed, sessions):
    _compacted_child(sessions)
    health = sys.modules["conduit_push.health_tool"]
    assert plugin._is_child("c3") and plugin._is_child("c2")
    assert health._handle({"action": "overview"}, "c3", plugin._is_child, None)["error"] == "subagent"
    assert "c3" in plugin._compacted_children, "learned, so later calls skip the store"
    # Hermes reports the id the child ends under.
    plugin._subagent_stop(child_session_id="c3", parent_session_id="p", parent_turn_id="t")
    assert not plugin._child_sessions and not plugin._compacted_children
    assert not plugin._is_child("c3"), "the child ended: no more reads"


def test_a_compacted_child_s_live_step_stays_under_the_id_it_started_with(pushed, sessions):
    _compacted_child(sessions)
    assert plugin._is_child("c3")
    # Its parent's turn lists it under "c": its steps under "c3" go there.
    assert plugin._child_root("c3") == "c" and plugin._child_root("other") == "other"
    plugin._subagent_stop(child_session_id="c3", parent_session_id="p", parent_turn_id="t")


def test_a_compacted_child_s_id_is_learned_when_nothing_asked_about_it_yet(pushed, sessions):
    # A Hermes with the delegation flag never reads the child's lineage for _is_child.
    _compacted_child(sessions)
    assert "c3" not in plugin._compacted_children
    assert plugin._child_root("c3") == "c"
    assert "c3" in plugin._compacted_children, "learned once"
    plugin._subagent_stop(child_session_id="c3", parent_session_id="p", parent_turn_id="t")


def test_a_child_ending_under_a_compacted_id_no_one_asked_about_is_cleared(pushed, sessions):
    _compacted_child(sessions)
    plugin._subagent_stop(child_session_id="c3", parent_session_id="p", parent_turn_id="t")
    assert not plugin._child_sessions


def test_the_parent_and_its_own_compactions_are_not_children(sessions):
    _compacted_child(sessions)
    sessions("p2", parent="p")  # the parent's continuation, while "p" is still open
    sessions("q", parent=None)
    assert not plugin._is_child("p")
    assert not plugin._is_child("q")
    assert not plugin._is_child("unknown")
    assert {"p", "q"} <= plugin._not_child_lineage
    assert "p2" not in plugin._not_child_lineage, "its parent is still open, so it's asked again"
    assert "unknown" not in plugin._not_child_lineage, "a session not stored yet is asked about again"


def test_a_parent_that_compacted_while_its_child_runs_is_not_a_child(sessions):
    sessions("p", end_reason="compression")
    sessions("p2", parent="p")
    sessions("c", parent="p2")
    plugin._subagent_start(child_session_id="c")
    assert not plugin._is_child("p2") and not plugin._is_child("p")


def test_a_session_branched_from_a_child_is_not_its_continuation(sessions):
    sessions("c", end_reason="branched")
    sessions("b", parent="c")
    plugin._subagent_start(child_session_id="c")
    assert not plugin._is_child("b")


def test_a_compaction_read_before_the_old_session_ends_still_counts(sessions):
    sessions("p")
    sessions("c", parent="p")
    sessions("x")
    sessions("c2", parent="c")  # the old row isn't ended yet
    sessions("x2", parent="x")
    plugin._subagent_start(child_session_id="c")
    assert plugin._is_child("c2"), "the parent is a child: no need to wait for its end"
    assert not plugin._is_child("x2") and "x2" not in plugin._not_child_lineage


def test_a_subagent_a_child_delegated_is_a_child(sessions):
    _compacted_child(sessions)
    sessions("g", parent="c3")
    assert plugin._is_child("g")


def test_a_lineage_longer_than_followed_is_not_kept(sessions, monkeypatch):
    _compacted_child(sessions)
    monkeypatch.setattr(plugin, "_LINEAGE_HOPS", 1)
    assert not plugin._is_child("c3")
    assert "c3" not in plugin._not_child_lineage


def test_a_hermes_home_that_raises_answers_no(sessions, monkeypatch):
    plugin._subagent_start(child_session_id="c")
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: (_ for _ in ()).throw(RuntimeError("no home")))
    assert not plugin._is_child("c3")
    assert plugin._is_child("c")


def test_with_no_child_running_the_store_is_not_read(sessions, monkeypatch):
    monkeypatch.setattr(plugin, "_continues_a_child", lambda *args: pytest.fail("read the store"))
    assert not plugin._is_child("anyone")


def test_a_missing_or_unreadable_store_answers_no(sessions, tmp_path):
    plugin._subagent_start(child_session_id="c")
    (tmp_path / "state.db").write_bytes(b"not a database")
    assert not plugin._is_child("c3")
    assert plugin._is_child("c")
    assert "c3" not in plugin._not_child_lineage, "an unread answer isn't kept"


def test_a_nested_subagent_under_a_compacted_child_sends_nothing(pushed, sessions):
    _compacted_child(sessions)
    plugin._subagent_start(child_session_id="grandchild")
    plugin._subagent_stop(parent_session_id="c3", parent_turn_id="t", child_session_id="grandchild",
                          child_summary="Done.", child_status="completed")
    assert pushed == []


@pytest.mark.parametrize("markdown, plain", [
    ("## Done\n\n- [x] one\n- two", "Done\n\n• one\n• two"),
    ("| a | b |\n|---|---|\n| 1 | 2 |", "a · b\n1 · 2"),
    ("```python\nprint(1)\n```", "print(1)"),
    ("> quoted ~~old~~ `code`\n---\n> ---", "quoted old code"),
    ("_em_ and snake_case_name", "em and snake_case_name"),
    ("2 * 3 * 4 = 24 in file_name_here", "2 * 3 * 4 = 24 in file_name_here"),
    ("![chart](a.png) *nice*", "chart nice"),
    ("Deck ready: MEDIA:/opt/data/cache/documents/dbdb29c1e72a6b48fa49002c4eab1ae1.pptx",
     "Deck ready: 📎 PPTX"),
    ("Here: MEDIA:/opt/data/cache/documents/doc_0123456789ab_Voice AI deck.pptx and more",
     "Here: 📎 Voice AI deck.pptx and more"),
    ("[[audio_as_voice]]\nMEDIA:/tmp/tts/reply.ogg", "📎 reply.ogg"),
    ("See `MEDIA:/tmp/out/report final.pdf`.", "See 📎 report final.pdf."),
    ('Saved MEDIA:"/a b/notes.key", done', "Saved 📎 notes.key, done"),
    ("MEDIA: ~/out/chart.png then MEDIA:/tmp/plain", "📎 chart.png then 📎 plain"),
    ("MEDIA:/Users/John Doe/Desktop/Final Report.tiff done", "📎 Final Report.tiff done"),
    ("MEDIA:/Users/John Doe/Desktop/notes now", "📎 notes now"),
    ("MEDIA:/opt/data/cache/images/img_0123456789ab.png", "📎 PNG"),
    ("MEDIA:/tmp/dbdb29c1e72a6b48fa49002c4eab1ae1", "📎"),
    ("Look **MEDIA:/a/b.png** and MEDIA:/a/c.png! ok?", "Look 📎 b.png and 📎 c.png! ok?"),
    # Prose and code aren't attachments.
    ("social media: report, see the MEDIA: section", "social media: report, see the MEDIA: section"),
    ("```\nMEDIA:/tmp/a.png\n[[audio_as_voice]]\n```", "MEDIA:/tmp/a.png\n[[audio_as_voice]]"),
    (None, ""),
])
def test_plain_text(markdown, plain):
    assert events.plain_text(markdown) == plain


def test_a_push_reads_media_paths_like_the_artifacts_list():
    artifacts = _load("conduit_push.artifacts_index", ROOT / "artifacts_index.py")
    assert events._WRITTEN == artifacts._WRITTEN
    assert events._TRAILING == artifacts._TRAILING


@pytest.fixture
def lock_screen(monkeypatch):
    """A real Live Activity reporter whose posts are kept; returns the ends sent."""
    live = sys.modules["conduit_push.live_activity"]
    posts = []
    reporter = live.LiveActivityReporter(post=lambda payload: posts.append(payload) or {"tracked": True},
                                         clock=lambda: 100.0, start_thread=False)
    monkeypatch.setattr(live, "reporter", reporter)
    reporter.turn_started("s")
    return reporter, posts


def _ends(posts):
    return [payload["end"] for payload in posts if payload.get("end")]


@pytest.mark.parametrize("sent_before_the_end", [False, True])
def test_a_failed_turn_ends_its_live_activity_failed(pushed, lock_screen, sent_before_the_end):
    reporter, posts = lock_screen
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="The provider returned an error.")
    if sent_before_the_end:
        reporter.flush()  # the reporter's thread runs before Hermes reports the turn's end
    plugin._on_session_end(session_id="s", turn_id="t", completed=False, interrupted=False)
    reporter.flush()
    assert _types(pushed) == ["turn.failed"]
    assert _ends(posts) == ["failed"]


def test_a_finished_turn_ends_its_live_activity_done_once(pushed, lock_screen):
    reporter, posts = lock_screen
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Done.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    reporter.flush()
    reporter.flush()
    assert _ends(posts) == ["done"]


def test_a_live_activity_whose_turn_end_never_comes_ends_done_after_the_grace(pushed, lock_screen, monkeypatch):
    reporter, posts = lock_screen
    later = []
    monkeypatch.setattr(plugin, "_later", lambda delay, work: later.append(work))
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Done.")
    reporter.flush()
    assert _ends(posts) == [], "the end waits for on_session_end"
    [work] = later
    work()
    reporter.flush()
    assert _ends(posts) == ["done"]


def test_a_live_activity_of_a_turn_without_its_id_ends_done_after_the_grace(pushed, lock_screen, monkeypatch):
    reporter, posts = lock_screen
    monkeypatch.setattr(plugin, "_unnamed_ends", {})
    later = []
    monkeypatch.setattr(plugin, "_later", lambda delay, work: later.append((delay, work)))
    plugin._post_llm_call(session_id="s", assistant_response="Done.")
    assert _types(pushed) == ["response.ready"], "without an id the reply can't wait"
    reporter.flush()
    assert _ends(posts) == []
    [(delay, work)] = later
    assert delay == plugin.READY_GRACE_S
    work()
    reporter.flush()
    assert _ends(posts) == ["done"]


def test_a_turn_without_its_id_keeps_the_end_on_session_end_reports(pushed, lock_screen, monkeypatch):
    reporter, posts = lock_screen
    monkeypatch.setattr(plugin, "_unnamed_ends", {})
    later = []
    monkeypatch.setattr(plugin, "_later", lambda delay, work: later.append(work))
    plugin._post_llm_call(session_id="s", assistant_response="The provider returned an error.")
    plugin._on_session_end(session_id="s", completed=False, failed=True, interrupted=False)
    [work] = later
    work()  # a timer already past cancel() ends nothing
    reporter.flush()
    assert _ends(posts) == ["failed"]
    assert plugin._unnamed_ends == {}


def test_a_turn_without_its_id_dropped_before_its_timer_starts_ends_nothing(pushed, lock_screen, monkeypatch):
    reporter, posts = lock_screen
    monkeypatch.setattr(plugin, "_unnamed_ends", {})
    later = []

    def start(delay, work):
        plugin._drop_unnamed_end("s")  # on_session_end lands between the two
        later.append(work)

    monkeypatch.setattr(plugin, "_later", start)
    plugin._post_llm_call(session_id="s", assistant_response="Done.")
    assert plugin._unnamed_ends == {}
    [work] = later
    work()
    reporter.flush()
    assert _ends(posts) == []


def test_the_oldest_held_end_of_a_turn_without_its_id_ends_done_when_too_many_are_held(pushed, lock_screen, monkeypatch):
    reporter, posts = lock_screen
    reporter.turn_started("s2")
    monkeypatch.setattr(plugin, "_unnamed_ends", {})
    monkeypatch.setattr(plugin, "MAX_TURN_STARTS", 1)
    monkeypatch.setattr(plugin, "_later", lambda delay, work: object())
    plugin._post_llm_call(session_id="s", assistant_response="One.")
    plugin._post_llm_call(session_id="s2", assistant_response="Two.")
    reporter.flush()
    assert _ends(posts) == ["done"]
    assert list(plugin._unnamed_ends) == ["s2"]


def test_a_call_id_with_a_trailing_newline_is_refused():
    assert events._CALL_ID.match("a" * 8)
    assert events._CALL_ID.match("a" * 8 + "\n") is None


# conduit_notify (#1415): Hermes writes its turn's push.

notify_tool = sys.modules["conduit_push.notify_tool"]


@pytest.fixture
def paired(monkeypatch):
    monkeypatch.setattr(notify_tool.client, "load_state", lambda: {"paired": True})
    monkeypatch.setattr(notify_tool, "_kept", {})
    monkeypatch.setattr(notify_tool, "_taken", {})


def test_a_written_notification_replaces_the_replys_opening(pushed, paired):
    answer = notify_tool.handle({"title": "Report finished", "body": "All  150 products\nanalysed."}, session_id="s")
    assert '"ok": true' in answer
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Here is the full report: ...")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    [event] = pushed
    assert event["title"] == "Report finished"
    assert event["headline"] == "Report finished"
    assert event["body"] == "All 150 products analysed."
    assert event["title_label"] == "response.ready"

    plugin._post_llm_call(session_id="s", turn_id="t2", assistant_response="Next answer.")
    plugin._on_session_end(session_id="s", turn_id="t2", completed=True, failed=False, interrupted=False)
    assert pushed[1]["body"] == "Next answer." and "headline" not in pushed[1], "taken once"


def test_a_silent_reply_drops_the_written_notification(pushed, paired):
    notify_tool.handle({"title": "Done", "body": "Nothing changed."}, session_id="s")
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="[SILENT]")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    assert pushed == []
    assert notify_tool.take("s") is None, "it doesn't wait for a later turn"


def test_a_long_notification_is_shortened_not_refused(pushed, paired):
    """Notifier issue 849: Hermes refused a body over the schema's maxLength
    before the tool ran, and a scheduled job's notification was lost."""
    for field in ("title", "body", "key"):
        assert "maxLength" not in notify_tool.SCHEMA["parameters"]["properties"][field]
    body = "Fleet healthy; fixed career-job-scan. " * 20
    answer = json.loads(notify_tool.handle({"title": "Nightly fleet check " * 5, "body": body}, session_id="s"))
    assert answer["ok"] is True and "shortened" in answer["note"]
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Full report.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    [event] = pushed
    assert len(event["headline"]) <= notify_tool.MAX_TITLE_CHARS and event["headline"].endswith("\u2026")
    assert len(event["body"]) <= notify_tool.MAX_BODY_CHARS and event["body"].endswith("\u2026")
    assert event["body"].startswith("Fleet healthy; fixed career-job-scan.")
    fits = json.loads(notify_tool.handle({"title": "t" * 60, "body": "b" * 300}, session_id="s2"))
    assert "shortened" not in fits["note"]
    assert notify_tool.take("s2") == notify_tool.Headline("t" * 60, "b" * 300)


def test_conduit_notify_refuses_what_cant_notify(paired, monkeypatch):
    assert "missing_text" in notify_tool.handle({"title": "Done"}, session_id="s")
    assert "subagent" in notify_tool.handle({"title": "a", "body": "b"}, session_id="kid", is_child=lambda s: s == "kid")
    monkeypatch.setattr(notify_tool.client, "load_state", lambda: None)
    assert "not_paired" in notify_tool.handle({"title": "a", "body": "b"}, session_id="s")
    assert notify_tool.take("s") is None


def test_a_written_notification_goes_stale(paired):
    notify_tool.keep("s", "Done", "Result.", now=0)
    assert notify_tool.take("s", now=notify_tool.KEEP_S + 1) is None


def test_a_turn_that_ends_without_a_reply_drops_its_written_notification(pushed, paired):
    notify_tool.handle({"title": "Report finished", "body": "All done."}, session_id="s")
    plugin._on_session_end(session_id="s", turn_id="t", interrupted=True)
    plugin._post_llm_call(session_id="s", turn_id="t2", assistant_response="Next answer.")
    plugin._on_session_end(session_id="s", turn_id="t2", completed=True, failed=False, interrupted=False)
    [event] = [e for e in pushed if e["type"] == "response.ready"]
    assert event["body"] == "Next answer." and "headline" not in event


def test_a_turn_reported_twice_keeps_its_written_notification(pushed, paired):
    notify_tool.handle({"title": "Report finished", "body": "All done."}, session_id="s")
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="First.")
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Second.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    [event] = pushed
    assert event["headline"] == "Report finished" and event["body"] == "All done."


def test_only_the_newest_written_notifications_are_kept(paired, monkeypatch):
    monkeypatch.setattr(notify_tool, "MAX_KEPT", 2)
    for session in ("a", "b", "c"):
        notify_tool.keep(session, "Done", session)
    assert notify_tool.take("a") is None
    assert notify_tool.take("c") == notify_tool.Headline("Done", "c")


@pytest.fixture
def runs(monkeypatch):
    """No turn's slot left over from another test, nor its word that Hermes marks where turns start: with it, an
    end naming no turn counts as the close of a chat an earlier test ended."""
    monkeypatch.setattr(plugin.pulse, "turns_marked", False)
    monkeypatch.setattr(plugin, "_turn_slots", {})
    monkeypatch.setattr(plugin, "_job_runs", {})
    monkeypatch.setattr(plugin, "_job_run_chats", {})
    monkeypatch.setattr(plugin, "_key_writers", {})


def test_a_keyed_notification_replaces_the_profiles_earlier_one_from_any_chat(pushed, paired, runs):
    # #1579: "Report in progress" from a chat, "Report ready" from a
    # scheduled job, both keyed "report": one slot on the phone.
    answer = notify_tool.handle({"title": "Report in progress", "body": "Half done.", "key": " Report "}, session_id="s")
    assert '"key": "report"' in answer
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Working on it.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    notify_tool.handle({"title": "Report ready", "body": "All 150 analysed.", "key": "report", "quiet": True},
                       session_id="cron_daily_20261031_120000")
    plugin._post_llm_call(session_id="cron_daily_20261031_120000", turn_id="t2", assistant_response="Done.")
    plugin._on_session_end(session_id="cron_daily_20261031_120000", turn_id="t2", completed=True, failed=False,
                           interrupted=False)
    first, second = pushed
    assert first["slot"] == second["slot"] == events.slot_token("key:default:report")
    assert "level" not in first, "a keyed notification still rings unless it's quiet"
    assert second["level"] == "passive"


def test_a_continuable_cron_notification_opens_its_origin_chat(pushed, runs, monkeypatch):
    monkeypatch.setattr(plugin.push_place, "origin_session",
                        lambda session_id, *, task_id=None: "origin-chat")
    monkeypatch.setattr(plugin.cron_runs, "delivery_confirmed", lambda task_id: True)
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7",
                          assistant_response="News.")
    plugin._on_session_end(session_id="local-run", turn_id="t", task_id="cron:daily:7",
                           completed=True, failed=False, interrupted=False)
    [event] = pushed
    assert event["session_id"] == "origin-chat"


class _Timer:
    def __init__(self):
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


def _continuable_run(monkeypatch, states, *, muted=False, on_screen=False, headline=None, turn_id="t"):
    """A continuable job's run whose delivery ledger answers `states` in turn;
    the waits it asks for are kept to run by hand."""
    waits = []

    def later(delay, work):
        waits.append((delay, work))
        return _Timer()
    monkeypatch.setattr(plugin, "_later", later)
    monkeypatch.setattr(plugin, "_continuable_waits", set())
    monkeypatch.setattr(plugin, "_continuable_ends", {})
    monkeypatch.setattr(plugin, "_continuable_turns", {})
    monkeypatch.setattr(plugin, "_continuable_settled", {})
    monkeypatch.setattr(plugin.push_place, "origin_session",
                        lambda session_id, *, task_id=None: "origin-chat")
    monkeypatch.setattr(plugin, "_session_title",
                        lambda session_id: {"origin-chat": "Morning brief chat", "local-run": "Run"}.get(session_id, ""))
    answers = list(states)
    monkeypatch.setattr(plugin.cron_runs, "delivery_confirmed", lambda task_id: answers.pop(0))
    monkeypatch.setattr(plugin, "_chat_muted", lambda session_id: muted and session_id == "origin-chat")
    monkeypatch.setattr(plugin, "_origin_on_screen", lambda session_id: on_screen and session_id == "origin-chat")
    if headline:
        notify_tool.handle({"title": headline, "body": "All 150 analysed."}, session_id="local-run")
    plugin._post_llm_call(session_id="local-run", turn_id=turn_id, task_id="cron:daily:7",
                          assistant_response="News.")
    if turn_id is None:
        # A Hermes that names no turn: the reply goes from the hook itself.
        return waits
    # The turn's own grace timer is the first wait; the end comes before it.
    waits.clear()
    plugin._on_session_end(session_id="local-run", turn_id=turn_id, task_id="cron:daily:7",
                           completed=True, failed=False, interrupted=False)
    return waits


def test_a_continuable_push_waits_for_the_report_to_reach_its_chat(pushed, runs, monkeypatch):
    # The turn ends before the scheduler writes the report into the origin
    # chat: the push waits for the ledger, then opens the chat holding it.
    waits = _continuable_run(monkeypatch, [None, None, True])
    assert pushed == [], "no push while the delivery is unsettled"
    for _ in range(2):
        [(delay, work)] = waits
        assert delay == 0.25
        waits.clear()
        work()
    [event] = pushed
    assert event["session_id"] == "origin-chat"
    assert (event["title"], event["session_title"]) == ("Morning brief chat", "Morning brief chat"), \
        "titled by the chat it opens"
    assert waits == []


def test_a_continuable_push_stays_on_its_run_when_the_report_was_not_delivered(pushed, runs, monkeypatch):
    _continuable_run(monkeypatch, [False])
    [event] = pushed
    assert event["session_id"] == "local-run", "a chat without the report isn't opened"


def test_a_continuable_push_stays_on_its_run_when_the_ledger_never_settles(pushed, runs, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(plugin.time, "monotonic", lambda: clock[0])
    waits = _continuable_run(monkeypatch, [None, None])
    assert pushed == []
    clock[0] += 31
    [(_, work)] = waits
    work()
    [event] = pushed
    assert event["session_id"] == "local-run"


def test_a_continuable_push_follows_the_origin_chats_mute(pushed, runs, monkeypatch):
    _continuable_run(monkeypatch, [True], muted=True)
    assert pushed == [], "the origin chat is muted, so its report doesn't ring"


def test_a_continuable_push_is_not_sent_while_its_origin_chat_is_on_screen(pushed, runs, monkeypatch):
    _continuable_run(monkeypatch, [True], on_screen=True)
    assert pushed == [], "the report lands in the chat the user is looking at"


@pytest.mark.parametrize("where", ["muted", "on_screen", "call"])
def test_a_continuable_report_that_rang_no_phone_is_left_out_of_a_catch_up(pushed, runs, tmp_path, monkeypatch, where):
    monkeypatch.setattr(plugin.calls, "turn_ended", lambda *args, **kwargs: where == "call")
    _continuable_run(monkeypatch, [True], **({where: True} if where != "call" else {}))
    (row,) = plugin.quiet_turns.QuietTurnStore(tmp_path).since()
    assert pushed == [] and row["unsent"] is True and row["quiet"] is False


def test_a_continuable_push_keeps_its_written_headline(pushed, paired, runs, monkeypatch):
    _continuable_run(monkeypatch, [True], headline="Morning brief ready")
    [event] = pushed
    assert event["session_id"] == "origin-chat"
    assert (event["title"], event["headline"]) == ("Morning brief ready", "Morning brief ready"), \
        "a conduit_notify headline keeps its words"
    assert event["session_title"] == "Morning brief chat"


def test_a_continuable_push_threads_by_the_origin_chat_not_the_runs(pushed, runs, monkeypatch):
    # The run is a compressed continuation: its push named the run's first
    # session as its chat, which is no part of the origin chat.
    monkeypatch.setattr(events, "chat_root", lambda session_id: "run-root" if session_id == "local-run" else "")
    monkeypatch.setattr(plugin, "_chat_root", lambda session_id: "origin-root" if session_id == "origin-chat" else "")
    _continuable_run(monkeypatch, [True])
    [event] = pushed
    assert (event["session_id"], event["chat"]) == ("origin-chat", "origin-root")

    pushed.clear()
    monkeypatch.setattr(plugin, "_chat_root", lambda session_id: "")
    _continuable_run(monkeypatch, [True], turn_id="t2")
    [event] = pushed
    assert "chat" not in event, "an origin chat no compression continues threads by itself"


def test_a_continuable_push_from_a_turn_hermes_names_no_id_still_waits_for_its_chat(pushed, runs, monkeypatch):
    waits = _continuable_run(monkeypatch, [None, True], turn_id=None)
    assert pushed == []
    [(_, work)] = [w for w in waits if w[0] == 0.25]
    work()
    [event] = pushed
    assert event["session_id"] == "origin-chat"


def test_an_unnamed_turns_waiting_push_keeps_the_jobs_call_for_itself(pushed, runs, monkeypatch):
    # A job the user asked to be called about: the call takes the push's place,
    # and the unnamed turn's end must not ring it before the push is settled.
    watch = [True]
    fallbacks = []

    def turn_ended(session_id, outcome, *, profile, fallback):
        fallbacks.append(fallback)
        rang, watch[0] = watch[0], False
        return rang
    monkeypatch.setattr(plugin.calls, "turn_ended", turn_ended)
    waits = _continuable_run(monkeypatch, [None, True], turn_id=None)
    plugin._on_session_end(session_id="local-run", task_id="cron:daily:7", completed=True, failed=False,
                           interrupted=False)
    assert fallbacks == [], "the end leaves the call to the waiting push"
    [(_, work)] = [w for w in waits if w[0] == 0.25]
    work()
    [fallback] = fallbacks
    assert fallback["session_id"] == "origin-chat", "the call's fallback is the push that opens the origin chat"
    assert pushed == [], "the call took the push's place"
    assert plugin._continuable_ends == {}


@pytest.mark.parametrize("end", [{"failed": True, "interrupted": False}, {"failed": False, "interrupted": True}])
def test_an_unnamed_turn_that_fails_drops_its_waiting_push(pushed, runs, tmp_path, monkeypatch, end):
    # Hermes runs the reply hook for a turn that failed with text: its
    # explanation is no reply, so the waiting push never goes.
    outcomes = []
    monkeypatch.setattr(plugin.calls, "turn_ended",
                        lambda session_id, outcome, *, profile, fallback: outcomes.append(outcome) or False)
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *a, **k: False)
    waits = _continuable_run(monkeypatch, [None, True], turn_id=None)
    plugin._on_session_end(session_id="local-run", task_id="cron:daily:7", completed=False, **end)
    [(_, work)] = [w for w in waits if w[0] == 0.25]
    work()
    assert outcomes == ["stopped" if end["interrupted"] else "failed"], "the end answers the job's call"
    assert all(event["session_id"] != "origin-chat" for event in pushed), "the waiting reply was dropped"
    (row,) = plugin.quiet_turns.QuietTurnStore(tmp_path).since()
    assert row["unsent"] is True, "nor is it handed to a phone catching up"
    assert plugin._continuable_ends == {}


def test_a_run_hermes_reports_twice_sends_one_push(pushed, runs, monkeypatch):
    # The same unnamed turn reported again: the later report's wait takes over.
    waits = _continuable_run(monkeypatch, [None, None, True], turn_id=None)
    plugin._post_llm_call(session_id="local-run", task_id="cron:daily:7", assistant_response="News.")
    first, second = [work for delay, work in waits if delay == 0.25]
    waits.clear()
    first()
    assert waits == [] and pushed == [], "the earlier wait stops without reading the ledger"
    second()
    [event] = pushed
    assert event["session_id"] == "origin-chat"
    assert plugin._continuable_turns == {} and plugin._continuable_ends == {}


def test_the_same_report_after_the_push_went_sends_nothing_more(pushed, runs, monkeypatch):
    calls_rang = []
    monkeypatch.setattr(plugin.calls, "turn_ended",
                        lambda session_id, outcome, *, profile, fallback: calls_rang.append(outcome) or False)
    waits = _continuable_run(monkeypatch, [True], turn_id=None)
    [event] = pushed
    plugin._post_llm_call(session_id="local-run", task_id="cron:daily:7", assistant_response="News.")
    assert [w for w in waits if w[0] == 0.25] == [] and len(pushed) == 1, "no second wait, no second push"
    assert calls_rang == ["done"]


def test_the_same_report_after_a_failed_end_keeps_the_push_dropped(pushed, runs, monkeypatch):
    monkeypatch.setattr(plugin.calls, "turn_ended", lambda *a, **k: False)
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *a, **k: False)
    waits = _continuable_run(monkeypatch, [None, True], turn_id=None)
    plugin._on_session_end(session_id="local-run", task_id="cron:daily:7", completed=False, failed=True,
                           interrupted=False)
    plugin._post_llm_call(session_id="local-run", task_id="cron:daily:7", assistant_response="News.")
    [(_, work)] = [w for w in waits if w[0] == 0.25][-1:]
    work()
    assert all(event["session_id"] != "origin-chat" for event in pushed), "the failed turn's reply stays dropped"


def test_only_the_chats_close_counts_as_the_answered_turns_end(monkeypatch):
    monkeypatch.setattr(plugin, "_continuable_ends", {"local-run": "answered"})
    assert plugin._continuable_end("local-run", True)
    assert plugin._continuable_end("local-run", False, turn_id=None, interrupted=True), "the chat's close"
    assert plugin._continuable_end("local-run", False, turn_id="", interrupted=True), "Hermes' empty turn id"
    assert not plugin._continuable_end("local-run", False, turn_id="t2", interrupted=True), "a later turn's stop"
    assert not plugin._continuable_end("local-run", False, turn_id=None, interrupted=False), "a failure"
    assert plugin._continuable_ends == {"local-run": "answered"}, "the run's push still goes"


def test_a_chats_close_after_the_answered_end_leaves_the_one_push(pushed, runs, monkeypatch):
    # Hermes closes the run's chat (interrupted, no turn named) while the
    # answered turn's push still waits for the report.
    outcomes = []
    monkeypatch.setattr(plugin.calls, "turn_ended",
                        lambda session_id, outcome, *, profile, fallback: outcomes.append(outcome) or False)
    waits = _continuable_run(monkeypatch, [None, True], turn_id=None)
    plugin._on_session_end(session_id="local-run", task_id="cron:daily:7", completed=True, failed=False,
                           interrupted=False)
    plugin._on_session_end(session_id="local-run", task_id="cron:daily:7", completed=False, failed=False,
                           interrupted=True)
    assert outcomes == [], "no stopped call: the turn answered"
    [(_, work)] = [w for w in waits if w[0] == 0.25]
    work()
    [event] = pushed
    assert event["session_id"] == "origin-chat"
    assert outcomes == ["done"], "the push answers the job's call watch"
    assert plugin._continuable_ends == {}


def test_a_wait_that_runs_before_its_timer_is_returned_keeps_no_timer(pushed, runs, monkeypatch):
    # The timer's thread runs the wait before `_later` hands the timer back.
    _continuable_run(monkeypatch, [False])  # set the run up; its push goes at once
    pushed.clear()
    answers = [None, True]
    monkeypatch.setattr(plugin.cron_runs, "delivery_confirmed", lambda task_id: answers.pop(0))
    ran = []

    def later(delay, work):
        if not ran:
            ran.append(True)
            work()
        return _Timer()
    monkeypatch.setattr(plugin, "_later", later)
    plugin._defer_continuable_cron_ready("local-run", {"type": "response.ready", "session_id": "local-run",
                                                       "title": "Run"}, "cron:daily:7")
    [event] = pushed
    assert event["session_id"] == "origin-chat"
    assert plugin._continuable_waits == set(), "a finished wait's timer isn't kept"


def test_an_unload_stops_a_continuable_push_still_waiting(pushed, runs, monkeypatch):
    waits = _continuable_run(monkeypatch, [None, True])
    [(_, work)] = waits
    [timer] = plugin._continuable_waits
    plugin._unload()
    assert timer.cancelled and not plugin._continuable_waits
    work()  # a wait already running when the plugin went away
    assert pushed == [], "nothing goes out from an earlier load"


def test_each_scheduled_job_keeps_one_notification(pushed, runs):
    # Every run of a job is its own chat; its runs share the job's slot.
    for n, run in enumerate(("cron_daily_20261031_120000", "cron_daily_20261101_120000")):
        plugin._post_llm_call(session_id=run, turn_id=run, task_id=f"cron:daily:{n}", assistant_response="News.")
        plugin._on_session_end(session_id=run, turn_id=run, task_id=f"cron:daily:{n}", completed=True, failed=False,
                               interrupted=False)
    plugin._on_session_end(session_id="local-1", task_id="cron:daily:3", turn_id="t3", failed=True)
    plugin._post_llm_call(session_id="chat", turn_id="t4", assistant_response="Hi.")
    plugin._on_session_end(session_id="chat", turn_id="t4", completed=True, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready", "response.ready", "turn.failed", "response.ready"]
    job = events.slot_token("cron:default:daily")
    assert [event.get("slot") for event in pushed] == [job, job, job, None], "a chat keeps its own"


def test_a_key_is_kept_short_and_plain(paired):
    assert notify_tool.slot_key("  Weekly  Report!! ") == "weekly-report"
    assert notify_tool.slot_key("a" * 80) == "a" * notify_tool.MAX_KEY_CHARS
    assert notify_tool.slot_key("a" * 39 + " b") == "a" * 39, "no dash left at the cut"
    assert notify_tool.slot_key(None) == notify_tool.slot_key("!!!") == ""
    assert notify_tool.slot_key("___") == notify_tool.slot_key("...") == notify_tool.slot_key("_._") == ""
    for junk in ("📊", "___", "..."):
        assert "invalid_key" in notify_tool.handle({"title": "a", "body": "b", "key": junk}, session_id="s")
    assert notify_tool.take("s") is None


def test_a_failed_turn_replaces_the_keyed_notification_it_wrote(pushed, paired):
    notify_tool.handle({"title": "Report in progress", "body": "Half done.", "key": "report"}, session_id="s")
    plugin._on_session_end(session_id="s", turn_id="t", completed=False, failed=True, interrupted=False)
    [failed] = pushed
    assert failed["type"] == "turn.failed"
    assert failed["slot"] == events.slot_token("key:default:report")


def test_a_gateway_owned_runs_background_task_joins_its_jobs_slot(pushed, runs):
    # The run's chat (local-…) names the job only through the turn's task id.
    plugin._pre_llm_call(session_id="local-run", turn_id="t")
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7", assistant_response="Started.")
    plugin._on_session_end(session_id="local-run", turn_id="t", task_id="cron:daily:7", completed=True,
                           failed=False, interrupted=False)
    _subagent(parent="local-run")
    reply, task = pushed
    assert task["type"] == "background_task.finished"
    assert reply["slot"] == task["slot"] == events.slot_token("cron:default:daily")


def test_a_muted_gateway_owned_runs_background_task_stays_quiet(pushed, runs, monkeypatch):
    monkeypatch.setattr(plugin.cron_runs, "muted", lambda job: job == "daily")
    plugin._pre_llm_call(session_id="local-run", turn_id="t")
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7", assistant_response="Started.")
    plugin._on_session_end(session_id="local-run", turn_id="t", task_id="cron:daily:7", completed=True,
                           failed=False, interrupted=False)
    _subagent(parent="local-run")
    assert pushed == []


def test_an_older_runs_late_background_task_keeps_its_own_chats_slot(pushed, runs):
    for n, run in enumerate(("local-r1", "local-r2")):
        plugin._pre_llm_call(session_id=run, turn_id="t")
        plugin._post_llm_call(session_id=run, turn_id="t", task_id=f"cron:daily:{n}", assistant_response="Report.")
        plugin._on_session_end(session_id=run, turn_id="t", task_id=f"cron:daily:{n}", completed=True,
                               failed=False, interrupted=False)
    _subagent(parent="local-r1")
    job = events.slot_token("cron:default:daily")
    assert [event.get("slot") for event in pushed] == [job, job, None], "the newest run's report stays"


@pytest.mark.parametrize("ending", [{"failed": True}, {"interrupted": True}, {"completed": True}])
def test_a_muted_gateway_owned_run_that_ends_without_text_keeps_its_task_quiet(pushed, runs, monkeypatch, ending):
    monkeypatch.setattr(plugin.cron_runs, "muted", lambda job: job == "daily")
    plugin._pre_llm_call(session_id="local-run", turn_id="t")
    plugin._on_session_end(session_id="local-run", turn_id="t", task_id="cron:daily:7",
                           **{"completed": False, "failed": False, "interrupted": False, **ending})
    _subagent(parent="local-run")
    assert [event["type"] for event in pushed if event["type"] != "turn.failed"] == []


def test_an_older_keyed_runs_late_task_leaves_the_newer_runs_key(pushed, paired, runs):
    for n, run in enumerate(("local-k1", "local-k2")):
        plugin._pre_llm_call(session_id=run, turn_id="t")
        notify_tool.handle({"title": "Backup done", "body": "All good.", "key": "backup"}, session_id=run)
        plugin._post_llm_call(session_id=run, turn_id="t", task_id=f"cron:backup:{n}", assistant_response="Done.")
        plugin._on_session_end(session_id=run, turn_id="t", task_id=f"cron:backup:{n}", completed=True,
                               failed=False, interrupted=False)
    _subagent(parent="local-k1")
    key = events.slot_token("key:default:backup")
    assert [event.get("slot") for event in pushed] == [key, key, None]


def test_an_overlapping_older_run_ending_late_stays_older(pushed, runs):
    plugin._post_llm_call(session_id="local-a", turn_id="t1", task_id="cron:daily:1", assistant_response="Working.")
    plugin._post_llm_call(session_id="local-b", turn_id="t1", task_id="cron:daily:2", assistant_response="Report.")
    plugin._post_llm_call(session_id="local-a", turn_id="t2", task_id="cron:daily:1", assistant_response="Late.")
    assert plugin._job_runs["daily"] == "local-b"


def test_a_chats_late_task_leaves_the_key_another_chat_wrote_since(pushed, paired, runs):
    for chat in ("chat-a", "chat-b"):
        plugin._pre_llm_call(session_id=chat, turn_id="t")
        notify_tool.handle({"title": "Report", "body": "Update.", "key": "report"}, session_id=chat)
        plugin._post_llm_call(session_id=chat, turn_id="t", assistant_response="Done.")
        plugin._on_session_end(session_id=chat, turn_id="t", completed=True, failed=False, interrupted=False)
    _subagent(parent="chat-a")
    _subagent(parent="chat-b", child="c2")
    key = events.slot_token("key:default:report")
    assert [event.get("slot") for event in pushed] == [key, key, None, key]


def test_conduit_notify_registers_on_a_hermes_without_display_fields():
    registered = []

    class OlderHermes:
        def register_tool(self, name, toolset, schema, handler, check_fn):
            registered.append((name, check_fn))

    notify_tool.register(OlderHermes(), is_child=lambda _: False)
    assert registered == [("conduit_notify", notify_tool.available)]


def test_only_an_answered_turn_checks_for_a_voice_job_to_archive(pushed, tmp_path, monkeypatch):
    # hermes-conduit#1124: a voice job's chat leaves Desktop's list once answered.
    checked = []
    monkeypatch.setattr(plugin.voice_archive, "archive_answered_job",
                        lambda home, session_id: checked.append((home, session_id)) or True)
    plugin._on_session_end(session_id="job", turn_id="t1", completed=True, failed=False, interrupted=False)
    plugin._on_session_end(session_id="job", turn_id="t2", completed=False, failed=True, interrupted=False)
    plugin._on_session_end(session_id="job", turn_id="t3", completed=False, failed=False, interrupted=True)
    assert checked == [(tmp_path, "job")]

    def broken(home, session_id):
        raise RuntimeError("store gone")
    monkeypatch.setattr(plugin.voice_archive, "archive_answered_job", broken)
    plugin._on_session_end(session_id="job", turn_id="t4", completed=True, failed=False, interrupted=False)


def test_a_follow_up_in_an_older_run_keeps_its_own_chats_slot(pushed, runs):
    # Only a run's own turn carries the job's task id; the user's follow-up
    # in an older run's chat doesn't, so the newest run's report stays.
    for n, run in enumerate(("cron_weekly_20261030_120000", "cron_weekly_20261031_120000")):
        plugin._post_llm_call(session_id=run, turn_id=f"r{n}", task_id=f"cron:weekly:{n}", assistant_response="News.")
        plugin._on_session_end(session_id=run, turn_id=f"r{n}", task_id=f"cron:weekly:{n}", completed=True,
                               failed=False, interrupted=False)
    plugin._post_llm_call(session_id="cron_weekly_20261030_120000", turn_id="f", assistant_response="Answer.")
    plugin._on_session_end(session_id="cron_weekly_20261030_120000", turn_id="f", completed=True, failed=False,
                           interrupted=False)
    job = events.slot_token("cron:default:weekly")
    assert [event.get("slot") for event in pushed] == [job, job, None]


def test_a_silent_gateway_owned_run_still_hands_its_job_to_a_later_background_task(pushed, runs):
    plugin._pre_llm_call(session_id="local-quiet", turn_id="t")
    plugin._post_llm_call(session_id="local-quiet", turn_id="t", task_id="cron:nightly:1", assistant_response="[SILENT]")
    plugin._on_session_end(session_id="local-quiet", turn_id="t", task_id="cron:nightly:1", completed=True,
                           failed=False, interrupted=False)
    _subagent(parent="local-quiet")
    [task] = pushed
    assert task["slot"] == events.slot_token("cron:default:nightly")
    plugin._post_llm_call(session_id="local-quiet", turn_id="t2", assistant_response="A follow-up.")
    plugin._on_session_end(session_id="local-quiet", turn_id="t2", completed=True, failed=False, interrupted=False)
    assert "slot" not in pushed[-1], "the user's own follow-up keeps the chat's slot"


def test_a_keyed_runs_background_task_replaces_the_keys_notification(pushed, paired, runs):
    notify_tool.handle({"title": "Backup running", "body": "Started.", "key": "backup"}, session_id="local-keyed")
    plugin._pre_llm_call(session_id="local-keyed", turn_id="t")
    plugin._post_llm_call(session_id="local-keyed", turn_id="t", task_id="cron:nightly:2", assistant_response="Started.")
    plugin._on_session_end(session_id="local-keyed", turn_id="t", task_id="cron:nightly:2", completed=True,
                           failed=False, interrupted=False)
    _subagent(parent="local-keyed")
    reply, task = pushed
    assert reply["slot"] == task["slot"] == events.slot_token("key:default:backup")


def test_a_background_task_from_another_turn_keeps_the_chats_slot(pushed, paired, runs):
    notify_tool.handle({"title": "Report in progress", "body": "Started.", "key": "report"}, session_id="p")
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._post_llm_call(session_id="p", turn_id="t", assistant_response="Started.")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    _subagent(parent="p", parent_turn="other")
    reply, task = pushed
    assert reply["slot"] == events.slot_token("key:default:report") and "slot" not in task


def test_a_background_task_from_a_room_this_hermes_hosts_opens_the_room(pushed, monkeypatch):
    _hosted_room(monkeypatch)
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    pushed.clear()
    _subagent()
    [event] = pushed
    assert event["type"] == "background_task.finished" and event["room"] == {"id": "conduit-1"}
    assert (event["title"], event["session_title"]) == ("Task finished · Zoo trip", "Zoo trip")


def test_an_approval_in_a_room_this_hermes_hosts_opens_the_room_and_needs_you_names_it(pushed, monkeypatch):
    # The room's own card answers it, and the Needs you row opens the room too.
    _hosted_room(monkeypatch)
    waits = []
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin.calls, "note_waiting", lambda *args, **kwargs: waits.append(kwargs) or False)
    plugin._pre_approval_request(session_key="s", session_id="s", description="rm -rf build", turn_id="t")
    [event] = pushed
    assert event["type"] == "approval.needed" and event["room"] == {"id": "conduit-1"}
    assert (event["title"], event["session_title"]) == ("Approval needed · Zoo trip", "Zoo trip")
    [wait] = waits
    assert (wait["room"], wait["title"]) == ("conduit-1", "Zoo trip")


@pytest.fixture
def muted_terminal(pushed, monkeypatch, tmp_path):
    """An approval asked in a turn from the terminal, whose replies are off: the held pushes, by their delay."""
    timers, waits, queue = [], [], []
    monkeypatch.setattr(plugin, "_later", lambda delay, work: timers.append((delay, work)) or types.SimpleNamespace(cancel=lambda: None))
    monkeypatch.setattr(plugin, "enqueue", lambda event: pushed.append(event) or True)
    monkeypatch.setattr(plugin, "_muted_approvals", {})
    monkeypatch.setattr(plugin, "_approval_routings", {})
    gate = types.ModuleType("approval.gate")
    gate.list_gateway_approvals = lambda key: [dict(entry) for entry in queue]
    gate.get_pending_gateway_approval = lambda key: dict(queue[0]) if queue else None
    monkeypatch.setitem(sys.modules, "approval", types.ModuleType("approval"))
    monkeypatch.setitem(sys.modules, "approval.gate", gate)
    monkeypatch.setattr(plugin, "_emit_notifications_clear", lambda **kwargs: None)
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: waits.append("alert"))
    monkeypatch.setattr(plugin.calls, "note_waiting", lambda *args, **kwargs: waits.append(kwargs["pushed"]) or False)
    plugin.reply_sources.ReplySourcesStore(tmp_path).set_notify("terminal", False)
    return types.SimpleNamespace(timers=timers, waits=waits, queue=queue, gate=gate, sent=pushed)


APPROVAL = dict(session_key="s", session_id="s", description="rm -rf build", command="rm -rf build", pattern_key="rm",
                surface="cli")


def test_an_approval_from_a_muted_source_notifies_only_once_its_unanswered(muted_terminal):
    # notifier issue 1777: answering at the terminal sends nothing. A terminal's
    # own prompt is never in Hermes' queue of approvals.
    plugin._pre_approval_request(**APPROVAL, turn_id="t")
    assert muted_terminal.sent == [] and muted_terminal.waits == ["alert", False], "listed and its call set at once"
    [(delay, due)] = muted_terminal.timers
    assert delay == plugin.MUTED_APPROVAL_HOLD_S < plugin.calls.ALERT_DELAY_S
    # Hermes joining the same request again neither notifies nor waits anew.
    plugin._pre_approval_request(**APPROVAL, turn_id="t", coalesced=True)
    assert len(muted_terminal.timers) == 1
    due()
    assert _types(muted_terminal.sent) == ["approval.needed"]
    assert muted_terminal.waits[-1] is True and muted_terminal.waits.count("alert") == 2, "its Approve works; no new call"
    due()
    assert len(muted_terminal.sent) == 1


def test_an_answered_or_interrupted_approval_from_a_muted_source_sends_nothing(muted_terminal):
    plugin._pre_approval_request(**APPROVAL, turn_id="t")
    # Another command's verdict in the same chat isn't its answer.
    plugin._post_approval_response(**{**APPROVAL, "command": "ls"}, choice="once")
    plugin._post_approval_response(**{**APPROVAL, "surface": "smart"}, choice="once")
    assert len(plugin._muted_approvals) == 1
    plugin._post_approval_response(**APPROVAL, choice="once")
    muted_terminal.timers[0][1]()
    assert muted_terminal.sent == [] and plugin._muted_approvals == {}


def _asked_in_the_app(muted_terminal, monkeypatch, request, **fields):
    """An approval from the terminal app, which waits in Hermes' queue."""
    monkeypatch.setattr(plugin.reply_sources, "current_platform", lambda: "cli")
    approval = {**APPROVAL, "surface": "tui", **fields}
    muted_terminal.queue.append({k: approval[k] for k in ("command", "description", "pattern_key")} | {"request_id": request})
    plugin._pre_approval_request(**approval, turn_id="t-" + request)


def test_a_stopped_approval_from_a_muted_source_sends_nothing_while_another_waits(muted_terminal, monkeypatch):
    _asked_in_the_app(muted_terminal, monkeypatch, "r1")
    muted_terminal.queue.clear()  # stopped: Hermes reports no answer
    _asked_in_the_app(muted_terminal, monkeypatch, "r2", command="ls", description="ls")
    muted_terminal.timers[0][1]()
    assert muted_terminal.sent == []
    muted_terminal.timers[1][1]()
    assert [event["body"] for event in muted_terminal.sent] == ["ls"]


def test_a_stopped_approval_asked_again_waits_its_own_time(muted_terminal, monkeypatch):
    _asked_in_the_app(muted_terminal, monkeypatch, "r1")
    muted_terminal.queue.clear()
    _asked_in_the_app(muted_terminal, monkeypatch, "r2")
    [(_, first), (_, second)] = muted_terminal.timers
    first()
    assert muted_terminal.sent == []
    second()
    assert _types(muted_terminal.sent) == ["approval.needed"]


def test_a_held_approval_goes_by_any_waiting_one_where_the_queue_cant_be_listed(muted_terminal, monkeypatch):
    del muted_terminal.gate.list_gateway_approvals
    _asked_in_the_app(muted_terminal, monkeypatch, "r1")
    muted_terminal.queue.clear()
    muted_terminal.timers[0][1]()
    assert muted_terminal.sent == []


def test_unloading_drops_the_held_approvals(muted_terminal, monkeypatch):
    monkeypatch.setattr(plugin.calls, "stop", lambda: None)
    plugin._pre_approval_request(**APPROVAL, turn_id="t")
    plugin._unload()
    muted_terminal.timers[0][1]()
    assert muted_terminal.sent == [] and plugin._muted_approvals == {}


def test_an_approval_whose_source_cant_be_told_notifies_at_once(muted_terminal, monkeypatch):
    def broken():
        raise RuntimeError("no gateway")

    monkeypatch.setattr(plugin.reply_sources, "current_platform", broken)
    plugin._pre_approval_request(**{**APPROVAL, "surface": "gateway"}, turn_id="t")
    assert _types(muted_terminal.sent) == ["approval.needed"] and muted_terminal.timers == []


def test_an_approval_from_any_other_source_notifies_at_once(muted_terminal):
    plugin._pre_approval_request(**{**APPROVAL, "surface": "gateway"}, turn_id="t")
    assert _types(muted_terminal.sent) == ["approval.needed"] and muted_terminal.timers == []
    assert muted_terminal.waits == ["alert", True]


def test_an_approval_that_cant_be_held_notifies_at_once(muted_terminal, monkeypatch):
    def refuse(delay, work):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(plugin, "_later", refuse)
    plugin._pre_approval_request(**APPROVAL, turn_id="t")
    assert _types(muted_terminal.sent) == ["approval.needed"] and plugin._muted_approvals == {}


ROUTING_PROMPT = ('[Discussion: "Zoo trip"] You are @ada, the lead of this room.\n\nMembers:\n- @ada (you)\n- @linus\n\n'
                  "The message (from the user):\n  Plan the day\n\n"
                  f"{plugin.room_rules.LEAD_ROUTING_MARK}, so you decide who takes it: pick the member(s) whose role the request "
                  "touches (yourself included when it is yours). Do not answer the message itself here; whoever you "
                  "pick answers it next.\n"
                  'Reply with only a JSON object and nothing else, for example {"assign": ["handle"]}.')


@pytest.mark.parametrize("failed", [False, True])
def test_a_room_leads_routing_pick_sends_no_push(pushed, monkeypatch, failed):
    # Hermes records the pick as "Ada gave this to Linus"; whoever takes the message answers with a push.
    _hosted_room(monkeypatch)
    alerts = []
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *args, **kwargs: alerts.append(args) or False)
    plugin._pre_llm_call(session_id="s", turn_id="t", user_message=ROUTING_PROMPT)
    plugin._post_llm_call(session_id="s", turn_id="t", user_message=ROUTING_PROMPT,
                          assistant_response='{"assign": ["linus"]}')
    plugin._on_session_end(session_id="s", turn_id="t", completed=not failed, failed=failed, interrupted=False)
    assert pushed == [] and alerts == []
    assert plugin._routing_turns == {}, "its end forgets it"
    # The lead's next turn, answering the message itself, pushes as any reply.
    plugin._pre_llm_call(session_id="s", turn_id="t2", user_message="Plan the day")
    plugin._post_llm_call(session_id="s", turn_id="t2", assistant_response="Zoo at 10, lunch at 1.")
    plugin._on_session_end(session_id="s", turn_id="t2", completed=True, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready"]


def test_a_room_message_quoting_the_routing_words_is_an_ordinary_turn(pushed, monkeypatch):
    # A participant pastes the lead's instruction: the turn answering it is no routing pick.
    _hosted_room(monkeypatch)
    prompt = ('[Discussion: "Zoo trip"] You are @linus, one participant in this room.\n\n'
              "New messages in this thread since your last turn (oldest first):\n"
              "  User (user): what does this mean?\n" + ROUTING_PROMPT.split("\n\n", 3)[3])
    plugin._pre_llm_call(session_id="s", turn_id="t", user_message=prompt)
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="It's the lead's routing prompt.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready"]


def test_the_routing_words_outside_a_room_are_an_ordinary_turn(pushed, monkeypatch):
    monkeypatch.setattr(plugin.room_rules, "room_turn", lambda session_id, home: None)
    plugin._pre_llm_call(session_id="c", turn_id="t", user_message=ROUTING_PROMPT)
    plugin._post_llm_call(session_id="c", turn_id="t", assistant_response='{"assign": ["linus"]}')
    plugin._on_session_end(session_id="c", turn_id="t", completed=True, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready"]


def test_a_muted_chat_sends_no_reply_or_failure_until_unmuted(pushed, tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *args, **kwargs: alerts.append(args) or False)
    store = plugin.chat_mute.ChatMuteStore(tmp_path)
    store.set_mute(["stored-s", "s"], 3600)
    plugin._post_llm_call(session_id="s", turn_id="t1", assistant_response="Done.")
    plugin._on_session_end(session_id="s", turn_id="t1", completed=True, failed=False, interrupted=False)
    plugin._post_llm_call(session_id="s", turn_id="t2", assistant_response="The provider returned an error.")
    plugin._on_session_end(session_id="s", turn_id="t2", completed=False, failed=True, interrupted=False)
    assert pushed == [] and alerts == [], "nor an alert call"
    plugin._post_llm_call(session_id="other", turn_id="t3", assistant_response="Done.")
    plugin._on_session_end(session_id="other", turn_id="t3", completed=True, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready"], "another chat still notifies"
    store.set_mute(["s"], 0)
    plugin._post_llm_call(session_id="s", turn_id="t4", assistant_response="Done.")
    plugin._on_session_end(session_id="s", turn_id="t4", completed=True, failed=False, interrupted=False)
    assert _types(pushed) == ["response.ready", "response.ready"]


def _sessions_db(path, rows):
    """A state.db with the columns the compaction walk reads:
    (id, parent, end_reason, model_config markers, source, started_at, ended_at)."""
    import json
    import sqlite3

    db = sqlite3.connect(path / "state.db")
    db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, parent_session_id TEXT, started_at REAL, "
               "ended_at REAL, end_reason TEXT, model_config TEXT)")
    db.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)", [
        (sid, source, parent, started, ended, reason, json.dumps(markers))
        for sid, parent, reason, markers, source, started, ended in rows])
    db.commit()
    db.close()


def test_a_muted_chat_stays_muted_after_compaction_but_not_in_a_chat_of_its_own(pushed, tmp_path):
    _sessions_db(tmp_path, [
        ("root", None, "compression", {}, "cli", 1, 10), ("next", "root", "compression", {}, "cli", 10, 20),
        ("newest", "next", None, {}, "cli", 20, None),
        # Ended by a branch, and branches a live chat leaves only as the child's marker.
        ("trunk", None, "branched", {}, "cli", 1, 10), ("branch", "trunk", None, {}, "cli", 10, None),
        ("live", None, "compression", {}, "cli", 1, 10),
        ("marked", "live", None, {"_branched_from": "live"}, "cli", 10, None),
        ("reset", "live", None, {"_reset_from": "live"}, "cli", 10, None),
        ("delegate", "live", None, {"_delegate_from": "live"}, "cli", 10, None),
        ("tool", "live", None, {}, "tool", 10, None),
        # A continuation inherits its parent's markers: only its own parent's id counts.
        ("inherits", "live", None, {"_branched_from": "elsewhere"}, "cli", 10, None),
    ])
    store = plugin.chat_mute.ChatMuteStore(tmp_path)
    for chat in ("root", "trunk", "live"):
        store.set_mute([chat], None)
    assert plugin._chat_muted("next") and plugin._chat_muted("newest"), "compaction keeps the mute"
    assert plugin._chat_muted("inherits")
    for own in ("branch", "marked", "reset", "delegate", "tool"):
        assert not plugin._chat_muted(own), f"{own} is a chat of its own"
    assert not plugin._chat_muted("unrelated")


def test_a_muted_chats_background_task_stays_quiet(pushed, tmp_path):
    _sessions_db(tmp_path, [("old", None, "compression", {}, "cli", 1, 10), ("p", "old", None, {}, "cli", 10, None)])
    store = plugin.chat_mute.ChatMuteStore(tmp_path)
    store.set_mute(["old"], 3600)
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    _subagent()
    assert pushed == [], "muted through the chat it continues"
    store.set_mute(["old"], 0)
    _subagent(child="c2")
    assert _types(pushed) == ["background_task.finished"]


# --- Off-turn pushes take the chat's home (notifier issue 1088) -------------------


@pytest.fixture
def homes(pushed, monkeypatch, tmp_path):
    """A gateway holding two profiles' loads: Hermes names a turn's home through an override
    that only that turn's context carries; anywhere else the home is the launch profile's."""
    import contextvars
    constants = sys.modules["hermes_constants"]
    yelan = tmp_path / "profiles" / "yelan"
    yelan.mkdir(parents=True)
    (yelan / "profile.yaml").write_text("display_name: Yelan\n", encoding="utf-8")
    override = contextvars.ContextVar("conduit_test_home", default=None)
    ambient = {"home": tmp_path}

    def home():
        return override.get() or ambient["home"]

    monkeypatch.setattr(constants, "get_hermes_home", home)
    monkeypatch.setattr(constants, "set_hermes_home_override", override.set, raising=False)
    monkeypatch.setattr(constants, "reset_hermes_home_override", override.reset, raising=False)
    monkeypatch.setattr(plugin, "get_hermes_home", home)
    monkeypatch.setattr(plugin, "_session_homes", {})
    sys.modules["conduit_push.session_titles"]._names.clear()
    seen = []
    monkeypatch.setattr(plugin, "enqueue", lambda event: (pushed.append(event), seen.append(home())))
    return ambient, yelan, tmp_path, seen


def test_a_background_task_finishing_off_its_turns_context_names_the_chats_profile(homes, pushed):
    ambient, yelan, launch, seen = homes
    ambient["home"] = yelan  # the turn runs in Yelan's home
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    pushed.clear(), seen.clear()
    ambient["home"] = launch  # the task reports outside it
    _subagent()
    [event] = pushed
    assert event["type"] == "background_task.finished"
    assert (event["profile"], event["profile_name"]) == ("yelan", "Yelan")
    assert seen == [yelan], "queued, and so sealed, under Yelan's home"


def test_a_chats_close_on_hermes_thread_stops_its_turn_in_the_chats_profile(homes, monkeypatch):
    ambient, yelan, launch, _ = homes
    monkeypatch.setattr(sys.modules["conduit_push.pulse"], "turns_marked", True)
    ended = []
    monkeypatch.setattr(plugin.calls, "turn_ended",
                        lambda session_id, kind, profile=None, fallback=None: ended.append((kind, profile)) or False)
    ambient["home"] = yelan
    plugin._pre_llm_call(session_id="p2", turn_id="t")
    ambient["home"] = launch
    plugin._on_session_finalize(session_id="p2")
    assert ended == [("stopped", "yelan")]


def test_a_chat_muted_in_its_own_profile_stays_quiet_when_its_task_reports_off_turn(homes, pushed):
    # Notifier issue 1109: the mute lives in the chat's home, not the launch profile's.
    ambient, yelan, launch, seen = homes
    ambient["home"] = yelan
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    plugin.chat_mute.ChatMuteStore(yelan).set_mute(["p"], 3600)
    pushed.clear(), seen.clear()
    ambient["home"] = launch
    _subagent()
    assert pushed == [], "muted in Yelan's home"
    plugin.chat_mute.ChatMuteStore(yelan).set_mute(["p"], 0)
    _subagent(child="c2")
    assert _types(pushed) == ["background_task.finished"] and seen == [yelan]


def test_a_mute_carried_through_compaction_in_the_chats_profile_holds_off_turn(homes, pushed):
    ambient, yelan, launch, _ = homes
    _sessions_db(yelan, [("old", None, "compression", {}, "cli", 1, 10), ("p", "old", None, {}, "cli", 10, None)])
    plugin.chat_mute.ChatMuteStore(yelan).set_mute(["old"], 3600)
    ambient["home"] = yelan
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._on_session_end(session_id="p", turn_id="t", completed=True, failed=False, interrupted=False)
    pushed.clear()
    ambient["home"] = launch
    _subagent()
    assert pushed == [], "the lineage is in Yelan's state.db"
    plugin.chat_mute.ChatMuteStore(yelan).set_mute(["old"], 0)
    _subagent(child="c2")
    assert _types(pushed) == ["background_task.finished"]


def test_a_held_reply_sent_to_make_room_is_sealed_under_its_chats_profile(homes, pushed, monkeypatch):
    # Another chat's turn, in another profile, sends the oldest held reply (notifier issue 1109).
    ambient, yelan, launch, seen = homes
    monkeypatch.setattr(plugin, "MAX_TURN_STARTS", 1)
    ambient["home"] = yelan
    plugin._pre_llm_call(session_id="p", turn_id="t")
    plugin._post_llm_call(session_id="p", turn_id="t", assistant_response="Done.")
    ambient["home"] = launch
    plugin._pre_llm_call(session_id="other", turn_id="t2")
    plugin._post_llm_call(session_id="other", turn_id="t2", assistant_response="Also done.")
    [event] = pushed
    assert event["session_id"] == "p" and event["profile"] == "yelan"
    assert seen == [yelan], "sent from the launch profile's turn, sealed under Yelan's home"


def test_an_unnamed_turn_ended_to_make_room_ends_in_its_chats_profile(homes, monkeypatch):
    ambient, yelan, launch, _ = homes
    ended = []
    monkeypatch.setattr(plugin, "_unnamed_ends", {})
    monkeypatch.setattr(plugin, "MAX_TURN_STARTS", 1)
    monkeypatch.setattr(plugin, "_later", lambda delay, work: object())
    monkeypatch.setattr(plugin.live_activity.reporter, "turn_ended",
                        lambda session_id, outcome: ended.append((session_id, plugin.get_hermes_home())))
    ambient["home"] = yelan
    plugin._pre_llm_call(session_id="p")
    plugin._post_llm_call(session_id="p", assistant_response="One.")
    ambient["home"] = launch
    plugin._pre_llm_call(session_id="other")
    plugin._post_llm_call(session_id="other", assistant_response="Two.")
    assert ("p", yelan) in ended and ("p", launch) not in ended


def test_a_chat_with_no_turn_seen_keeps_the_ambient_home(homes, pushed):
    ambient, yelan, launch, seen = homes
    _subagent(parent="never-seen", parent_turn="t9")
    [event] = pushed
    assert event["profile"] == "default" and seen == [launch]


def test_a_compressed_chats_pushes_name_its_first_session(monkeypatch):
    # hermes-conduit#3607: Hermes' compression moves a chat to a new session;
    # the phone threads and replaces its pushes by the first one's id.
    events = sys.modules["conduit_push.events"]
    package = sys.modules["conduit_push"]
    monkeypatch.setattr(package, "_compaction_ancestors", lambda session_id: ["s1", "s0"] if session_id == "s2" else [],
                        raising=False)
    assert events.push_event("response.ready", identifier="r:1", session_id="s2")["chat"] == "s0"
    assert events.push_event("task.done", identifier="t:1", session_id="s2")["chat"] == "s0"
    # An approval names the gateway's session key, which compression keeps,
    # so its thread already holds without one.
    assert "chat" not in events.push_event("approval.needed", identifier="a:1", session_id="agent:main:telegram:dm:7")
    assert "chat" not in events.push_event("response.ready", identifier="r:2", session_id="s0")
    assert events.redact_event(events.push_event("response.ready", identifier="r:3", session_id="s2"))["chat"] == "s0"
    monkeypatch.setattr(package, "_compaction_ancestors",
                        lambda session_id: (_ for _ in ()).throw(RuntimeError("locked")), raising=False)
    assert "chat" not in events.push_event("response.ready", identifier="r:4", session_id="s2")


def test_the_delivery_ledger_answers_by_the_runs_execution(monkeypatch):
    executions = types.ModuleType("cron.executions")
    executions.FIRER_FINISHED_STATES = frozenset({"completed", "failed", "cancelled"})
    records = {"e7": {"status": "running"}}
    executions.get_execution = lambda execution: records.get(execution)
    monkeypatch.setitem(sys.modules, "cron.executions", executions)
    cron_runs = plugin.cron_runs
    assert cron_runs.execution_id("cron:daily:e7") == "e7"
    assert cron_runs.execution_id("cron_daily_20261214_120000") is None
    assert cron_runs.delivery_confirmed("cron:daily:e7") is None, "still running: wait"
    records["e7"] = {"status": "completed", "delivery_outcome": "delivered"}
    assert cron_runs.delivery_confirmed("cron:daily:e7") is True
    records["e7"] = {"status": "completed", "delivery_outcome": "failed"}
    assert cron_runs.delivery_confirmed("cron:daily:e7") is False
    assert cron_runs.delivery_confirmed("not-a-cron-task") is False
    monkeypatch.delitem(sys.modules, "cron.executions")
    monkeypatch.setitem(sys.modules, "cron.executions", None)
    assert cron_runs.delivery_confirmed("cron:daily:e7") is False, "a Hermes without the ledger doesn't wait"


# --- What a scheduled run's push came to (notifier issue 1490) ----------------


def _run_outcome(home):
    [row] = sys.modules["conduit_push.cron_push_outcomes"].OutcomeStore(home).runs("daily")
    return row


def test_a_scheduled_runs_reply_push_is_its_outcome(pushed, runs, tmp_path):
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7", assistant_response="News.")
    plugin._on_session_end(session_id="local-run", turn_id="t", task_id="cron:daily:7",
                           completed=True, failed=False, interrupted=False)
    [event] = pushed
    row = _run_outcome(tmp_path)
    assert (row["execution_id"], row["session_id"], row["outcome"]) == ("7", "local-run", "pending")
    assert sys.modules["conduit_push.cron_push_outcomes"].watched(event)


def test_a_muted_jobs_run_is_muted_and_a_silent_one_had_nothing_to_report(pushed, runs, tmp_path, monkeypatch):
    monkeypatch.setattr(plugin.cron_runs, "muted", lambda job: job == "daily")
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7", assistant_response="News.")
    assert (_run_outcome(tmp_path)["outcome"], _run_outcome(tmp_path)["reason"]) == ("muted", "job_muted")
    monkeypatch.setattr(plugin.cron_runs, "muted", lambda job: False)
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7", assistant_response="[SILENT]")
    assert (_run_outcome(tmp_path)["outcome"], _run_outcome(tmp_path)["reason"]) == ("muted", "nothing_to_report")
    assert pushed == []


def test_a_run_chat_on_screen_is_muted_there(pushed, runs, tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "_desktop_watched", lambda session_id, started: True)
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7", assistant_response="News.")
    assert (_run_outcome(tmp_path)["outcome"], _run_outcome(tmp_path)["reason"]) == ("muted", "on_screen")


def test_a_failed_runs_notice_replaces_its_reply_as_the_outcome(pushed, runs, tmp_path):
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7", assistant_response="Oops.")
    plugin._on_session_end(session_id="local-run", turn_id="t", task_id="cron:daily:7",
                           completed=False, failed=True, interrupted=False)
    [event] = pushed
    assert event["type"] == "turn.failed"
    assert sys.modules["conduit_push.cron_push_outcomes"].watched(event)
    assert _run_outcome(tmp_path)["outcome"] == "pending"


def test_a_chats_reply_and_a_follow_up_in_a_run_chat_record_nothing(pushed, runs, tmp_path):
    plugin._post_llm_call(session_id="cron_daily_20261031_120000", turn_id="t", assistant_response="Sure.")
    plugin._post_llm_call(session_id="s", turn_id="t2", assistant_response="Hi.")
    assert not (tmp_path / "conduit-cron-push.json").exists()


def test_a_continuable_push_held_by_its_origin_chat_is_muted_there(pushed, runs, tmp_path, monkeypatch):
    _continuable_run(monkeypatch, [True], muted=True)
    assert (_run_outcome(tmp_path)["outcome"], _run_outcome(tmp_path)["reason"]) == ("muted", "chat_muted")
    _continuable_run(monkeypatch, [True], on_screen=True)
    assert (_run_outcome(tmp_path)["outcome"], _run_outcome(tmp_path)["reason"]) == ("muted", "on_screen")


def test_a_continuable_push_a_call_took_the_place_of_is_uncertain(pushed, runs, tmp_path, monkeypatch):
    monkeypatch.setattr(plugin.calls, "turn_ended", lambda *a, **k: True)
    _continuable_run(monkeypatch, [True])
    assert pushed == []
    assert (_run_outcome(tmp_path)["outcome"], _run_outcome(tmp_path)["reason"]) == ("uncertain", "call")


def test_a_calls_fallback_sent_before_the_call_returns_keeps_its_devices_outcome(pushed, runs, tmp_path, monkeypatch):
    # The relay refuses the ring fast: the call's thread sends the fallback push
    # before turn_ended returns, so the run's outcome is that push's, not the call's.
    store = sys.modules["conduit_push.cron_push_outcomes"]

    def turn_ended(session_id, outcome, *, profile, fallback):
        store.queued(fallback, "phone")
        store.settled(fallback, "phone", "delivered")
        return True
    monkeypatch.setattr(plugin.calls, "turn_ended", turn_ended)
    plugin._post_llm_call(session_id="local-run", turn_id="t", task_id="cron:daily:7", assistant_response="News.")
    plugin._on_session_end(session_id="local-run", turn_id="t", task_id="cron:daily:7",
                           completed=True, failed=False, interrupted=False)
    row = _run_outcome(tmp_path)
    assert (row["outcome"], row["final"]) == ("delivered", True)
