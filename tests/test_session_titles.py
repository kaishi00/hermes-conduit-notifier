"""Notifications carry the session's title, so a push says which chat it came from."""
import os
import importlib.util
import itertools
import pathlib
import sys
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "tools.clarify_tool" not in sys.modules:
    # The clarify middleware formats answers with the runtime's strip_recommended.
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


def _reply(**kwargs):
    """A finished turn as Hermes reports it: its reply, then its end."""
    plugin._post_llm_call(**kwargs)
    plugin._on_session_end(session_id=kwargs.get("session_id"), task_id=kwargs.get("task_id"),
                           turn_id=kwargs.get("turn_id"), completed=True, failed=False, interrupted=False)
titles = _load("conduit_push.session_titles", ROOT / "session_titles.py")
loop = _load("conduit_push.clarify_loop", ROOT / "clarify_loop.py")


class FakeSessionDB:
    titles = {"s1": "Infra"}
    by_key = {"agent:main:telegram:group:-100:7": "Infra"}
    opened = []

    def __init__(self, db_path=None):
        self.closed = False
        FakeSessionDB.opened.append(self)

    def get_session_title(self, session_id):
        return self.titles.get(session_id)

    def list_sessions_rich(self, session_key=None, limit=20, order_by_last_active=False):
        title = self.by_key.get(session_key)
        return [{"title": title}] if title else []

    def close(self):
        self.closed = True


@pytest.fixture
def sent(monkeypatch):
    events = []
    state = types.ModuleType("hermes_state")
    state.SessionDB = FakeSessionDB
    monkeypatch.setitem(sys.modules, "hermes_state", state)
    monkeypatch.setattr(plugin, "enqueue", events.append)
    FakeSessionDB.opened.clear()
    titles._cache.clear()
    titles._names.clear()
    return events


def test_a_ready_push_is_titled_with_the_session(sent):
    _reply(session_id="s1", turn_id="t1", assistant_response="Deployed.")
    assert [e.get("title") for e in sent] == ["Infra"]
    assert all(db.closed for db in FakeSessionDB.opened)


def test_an_approval_finds_its_session_by_gateway_key(sent):
    plugin._pre_approval_request(session_key="agent:main:telegram:group:-100:7", description="rm -rf build", turn_id="t2")
    assert sent[0]["title"] == "Approval needed · Infra"


def test_an_untitled_session_keeps_the_relay_copy(sent):
    _reply(session_id="unknown", turn_id="t3", assistant_response="Hi.")
    assert "title" not in sent[0]


def test_an_untitled_session_is_not_searched_for_by_gateway_key(tmp_path, monkeypatch):
    # The key lookup is a session listing, which runs inside pre_llm_call and
    # pre_tool_call. A session id is never a gateway key, so it can't match.
    listed = []

    class DB(FakeSessionDB):
        def get_session(self, session_id):
            return {"id": session_id} if session_id == "untitled" else None

        def list_sessions_rich(self, **kwargs):
            listed.append(kwargs.get("session_key"))
            return super().list_sessions_rich(**kwargs)

    state = types.ModuleType("hermes_state")
    state.SessionDB = DB
    monkeypatch.setitem(sys.modules, "hermes_state", state)

    assert titles.read_or_raise(tmp_path, "untitled") == ""
    assert listed == []
    assert titles.read_or_raise(tmp_path, "agent:main:telegram:group:-100:7") == "Infra"
    assert set(listed) == {"agent:main:telegram:group:-100:7"}  # retried on an older Hermes


def test_a_clarify_question_is_titled_on_the_middleware_path(sent, monkeypatch):
    queued = []
    monkeypatch.setattr(loop.client, "load_state", lambda: {"credential": "x"})
    monkeypatch.setattr(loop.client, "enqueue", lambda event: queued.append(event) or True)
    monkeypatch.setattr(loop.client, "poll_decision", lambda request_id: {"status": "answered", "answer": "Red"})
    monkeypatch.setattr(loop.client, "cancel_decision", lambda request_id: True)
    monkeypatch.setattr(loop, "POLL_INTERVAL_SECONDS", 0.01)
    loop.middleware(tool_name="clarify", args={"question": "Which color?", "choices": ["Red", "Blue"]},
                    next_call=lambda args: time.sleep(5), session_id="s1")
    assert queued[0]["type"] == "input.needed"
    assert queued[0]["title"] == "Input needed · Infra"


def test_a_coordinated_workstreams_question_is_named_by_its_ref_on_the_middleware_path(sent, monkeypatch):
    # Notifier issue 908: this push is how the user hears of the wait, named as the Bot Chat's work.
    queued = []
    work_tool = sys.modules["conduit_push.work_tool"]
    monkeypatch.setattr(work_tool, "wait_title", lambda session_id: "W3 · Login bug" if session_id == "s1" else "")
    monkeypatch.setattr(loop.client, "load_state", lambda: {"credential": "x"})
    monkeypatch.setattr(loop.client, "enqueue", lambda event: queued.append(event) or True)
    monkeypatch.setattr(loop.client, "poll_decision", lambda request_id: {"status": "answered", "answer": "Red"})
    monkeypatch.setattr(loop.client, "cancel_decision", lambda request_id: True)
    monkeypatch.setattr(loop, "POLL_INTERVAL_SECONDS", 0.01)
    loop.middleware(tool_name="clarify", args={"question": "Which color?", "choices": ["Red", "Blue"]},
                    next_call=lambda args: time.sleep(5), session_id="s1")
    assert (queued[0]["title"], queued[0]["session_title"]) == ("Input needed · W3 · Login bug", "W3 · Login bug")


def test_events_in_one_turn_share_one_session_store_read(sent):
    _reply(session_id="s1", turn_id="t5", assistant_response="Deployed.")
    _reply(session_id="s1", turn_id="t6", assistant_response="Again.")
    assert [e["title"] for e in sent] == ["Infra", "Infra"]
    assert len(FakeSessionDB.opened) == 1


def test_a_failing_close_does_not_escape(sent, monkeypatch):
    def broken_close(self):
        raise RuntimeError("already closed")

    monkeypatch.setattr(FakeSessionDB, "close", broken_close)
    _reply(session_id="s1", turn_id="t7", assistant_response="Deployed.")
    assert sent[0]["title"] == "Infra"


def test_no_session_store_keeps_the_relay_copy(monkeypatch):
    titles._cache.clear()
    events = []
    monkeypatch.setitem(sys.modules, "hermes_state", None)
    monkeypatch.setattr(plugin, "enqueue", events.append)
    _reply(session_id="s1", turn_id="t4", assistant_response="Hi.")
    assert "title" not in events[0]


def test_a_failed_read_is_retried_on_the_next_event(sent, monkeypatch):
    def locked(self, session_id):
        raise RuntimeError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(FakeSessionDB, "get_session_title", locked)
        _reply(session_id="s1", turn_id="t8", assistant_response="Deployed.")
    _reply(session_id="s1", turn_id="t9", assistant_response="Again.")
    assert "title" not in sent[0]
    assert sent[1]["title"] == "Infra"


def test_a_session_titled_after_its_first_reply_shows_the_title_next_time(sent, monkeypatch):
    _reply(session_id="s2", turn_id="t10", assistant_response="Hi.")
    monkeypatch.setitem(FakeSessionDB.titles, "s2", "Groceries")
    _reply(session_id="s2", turn_id="t11", assistant_response="Again.")
    assert "title" not in sent[0]
    assert sent[1]["title"] == "Groceries"


def test_without_an_id_lookup_the_gateway_key_still_resolves(sent, monkeypatch):
    monkeypatch.delattr(FakeSessionDB, "get_session_title")
    plugin._pre_approval_request(session_key="agent:main:telegram:group:-100:7", description="rm -rf build", turn_id="t12")
    assert sent[0]["title"] == "Approval needed · Infra"


def test_profiles_do_not_share_cached_titles(sent, monkeypatch):
    homes = itertools.cycle([pathlib.Path("/profiles/a"), pathlib.Path("/profiles/b")])
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: next(homes))

    class PerProfileDB(FakeSessionDB):
        def get_session_title(self, session_id):
            return "Work" if str(self.home).startswith("/profiles/a") else "Home"

        def __init__(self, db_path=None):
            super().__init__(db_path)
            self.home = db_path

    monkeypatch.setattr(sys.modules["hermes_state"], "SessionDB", PerProfileDB)
    assert titles.title("s1") == "Work"
    assert titles.title("s1") == "Home"


def test_a_bot_chat_push_is_titled_with_its_bot(sent, monkeypatch):
    monkeypatch.setitem(FakeSessionDB.titles, "bot", "Bot Chat")
    homes = iter([pathlib.Path("/h/.hermes/profiles/scout"), pathlib.Path("/h/.hermes")])
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: next(homes))
    assert titles.title("bot") == "Scout", "an unnamed bot by its id, capitalized as Conduit shows it"
    assert titles.title("bot") == "Hermes", "an unnamed main bot by Conduit's name for it"


def test_a_bot_chat_push_is_titled_with_the_name_the_bots_list_shows(sent, monkeypatch, tmp_path):
    monkeypatch.setitem(FakeSessionDB.titles, "bot", "Bot Chat")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    meta = tmp_path / "profile.yaml"
    # The default profile, named in Hermes: its Bot Mode title wins, as on Desktop and in Conduit's Bots list.
    meta.write_text("display_name: Main\nui_meta:\n  hermes-bots:\n    title: '  Nova  Prime '\n", encoding="utf-8")
    assert titles.title("bot") == "Nova Prime"
    assert titles.bot_name() == "Nova Prime"
    titles._cache.clear()
    titles._names.clear()
    meta.write_text("display_name: Main\nui_meta:\n  hermes-bots:\n    color: red\n", encoding="utf-8")
    assert titles.title("bot") == "Main"
    titles._cache.clear()
    titles._names.clear()
    meta.write_text("description: x\n", encoding="utf-8")
    assert titles.title("bot") == "Hermes"
    assert titles.bot_name() == "", "an unnamed bot sends no name"
    titles._cache.clear()
    titles._names.clear()
    meta.write_text("display_name: default\n", encoding="utf-8")
    assert titles.title("bot") == "Hermes", "a name that is only the id names it no more than the id"
    titles._cache.clear()
    titles._names.clear()
    meta.write_text(": not yaml [", encoding="utf-8")
    assert titles.title("bot") == "Hermes"
    # A chat that isn't a Bot Chat keeps its own title.
    assert titles.title("s1") == "Infra"


def test_a_reply_and_its_call_carry_the_bots_name(sent, monkeypatch, tmp_path):
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    (tmp_path / "profile.yaml").write_text("display_name: Nova\n", encoding="utf-8")
    _reply(session_id="s1", turn_id="t9", assistant_response="Deployed.")
    assert sent[0]["profile_name"] == "Nova"
    calls = _load("conduit_push.calls", ROOT / "calls.py")
    event = calls.call_event({"id": "w" * 12, "title": "Deploy", "session_ids": ["s1"]}, "done", session_id="s1", profile="default")
    assert event["profile"] == "default"
    assert event["profile_name"] == "Nova"
    # The call says who's calling (issue 2540), and what it waits on.
    assert event["title"] == "Nova wants to talk"
    asked = calls.call_event({"id": "q" * 12, "title": "", "session_ids": ["s1"]}, "question", session_id="s1", profile="default")
    assert asked["body"] == "Nova has a question for you."
    (tmp_path / "profile.yaml").write_text("display_name: default\n", encoding="utf-8")
    titles._names.clear()
    unnamed = calls.call_event({"id": "u" * 12, "title": "", "session_ids": ["s1"]}, "approval", session_id="s1", profile="default")
    assert unnamed["title"] == "Hermes wants to talk", "an unnamed main bot is Hermes, as Conduit names it"
    assert unnamed["body"] == "Hermes needs your OK."
    assert titles.shown_name("", "research") == "Research"
    assert titles.shown_name("research", "research") == "Research", "a name that is only the id"


def test_a_reply_carries_the_profile_whose_home_it_ran_in(sent, monkeypatch, tmp_path):
    # Build 283: one gateway held Yelan's and Zhongli's loads of the plugin,
    # and the load-time profile named only the last to load, so Yelan's push
    # carried Zhongli's profile and Conduit drew Zhongli's picture on it.
    home = tmp_path / "profiles" / "yelan"
    home.mkdir(parents=True)
    (home / "profile.yaml").write_text("display_name: Yelan\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: home)
    monkeypatch.setattr(plugin, "_profile", "zhongli")
    _reply(session_id="s1", turn_id="t10", assistant_response="Done.")
    assert sent[0]["profile"] == "yelan"
    assert sent[0]["profile_name"] == "Yelan"
    assert titles.current_profile("zhongli") == "yelan"
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    assert titles.current_profile("zhongli") == "default", "the default home is the default profile"


def test_an_approval_and_a_failure_carry_the_profile_whose_home_they_ran_in(sent, monkeypatch, tmp_path):
    # Issue 1088: the pushes that aren't a reply name the turn's profile too.
    home = tmp_path / "profiles" / "yelan"
    home.mkdir(parents=True)
    (home / "profile.yaml").write_text("display_name: Yelan\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: home)
    monkeypatch.setattr(plugin, "_profile", "zhongli")
    monkeypatch.setattr(plugin.calls, "turn_ended", lambda *args, **kwargs: False)
    monkeypatch.setattr(plugin.calls, "failed_turn", lambda *args, **kwargs: False)
    plugin._pre_approval_request(session_key="s1", session_id="s1", description="Delete the build folder",
                                 turn_id="t11", pattern_key="rm", command="rm -rf build")
    plugin._post_llm_call(session_id="s1", turn_id="t12", assistant_response="The provider returned an error.")
    plugin._on_session_end(session_id="s1", turn_id="t12", completed=False, failed=True, interrupted=False)
    pushes = {event["type"]: event for event in sent}
    for kind in ("approval.needed", "turn.failed"):
        assert (pushes[kind]["profile"], pushes[kind]["profile_name"]) == ("yelan", "Yelan"), kind


@pytest.mark.parametrize("kept,shown", [("Login bug · 6e69f0b9322f", "Login bug"), ("Login bug · build 6e69", "Login bug · build 6e69"),
                                        ("6e69f0b9322f", "6e69f0b9322f")])
def test_a_workstreams_title_leaves_out_the_code_hermes_adds(monkeypatch, kept, shown):
    titles._cache.clear()
    monkeypatch.setattr(titles, "_home", lambda: pathlib.Path("/h"))
    monkeypatch.setattr(titles, "_read", lambda home, key: kept)
    assert titles.title("work-1") == shown and titles.titled("Approval needed", "work-1") == f"Approval needed · {shown}"
    titles._cache.clear()


ROUTE = "agent:main:local:dm:local-1"


@pytest.mark.parametrize("asked,opens", [
    ({"session_key": ROUTE, "session_id": "local-1"}, "local-1"),
    ({"session_key": ROUTE, "session_id": "local-1b"}, "local-1b"),  # the chat, once compacted
    ({"session_key": ROUTE}, "local-1"),  # a Hermes that names no turn session
    ({"session_key": ROUTE, "session_id": "agent-2"}, "local-1"),  # an agent's agent: the chat they work for
    ({"session_key": ROUTE, "session_id": "agent-4"}, "local-1"),  # agent-3, which started it, has ended
    ({"session_key": "agent:main:telegram:dm:7", "session_id": "agent-2"}, "local-1"),
    ({"session_key": "agent:main:telegram:dm:7", "session_id": "tg-1"}, "tg-1"),
    ({"session_key": "agent:main:telegram:dm:7"}, None),  # no session to name
    ({"session_key": "s1", "session_id": "s1"}, None),  # the key is the session: nothing to add
])
def test_an_approvals_push_and_needs_you_row_name_the_chat_to_open(sent, monkeypatch, asked, opens):
    # Issue 2076: Hermes asks under its routing key, which session.resume refuses.
    waits = []
    monkeypatch.setattr(plugin.calls.CallStore, "note_waiting", lambda self, ids, kind, **detail: waits.append(ids))
    monkeypatch.setattr(plugin, "_child_parents", {"agent-1": "local-1", "agent-2": "agent-1", "agent-4": "agent-3"})
    plugin._pre_approval_request(**asked, description="Delete the build folder", turn_id="t1",
                                 pattern_key="rm", command="rm -rf build")
    push, = [event for event in sent if event["type"] == "approval.needed"]
    assert push.get("stored_session_id") == opens
    # Approve, Deny and the clear go by Hermes' key, as before.
    assert push["session_id"] == push["decision"]["session_key"] == asked["session_key"]
    assert waits[0][0] == (opens or asked["session_key"]) and asked["session_key"] in waits[0]
    assert sys.modules["conduit_push.events"].redact_event(push).get("stored_session_id") == opens
