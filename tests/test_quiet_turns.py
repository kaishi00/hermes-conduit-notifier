"""Each reply's push decision, kept for Conduit for desktop (quiet_turns.py):
a reply the phone hears nothing about stays quiet on the computer too."""
import importlib.util
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_turn_end_pushes import plugin, pushed  # noqa: F401 — the fixture

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


quiet_turns = _load("conduit_quiet_turns_test", ROOT / "quiet_turns.py")
api = _load("conduit_plugin_api_quiet_turns", ROOT / "dashboard" / "plugin_api.py")


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_the_newest_decision_of_a_chat_answers(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    assert store.newest(["a"]) is None
    store.note("a", True)
    clock.now += 5
    assert store.newest(["a"]) == {"session_id": "a", "quiet": True, "age_s": 5.0}
    store.note("a", False)
    assert store.newest(["a"]) == {"session_id": "a", "quiet": False, "age_s": 0.0}
    assert len(store._load()["turns"]) == 2, "each turn's decision stays while it's young"
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_a_chat_is_found_under_any_of_its_sessions_newest_first(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    store.note("root", False)
    clock.now += 3
    store.note("tip", True)
    clock.now += 1
    assert store.newest(["root", "tip"]) == {"session_id": "tip", "quiet": True, "age_s": 1.0}
    assert store.newest(["other"]) is None


def test_since_answers_decisions_after_a_cursor_oldest_first(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    assert store.since() == []
    store.note("a", False, place="Release")
    clock.now += 5
    store.note("b", True)
    clock.now += 5
    store.note("a", True)  # a chat's earlier decision stays, for a poll that hasn't read it
    assert store.since() == [{"id": "a", "quiet": False, "at": 1000.0, "place": "Release"},
                             {"id": "b", "quiet": True, "at": 1005.0},
                             {"id": "a", "quiet": True, "at": 1010.0}]
    assert store.since(after=1005.0) == [{"id": "a", "quiet": True, "at": 1010.0}]
    assert store.since(after=1010.0) == []
    # A cursor that isn't a finite number asks for everything kept.
    assert store.since(after="soon") == store.since()
    assert store.since(after=float("inf")) == store.since()
    clock.now += quiet_turns.MAX_AGE_S + 1
    assert store.since() == [], "a decision older than MAX_AGE_S answers nothing"
    store.note("c", False)
    assert store.since() == [{"id": "c", "quiet": False, "at": clock.now}]


def test_old_decisions_answer_nothing_and_the_file_stays_small(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    store.note("old", True)
    clock.now += quiet_turns.MAX_AGE_S + 1
    assert store.newest(["old"]) is None
    for n in range(quiet_turns.MAX_TURNS + 5):
        store.note(f"s{n}", True)
    turns = store._load()["turns"]
    assert len(turns) == quiet_turns.MAX_TURNS and turns[-1]["id"] == f"s{quiet_turns.MAX_TURNS + 4}"
    assert all(entry["id"] != "old" for entry in turns)


def test_a_cursor_reaches_back_a_day_for_the_replies_a_phone_missed(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    store.note("read", False)
    cursor = clock.now
    clock.now += 60
    store.note("missed", False)
    store.note("quiet", True)
    store.note("failed", False, turn_id="t1")
    store.ended("failed", "t1")
    clock.now += quiet_turns.MAX_AGE_S + 1
    assert [row["id"] for row in store.since(cursor)] == ["missed"], "quiet and failed ones age out as before"
    assert len(store._load()["turns"]) == 4
    store.note("new", False)  # a write drops the old decisions no phone is owed
    assert [row["id"] for row in store._load()["turns"]] == ["read", "missed", "new"]
    assert [row["id"] for row in store.since(cursor)] == ["missed", "new"]
    # Without a cursor, or from a phone's first poll, only the last few minutes.
    assert [row["id"] for row in store.since()] == ["new"]
    assert [row["id"] for row in store.since(0)] == ["new"]
    assert store.newest(["missed"]) is None, "no turn just ended there"
    clock.now += quiet_turns.REPLY_AGE_S
    assert [row["id"] for row in store.since(cursor)] == ["new"]
    clock.now += 1
    assert store.since(cursor) == []


def test_quiet_turns_never_push_out_an_unread_reply(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    store.note("unread", False)
    for n in range(quiet_turns.MAX_TURNS + 5):
        clock.now += 1
        store.note(f"q{n}", True)
    turns = store._load()["turns"]
    assert turns[0]["id"] == "unread" and len(turns) == quiet_turns.MAX_TURNS + 1
    for n in range(quiet_turns.MAX_TURNS):
        clock.now += 1
        store.note(f"r{n}", False)
    heard = [row["id"] for row in store.since(1) if not row["quiet"]]
    assert len(heard) == quiet_turns.MAX_TURNS and heard[0] == "r0", "the oldest reply goes first"


def test_a_reply_no_phone_is_pushed_is_left_out_of_a_catch_up(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    store.note("watched", False, unsent=True)
    assert store.newest(["watched"])["quiet"] is False, "the desktop's answer is the same"
    assert [row["id"] for row in store.since(1)] == ["watched"], "as before while it's young"
    clock.now += quiet_turns.MAX_AGE_S + 1
    assert store.since(1) == []
    store.note("new", False)
    assert [row["id"] for row in store._load()["turns"]] == ["new"]


@pytest.mark.parametrize("held", ["_desktop_watched", "_conduit_watched", "_computer_in_use", "_chat_muted",
                                  "_source_notifies"])
def test_the_hook_marks_a_reply_it_pushes_to_no_phone(pushed, tmp_path, monkeypatch, held):  # noqa: F811
    monkeypatch.setattr(plugin, held, lambda *args: held != "_source_notifies")
    plugin._post_llm_call(session_id="bc", turn_id="t1", assistant_response="Done.")
    plugin._on_session_end(session_id="bc", turn_id="t1", completed=True)
    (row,) = quiet_turns.QuietTurnStore(tmp_path).since()
    assert pushed == [] and row["unsent"] is True and row["quiet"] is False


def test_a_turn_that_ended_unanswered_marks_only_its_own_decision(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    store.note("a", False, turn_id="t1")
    clock.now += 1
    store.note("a", False, turn_id="t2")
    store.ended("a", "t2")
    store.ended("a", "")  # a turn with no id marks nothing
    store.ended("b", "t1")  # nor another chat's turn of the same id
    assert store.since() == [{"id": "a", "quiet": False, "at": 1000.0, "turn": "t1"},
                             {"id": "a", "quiet": False, "at": 1001.0, "turn": "t2", "failed": True}]
    assert store.newest(["a"])["quiet"] is False, "the desktop's answer is the same"


def test_a_failed_turns_end_marks_its_decision_and_an_answered_ones_doesnt(pushed, tmp_path):  # noqa: F811
    store = quiet_turns.QuietTurnStore(tmp_path)
    plugin._post_llm_call(session_id="bc", turn_id="t1", assistant_response="Done.")
    plugin._on_session_end(session_id="bc", turn_id="t1", completed=True)
    plugin._post_llm_call(session_id="bc", turn_id="t2", assistant_response="Error: the model refused.")
    plugin._on_session_end(session_id="bc", turn_id="t2", failed=True)
    assert [(entry["turn"], entry.get("failed", False)) for entry in store.since()] == [("t1", False), ("t2", True)]


def test_a_pushed_failure_is_loud_and_one_kept_quiet_stays_quiet(pushed, tmp_path, monkeypatch):  # noqa: F811
    store = quiet_turns.QuietTurnStore(tmp_path)
    monkeypatch.setattr(plugin, "_waits_only_turn", lambda turn_id, end=False: True)
    plugin._post_llm_call(session_id="bc", turn_id="t1", assistant_response="Error: the model refused.")
    assert store.newest(["bc"])["quiet"] is True
    plugin._on_session_end(session_id="bc", turn_id="t1", failed=True)
    assert [event["type"] for event in pushed] == ["turn.failed"] and store.newest(["bc"])["quiet"] is False
    assert store.since()[0]["failed"] is True, "the replies feed still leaves it out"
    pushed.clear()
    monkeypatch.setattr(plugin, "_chat_muted", lambda session_id: True)
    plugin._post_llm_call(session_id="bc", turn_id="t2", assistant_response="Error: the model refused.")
    plugin._on_session_end(session_id="bc", turn_id="t2", failed=True)
    assert pushed == [] and store.newest(["bc"])["quiet"] is True


@pytest.mark.parametrize("content", ["not json", "[]", '{"turns": [{"id": "a", "quiet": "yes", "at": 1000}]}'])
def test_a_file_that_cant_be_read_answers_nothing(tmp_path, content):
    (tmp_path / quiet_turns.FILE_NAME).write_text(content, encoding="utf-8")
    assert quiet_turns.QuietTurnStore(tmp_path, Clock()).newest(["a"]) is None


def test_an_unreadable_file_is_not_overwritten(tmp_path, monkeypatch):
    store = quiet_turns.QuietTurnStore(tmp_path, Clock())
    store.note("a", True)
    saved = store.path.read_text(encoding="utf-8")

    def unreadable(self, *args, **kwargs):
        raise PermissionError("busy")

    monkeypatch.setattr(type(store.path), "read_text", unreadable)
    with pytest.raises(OSError):
        store.note("b", False)
    assert store.newest(["a"]) is None, "a read that fails answers nothing"
    monkeypatch.undo()
    assert store.path.read_text(encoding="utf-8") == saved


def test_a_silent_reply_and_a_waits_only_answer_are_kept_quiet_and_a_reply_is_not(pushed, tmp_path, monkeypatch):  # noqa: F811
    store = quiet_turns.QuietTurnStore(tmp_path)
    plugin._post_llm_call(session_id="bc", turn_id="t1", assistant_response="[SILENT]")
    assert store.newest(["bc"])["quiet"] is True
    plugin._post_llm_call(session_id="bc", turn_id="t2", assistant_response="W2 is done.")
    assert store.newest(["bc"])["quiet"] is False
    monkeypatch.setattr(plugin, "_waits_only_turn", lambda turn_id, end=False: turn_id == "t3")
    plugin._post_llm_call(session_id="bc", turn_id="t3", assistant_response="W3 needs your OK above.")
    assert store.newest(["bc"])["quiet"] is True


def test_a_store_that_cant_be_written_never_breaks_the_turn(pushed, monkeypatch):  # noqa: F811
    def broken(self, session_id, quiet):
        raise OSError("read-only")

    monkeypatch.setattr(plugin.quiet_turns.QuietTurnStore, "note", broken)
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="Done.")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    assert [event["type"] for event in pushed] == ["response.ready"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api.notifications, "_cron_home", lambda: tmp_path)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_the_route_answers_a_chats_newest_decision(client, tmp_path):
    assert client.get(f"{BASE}/notifications/quiet-turns", params={"session_id": "a"}).json() == {"ok": True, "turn": None}
    api.notifications._quiet_turns().QuietTurnStore(tmp_path).note("a", True)
    response = client.get(f"{BASE}/notifications/quiet-turns", params=[("session_id", "x"), ("session_id", "a")])
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    turn = response.json()["turn"]
    assert turn["session_id"] == "a" and turn["quiet"] is True and turn["age_s"] < 5


def test_the_route_refuses_a_request_without_ids(client):
    assert client.get(f"{BASE}/notifications/quiet-turns").status_code == 400
    many = [("session_id", f"s{n}") for n in range(quiet_turns.MAX_IDS + 1)]
    assert client.get(f"{BASE}/notifications/quiet-turns", params=many).status_code == 400


def test_the_route_finds_a_compacted_chats_decision_under_its_older_id(client, tmp_path):
    from test_chat_mute import _sessions

    _sessions(tmp_path, [("root", None, "compression", {}, 1, 10), ("tip", "root", None, {}, 10, None)])
    api.notifications._quiet_turns().QuietTurnStore(tmp_path).note("tip", True)
    turn = client.get(f"{BASE}/notifications/quiet-turns", params={"session_id": "root"}).json()["turn"]
    assert turn["session_id"] == "tip" and turn["quiet"] is True


@pytest.mark.parametrize('mode,expected', [('progress', True), ('dispatch', False), ('passive', False)])
def test_candidate_hook_decision_roundtrips_through_actual_route(client, tmp_path, pushed, monkeypatch, mode, expected):
    from test_explicit_progress_only import mark, dispatch_background, finish
    # Pairing is a synthetic local state, never real credentials.
    monkeypatch.setattr(plugin.notify_tool.client, 'load_state', lambda: {'paired':True})
    plugin.explicit_progress.readiness.clear()
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    if mode == 'progress':
        mark()
    elif mode == 'dispatch':
        dispatch_background()
        plugin._pre_tool_call(session_id='explicit-parent', turn_id='explicit-turn', tool_name='terminal', args={})
    else:
        plugin.notify_tool.handle({'title':'Update', 'body':'Answer.', 'quiet':True}, session_id='explicit-parent')
    finish()
    reply = client.get(f'{BASE}/notifications/quiet-turns', params={'session_id':'explicit-parent'})
    assert reply.status_code == 200
    assert reply.json()['turn']['quiet'] is expected
    assert reply.json()['turn']['session_id'] == 'explicit-parent'
    assert [e['type'] for e in pushed] == ([] if expected else ['response.ready'])
    if mode == 'passive':
        assert pushed[0]['level'] == 'passive'
    plugin.explicit_progress.readiness.clear()


def test_a_report_no_turn_answered_is_for_the_feed_alone(tmp_path):
    # notifier issue 1798: a scheduled report shown in a Bot Chat. The desktop
    # asks about the turn that just ended, so the report never answers for it.
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    store.note("bot-chat", True, turn_id="t")
    store.note("bot-chat", False, "Morning news", no_turn=True)
    assert store.newest(["bot-chat"])["quiet"] is True
    assert [(row["quiet"], row.get("place")) for row in store.since(0)] == [(True, None), (False, "Morning news")]


def test_a_decision_an_older_plugin_kept_is_no_catch_up(tmp_path):
    """It didn't say whether the reply went to a phone."""
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    with store._locked() as state:
        state["turns"] = [{"id": "older", "quiet": False, "at": clock.now}]
    assert [row["id"] for row in store.since(1)] == ["older"]
    clock.now += quiet_turns.MAX_AGE_S + 1
    assert store.since(1) == []


def test_a_reply_a_call_replaced_is_left_out_of_a_catch_up(tmp_path):
    clock = Clock()
    store = quiet_turns.QuietTurnStore(tmp_path, clock)
    store.note("chat", False)
    clock.now += 1
    store.note("chat", False)
    store.held("chat")
    store.held("other")
    clock.now += quiet_turns.MAX_AGE_S + 1
    assert [row["at"] for row in store.since(1)] == [1000.0], "only the newest one"
