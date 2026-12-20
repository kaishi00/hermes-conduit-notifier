import os
import contextlib
import contextvars
import importlib.util
import json
import pathlib
import queue
import sqlite3
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_voice", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()
_queue_voice_call_end = api.voice_calls._queue_voice_call_end

_active_profile = contextvars.ContextVar("active_profile", default=None)


# Mirrors hermes_state_errors.
class CompressionSessionClosedError(RuntimeError):
    pass


class CompressionSessionBusyError(RuntimeError):
    pass


class SessionCompressionInProgressError(CompressionSessionBusyError):
    pass


class FakeStore:
    """One profile's state.db: sessions, messages, state_meta."""

    def __init__(self):
        self.sessions = {}
        self.messages = {}
        self.meta = {}
        self.titles = {}
        self.fail_append = None


class FakeSessionDB:
    stores = {}

    def __init__(self, db_path=None):
        self.path = Path(db_path)
        self.store = FakeSessionDB.stores.setdefault(self.path.parent.name, FakeStore())
        self.closed = False

    def close(self):
        self.closed = True

    def get_meta(self, key):
        return self.store.meta.get(key)

    def set_meta(self, key, value):
        self.store.meta[key] = value

    def get_session(self, session_id):
        return self.store.sessions.get(session_id)

    def ensure_session(self, session_id, source="unknown", model=None, **kwargs):
        self.store.sessions.setdefault(session_id, {"id": session_id, "source": source, "model": model,
                                                    "end_reason": None, **kwargs})
        self.store.messages.setdefault(session_id, [])
        return session_id

    def set_session_title(self, session_id, title):
        if title in self.store.titles.values():
            raise ValueError("title in use")
        self.store.titles[session_id] = title
        return True

    def get_session_title(self, session_id):
        return self.store.titles.get(session_id)

    def get_session_title_source(self, session_id):
        return "user" if session_id in self.store.titles else None

    def delete_session(self, session_id):
        self.store.sessions.pop(session_id, None)
        self.store.messages.pop(session_id, None)
        self.store.titles.pop(session_id, None)
        return True

    def end_session(self, session_id, end_reason):
        row = self.store.sessions[session_id]
        if row["end_reason"] is None:
            row["end_reason"] = end_reason

    def _check(self, session_id):
        if self.store.fail_append:
            raise self.store.fail_append
        # Hermes' write guard: only a row that compression closed refuses appends.
        if self.store.sessions[session_id]["end_reason"] == "compression":
            raise CompressionSessionClosedError(session_id)

    def has_platform_message_id(self, session_id, platform_message_id):
        return any(m.get("platform_message_id") == platform_message_id
                   for m in self.store.messages.get(session_id, []))

    def append_message(self, session_id, role, content=None, timestamp=None, **kwargs):
        self._check(session_id)
        self.store.messages[session_id].append({"role": role, "content": content, "timestamp": timestamp})

    def append_messages_batch(self, session_id, messages, **kwargs):
        self._check(session_id)
        self.store.messages[session_id].extend(dict(message) for message in messages)
        return len(messages)

    def get_messages(self, session_id, **kwargs):
        return list(self.store.messages.get(session_id, []))


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    monkeypatch.setattr(api.voice_calls, "_voice_write_limiter",
                        api.core._MintLimiter(api.voice_calls.VOICE_WRITE_LIMIT, api.voice_calls.VOICE_WRITE_WINDOW_S))
    monkeypatch.setattr(api.voice_calls, "_voice_read_limiter",
                        api.core._MintLimiter(api.voice_calls.VOICE_READ_LIMIT, api.voice_calls.VOICE_WRITE_WINDOW_S))
    FakeSessionDB.stores = {}
    entered = []
    # A save that stores new turns ends its call; these tests record that
    # instead of running it (the call-end tests below run it).
    ends = []

    def queue_end(*args, chat_call=False):
        ends.append((*args, "chat") if chat_call else args)

    monkeypatch.setattr(api.voice_calls, "_queue_voice_call_end", queue_end)

    def home():
        return tmp_path / (_active_profile.get() or "default")

    @contextlib.contextmanager
    def scope(profile):
        entered.append(profile)
        token = _active_profile.set(profile)
        try:
            yield
        finally:
            _active_profile.reset(token)

    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = home
    profiles = types.ModuleType("hermes_cli.web_server_profiles")
    profiles._config_profile_scope = scope
    state = types.ModuleType("hermes_state")
    state.SessionDB = FakeSessionDB
    ids = types.ModuleType("hermes_state_ids")
    counter = iter(range(1, 1000))
    ids.new_session_id = lambda: f"20260930_120000_{next(counter):012x}"
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_profiles", profiles)
    monkeypatch.setitem(sys.modules, "hermes_state", state)
    monkeypatch.setitem(sys.modules, "hermes_state_ids", ids)
    return types.SimpleNamespace(stores=FakeSessionDB.stores, entered=entered, ends=ends)


@pytest.fixture
def client(hermes):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def turns(*pairs, start=0):
    return [{"index": start + i, "role": role, "text": text, "at": 1_780_000_000 + i}
            for i, (role, text) in enumerate(pairs)]


def save(client, **body):
    body.setdefault("engine", "gemini-live")
    body.setdefault("call_id", "call-1")
    return client.post(f"{BASE}/voice/sessions", json=body)


# --- Saving -------------------------------------------------------------------


def test_first_save_creates_a_desktop_session_without_a_model(client, hermes):
    response = save(client, title="Voice call", turns=turns(("user", "hi"), ("assistant", "hello")))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["ok"] and body["created"] and body["written"] == 2 and body["appended"] == 2
    store = hermes.stores["default"]
    row = store.sessions[body["session_id"]]
    # The source is the agent's platform and the model is restored on resume:
    # a saved call must look exactly like a Conduit chat.
    assert row["source"] == "desktop" and row["model"] is None
    assert row["end_reason"] == api.voice_calls.VOICE_END_REASON
    assert [m["content"] for m in store.messages[body["session_id"]]] == ["hi", "hello"]
    assert store.messages[body["session_id"]][0]["timestamp"] == 1_780_000_000
    assert store.titles[body["session_id"]] == "Voice call"


@pytest.mark.parametrize("engine", ["gpt-live", "grok-live", "local-live"])
def test_first_save_tags_the_session_as_a_call(client, hermes, engine):
    session_id = save(client, engine=engine, turns=turns(("user", "hi"))).json()["session_id"]
    tags = client.get(f"{BASE}/voice/tags").json()["tags"]
    assert tags == {session_id: {"kind": "call", "engine": engine}}


def _archives_like_hermes(monkeypatch, fail=False):
    """Hermes' idle-sweep archive: stamps auto_archived only on rows it hides."""
    def archive(self, session_id):
        if fail:
            raise RuntimeError("database is locked")
        row = self.store.sessions[session_id]
        if not row.get("archived"):
            row["archived"] = row["auto_archived"] = 1
        return True
    monkeypatch.setattr(FakeSessionDB, "_auto_archive_lineage", archive, raising=False)


@pytest.mark.parametrize("engine", ["gemini-live", "gpt-live", "grok-live", "local-live"])
def test_a_standalone_call_is_auto_archived_when_it_ends(client, hermes, monkeypatch, engine):
    # hermes-conduit#1124: kept out of Desktop's list, back once someone types in it.
    _archives_like_hermes(monkeypatch)
    session_id = save(client, engine=engine, turns=turns(("user", "hi"), ("assistant", "hello"))).json()["session_id"]
    row = hermes.stores["default"].sessions[session_id]
    assert row["archived"] == 1 and row["auto_archived"] == 1
    assert row["end_reason"] == api.voice_calls.VOICE_END_REASON


def test_a_resumed_call_leaves_the_archive_flag_as_the_user_left_it(client, hermes, monkeypatch):
    _archives_like_hermes(monkeypatch)
    first = save(client, turns=turns(("user", "hi"))).json()
    row = hermes.stores["default"].sessions[first["session_id"]]
    row["archived"] = row["auto_archived"] = 0  # un-archived in Desktop or Conduit
    again = save(client, session_id=first["session_id"], call_id="call-2", turns=turns(("user", "again"))).json()
    assert again["appended"] == 1 and row["archived"] == 0


def test_a_retried_create_archives_a_row_its_first_attempt_left_unfinished(client, hermes, monkeypatch):
    first = save(client, turns=turns(("user", "hi"))).json()
    store = hermes.stores["default"]
    assert "archived" not in store.sessions[first["session_id"]]
    store.meta[api.voice_calls.VOICE_TAGS_KEY] = "{}"  # the first attempt died before tagging, so before archiving
    _archives_like_hermes(monkeypatch)
    again = save(client, turns=turns(("user", "hi"))).json()
    assert again["session_id"] == first["session_id"] and not again["created"]
    assert store.sessions[first["session_id"]]["archived"] == 1


def test_a_retried_create_heals_an_archive_that_failed(client, hermes, monkeypatch):
    _archives_like_hermes(monkeypatch, fail=True)
    first = save(client, turns=turns(("user", "hi"))).json()
    row = hermes.stores["default"].sessions[first["session_id"]]
    assert "archived" not in row
    _archives_like_hermes(monkeypatch)
    save(client, turns=turns(("user", "hi")))
    assert row["archived"] == 1
    tags = client.get(f"{BASE}/voice/tags").json()["tags"]
    assert tags[first["session_id"]] == {"kind": "call", "engine": "gemini-live", "archived": True}


def test_a_retried_create_leaves_an_un_archive_alone(client, hermes, monkeypatch):
    _archives_like_hermes(monkeypatch)
    first = save(client, turns=turns(("user", "hi"))).json()
    row = hermes.stores["default"].sessions[first["session_id"]]
    row["archived"] = row["auto_archived"] = 0  # the user kept it as a chat
    again = save(client, turns=turns(("user", "hi"))).json()
    assert again["session_id"] == first["session_id"] and row["archived"] == 0


def test_an_older_host_or_a_failed_archive_keeps_the_call_listed_and_saved(client, hermes, monkeypatch):
    plain = save(client, turns=turns(("user", "hi"))).json()
    assert plain["created"] and "archived" not in hermes.stores["default"].sessions[plain["session_id"]]
    _archives_like_hermes(monkeypatch, fail=True)
    failed = save(client, call_id="call-2", turns=turns(("user", "hello"))).json()
    assert failed["created"] and failed["written"] == 1
    assert "archived" not in hermes.stores["default"].sessions[failed["session_id"]]


def test_the_hook_reads_the_tags_the_routes_write():
    spec = importlib.util.spec_from_file_location("conduit_voice_archive_keys", ROOT / "voice_archive.py")
    voice_archive = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(voice_archive)
    assert voice_archive.VOICE_TAGS_KEY == api.voice_calls.VOICE_TAGS_KEY
    assert voice_archive.ARCHIVED_KINDS == api.voice_calls.VOICE_TAG_KINDS


def test_a_classic_voice_chat_is_archived_when_its_call_ends(client, hermes, monkeypatch):
    _archives_like_hermes(monkeypatch)
    assert client.post(f"{BASE}/voice/tags", json={"session_id": "classic-1", "kind": "classic"}).status_code == 200
    FakeSessionDB.stores["default"].sessions["classic-1"] = {"id": "classic-1", "end_reason": None}
    response = client.post(f"{BASE}/voice/archive", json={"session_id": "classic-1"})
    assert response.status_code == 200 and response.json()["archived"] is True
    assert response.headers["cache-control"] == "no-store"
    row = hermes.stores["default"].sessions["classic-1"]
    assert row["archived"] == 1 and row["auto_archived"] == 1


def test_only_an_unpinned_unarchived_classic_voice_chat_is_archived(client, hermes, monkeypatch):
    _archives_like_hermes(monkeypatch)
    client.post(f"{BASE}/voice/tags", json={"session_id": "pinned", "kind": "classic"})
    client.post(f"{BASE}/voice/tags", json={"session_id": "job-1", "kind": "job"})
    sessions = FakeSessionDB.stores["default"].sessions
    sessions["pinned"] = {"id": "pinned", "end_reason": None, "pinned": 1}
    sessions["job-1"] = {"id": "job-1", "end_reason": None}
    sessions["chat"] = {"id": "chat", "end_reason": None}
    assert client.post(f"{BASE}/voice/archive", json={"session_id": "pinned"}).json()["archived"] is False
    assert "archived" not in sessions["pinned"]
    for session_id in ("job-1", "chat"):
        assert client.post(f"{BASE}/voice/archive", json={"session_id": session_id}).status_code == 422
        assert "archived" not in sessions[session_id]
    assert client.post(f"{BASE}/voice/archive", json={"session_id": "gone"}).status_code == 422


def test_nothing_to_save_creates_no_session(client, hermes):
    body = save(client, turns=[]).json()
    assert body["session_id"] is None
    assert not hermes.stores.get("default", api) or not hermes.stores["default"].sessions


def test_appends_skip_turns_already_written_for_the_call(client, hermes):
    first = save(client, turns=turns(("user", "one"), ("assistant", "two"))).json()
    # A retried flush resends turn 1 alongside the new turn 2.
    again = save(client, session_id=first["session_id"],
                 turns=turns(("assistant", "two"), ("user", "three"), start=1)).json()
    assert again["appended"] == 1 and again["written"] == 3 and not again["created"]
    contents = [m["content"] for m in hermes.stores["default"].messages[first["session_id"]]]
    assert contents == ["one", "two", "three"]


def test_replays_are_skipped_and_new_turns_continue_in_order(client, hermes):
    first = save(client, turns=turns(("user", "zero"), ("assistant", "one"))).json()
    again = save(client, session_id=first["session_id"],
                 turns=turns(("assistant", "one"), ("user", "two"), start=1)).json()
    assert again["appended"] == 1 and again["skipped"] == 1 and again["written"] == 3
    contents = [m["content"] for m in hermes.stores["default"].messages[first["session_id"]]]
    assert contents == ["zero", "one", "two"]


def test_a_gap_in_indices_is_refused_not_stored_or_lost(client, hermes):
    first = save(client, turns=turns(("user", "zero"))).json()
    gap = save(client, session_id=first["session_id"], turns=turns(("user", "two"), start=2))
    assert gap.status_code == 400 and "index 1" in gap.json()["detail"]
    assert save(client, call_id="call-2", turns=turns(("user", "late"), start=1)).status_code == 400
    assert len(hermes.stores["default"].sessions) == 1


def test_a_turn_that_isnt_final_is_refused(client, hermes):
    # An empty turn could still gain text; a sent index must never change.
    assert save(client, turns=turns(("user", "hi"), ("assistant", "  "))).status_code == 400
    assert not hermes.stores.get("default") or not hermes.stores["default"].sessions


def test_bad_timestamps_are_dropped(client, hermes):
    body = save(client, turns=[{"index": 0, "role": "user", "text": "a", "at": 1e300},
                               {"index": 1, "role": "user", "text": "b", "at": -5}]).json()
    stored = hermes.stores["default"].messages[body["session_id"]]
    assert all("timestamp" not in message for message in stored)


def test_a_retried_create_continues_the_row_it_made(client, hermes):
    # The first create landed but its response was lost: Conduit resends it.
    first = save(client, turns=turns(("user", "a"))).json()
    again = save(client, turns=turns(("user", "a"), ("assistant", "b"))).json()
    assert again["session_id"] == first["session_id"] and not again["created"]
    assert again["appended"] == 1 and again["skipped"] == 1
    assert len(hermes.stores["default"].sessions) == 1


def test_a_retried_create_finishes_a_row_the_first_attempt_left_untagged(client, hermes):
    first = save(client, turns=turns(("user", "a"))).json()["session_id"]
    store = hermes.stores["default"]
    # As if the first attempt died after writing turns, before end and tag.
    store.sessions[first]["end_reason"] = None
    store.meta[api.voice_calls.VOICE_TAGS_KEY] = "{}"
    again = save(client, turns=turns(("user", "a"))).json()
    assert again["session_id"] == first
    assert store.sessions[first]["end_reason"] == api.voice_calls.VOICE_END_REASON
    assert client.get(f"{BASE}/voice/tags").json()["tags"][first]["kind"] == "call"


def test_a_title_failure_never_costs_the_transcript(client, hermes, monkeypatch):
    def broken(self, session_id, title):
        raise RuntimeError("constraint")

    monkeypatch.setattr(FakeSessionDB, "set_session_title", broken)
    body = save(client, title="Voice call", turns=turns(("user", "a")))
    assert body.status_code == 200
    assert len(hermes.stores["default"].messages[body.json()["session_id"]]) == 1


def test_pruning_a_deleted_rows_tag_clears_its_meta(client, hermes, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_TAGS", 1)
    call = save(client, turns=turns(("user", "a"))).json()["session_id"]
    store = hermes.stores["default"]
    del store.sessions[call]
    client.post(f"{BASE}/voice/tags", json={"session_id": "s_new", "kind": "job"})
    assert not store.meta.get(api.voice_calls.VOICE_CALLS_KEY.format(session_id=call))


def test_a_saved_calls_tag_cant_be_replaced(client, hermes):
    call = save(client, turns=turns(("user", "a"))).json()["session_id"]
    assert client.post(f"{BASE}/voice/tags", json={"session_id": call, "kind": "classic"}).status_code == 422
    assert client.get(f"{BASE}/voice/tags").json()["tags"][call]["kind"] == "call"


def test_reads_are_rate_limited_before_anything_runs(client, hermes, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "_voice_read_limiter", api.core._MintLimiter(1, 60.0))
    assert client.get(f"{BASE}/voice/tags").status_code == 200
    assert client.get(f"{BASE}/voice/tags").status_code == 429


def test_made_up_profile_names_share_one_voice_budget(client, hermes, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "_voice_read_limiter", api.core._MintLimiter(2, 60.0))
    assert client.get(f"{BASE}/voice/tags?profile=x1").status_code != 429
    assert client.get(f"{BASE}/voice/tags?profile=x2").status_code != 429
    assert client.get(f"{BASE}/voice/tags?profile=x3").status_code == 429


def test_a_discarded_create_forgets_its_call(client, hermes, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(api.voice_calls, "_set_voice_tag", broken)
    save(client, turns=turns(("user", "a")))
    assert __import__("json").loads(hermes.stores["default"].meta.get(api.voice_calls.VOICE_CREATED_KEY) or "{}") == {}


def test_summaries_need_a_voice_row_and_string_text(client, hermes):
    store = FakeSessionDB.stores.setdefault("default", FakeStore())
    store.sessions["chat_1"] = {"id": "chat_1", "source": "desktop", "end_reason": None}
    assert client.post(f"{BASE}/voice/summary", json={"session_id": "chat_1", "text": "x", "covers": 1}).status_code == 422
    call = save(client, turns=turns(("user", "a"))).json()["session_id"]
    assert client.post(f"{BASE}/voice/summary", json={"session_id": call, "text": {"a": 1}, "covers": 1}).status_code == 400


def test_a_gone_row_leaves_no_voice_meta(client, hermes):
    call = save(client, turns=turns(("user", "a"))).json()["session_id"]
    client.post(f"{BASE}/voice/summary", json={"session_id": call, "text": "s", "covers": 1})
    store = hermes.stores["default"]
    del store.sessions[call]
    assert save(client, session_id=call, turns=turns(("user", "b"), start=1)).status_code == 422
    assert not store.meta.get(api.voice_calls.VOICE_CALLS_KEY.format(session_id=call))
    assert not store.meta.get(api.voice_calls.VOICE_SUMMARY_KEY.format(session_id=call))


def test_a_repeated_index_in_one_save_is_written_once(client, hermes):
    body = save(client, turns=[{"index": 0, "role": "user", "text": "hi"},
                               {"index": 0, "role": "user", "text": "hi"}]).json()
    assert body["appended"] == 1 and body["skipped"] == 1


def test_only_the_most_recent_calls_are_remembered(client, hermes, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_CALLS", 2)
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    for call in ("call-2", "call-3"):
        save(client, session_id=session_id, call_id=call, turns=turns(("user", call)))
    calls = hermes.stores["default"].meta[api.voice_calls.VOICE_CALLS_KEY.format(session_id=session_id)]
    assert __import__("json").loads(calls) == {"call-2": 0, "call-3": 0}


def test_an_ordinary_chat_never_takes_voice_turns(client, hermes):
    store = FakeSessionDB.stores.setdefault("default", FakeStore())
    store.sessions["chat_1"] = {"id": "chat_1", "source": "desktop", "end_reason": None}
    store.messages["chat_1"] = []
    assert save(client, session_id="chat_1", turns=turns(("user", "a"))).status_code == 422
    assert store.messages["chat_1"] == [] and store.sessions["chat_1"]["end_reason"] is None
    # A classic voice chat is a real agent chat too: it never takes them.
    client.post(f"{BASE}/voice/tags", json={"session_id": "chat_1", "kind": "classic"})
    assert save(client, session_id="chat_1", turns=turns(("user", "a"))).status_code == 422


def test_a_store_with_only_the_batch_writer_can_save(client, hermes, monkeypatch):
    monkeypatch.delattr(FakeSessionDB, "append_message")
    assert save(client, turns=turns(("user", "a"))).status_code == 200


def test_a_failed_create_leaves_no_row_behind(client, hermes, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(api.voice_calls, "_set_voice_tag", broken)
    assert save(client, title="Voice call", turns=turns(("user", "a"))).status_code == 500
    store = hermes.stores["default"]
    assert store.sessions == {} and store.messages == {} and store.titles == {}


def test_titles_are_skipped_on_a_store_without_them_or_when_not_a_string(client, hermes, monkeypatch):
    body = save(client, title={"a": 1}, turns=turns(("user", "a"))).json()
    assert body["session_id"] not in hermes.stores["default"].titles
    monkeypatch.delattr(FakeSessionDB, "set_session_title")
    assert save(client, title="Voice call", call_id="call-2", turns=turns(("user", "b"))).status_code == 200


def test_a_resumed_call_appends_to_the_same_row(client, hermes):
    first = save(client, turns=turns(("user", "one"))).json()
    resumed = save(client, session_id=first["session_id"], call_id="call-2",
                   turns=turns(("user", "back again"))).json()
    assert resumed["session_id"] == first["session_id"] and resumed["appended"] == 1
    assert len(hermes.stores["default"].messages[first["session_id"]]) == 2


def test_older_hermes_without_the_batch_writer_appends_one_by_one(client, hermes, monkeypatch):
    monkeypatch.delattr(FakeSessionDB, "append_messages_batch")
    calls = []
    original = FakeSessionDB.append_message
    monkeypatch.setattr(FakeSessionDB, "append_message",
                        lambda self, *args, **kwargs: calls.append(1) or original(self, *args, **kwargs))
    body = save(client, turns=turns(("user", "a"), ("assistant", "b"))).json()
    assert len(calls) == 2
    assert [m["content"] for m in hermes.stores["default"].messages[body["session_id"]]] == ["a", "b"]


def test_title_clash_gets_the_id_tail(client, hermes):
    first = save(client, title="Voice call", turns=turns(("user", "a"))).json()["session_id"]
    second = save(client, title="Voice call", call_id="call-2", turns=turns(("user", "b"))).json()["session_id"]
    titles = hermes.stores["default"].titles
    assert titles[first] == "Voice call"
    assert titles[second] == f"Voice call ({second[-6:]})"


def test_unknown_session_is_422(client, hermes):
    # Not 404: Conduit reads a 404 as "the plugin has no such route".
    assert save(client, session_id="gone_123", turns=turns(("user", "a"))).status_code == 422


@pytest.mark.parametrize("body", [
    {"engine": "gemini-live", "turns": []},  # no call id
    {"engine": "nope", "call_id": "c", "turns": []},
    {"engine": "gemini-live", "call_id": "c", "turns": "x"},
    {"engine": "gemini-live", "call_id": "c", "turns": [{"role": "system", "text": "x", "index": 0}]},
    {"engine": "gemini-live", "call_id": "c", "turns": [{"role": "user", "text": "x"}]},
    {"engine": "gemini-live", "call_id": "c", "session_id": "../etc", "turns": []},
    {"engine": "gemini-live", "call_id": "c", "turns": [{"role": "user", "text": "x", "index": 100_001}]},
    {"engine": "gemini-live", "call_id": "c", "turns": [{"role": "user", "text": {"a": 1}, "index": 0}]},
])
def test_invalid_bodies_are_400(client, hermes, body):
    assert client.post(f"{BASE}/voice/sessions", json=body).status_code == 400


def test_compression_in_flight_is_409_and_a_compacted_row_is_422(client, hermes):
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    store = hermes.stores["default"]
    store.fail_append = SessionCompressionInProgressError("busy")
    assert save(client, session_id=session_id, turns=turns(("user", "b"), start=1)).status_code == 409
    store.fail_append = CompressionSessionBusyError("compression owns the row")
    assert save(client, session_id=session_id, turns=turns(("user", "b"), start=1)).status_code == 409
    store.fail_append = None
    store.sessions[session_id]["end_reason"] = "compression"
    assert save(client, session_id=session_id, turns=turns(("user", "b"), start=1)).status_code == 422


def test_saved_rows_are_ended_and_still_take_appends(client, hermes):
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    store = hermes.stores["default"]
    assert store.sessions[session_id]["end_reason"] == api.voice_calls.VOICE_END_REASON
    later = save(client, session_id=session_id, turns=turns(("assistant", "b"), start=1))
    assert later.status_code == 200 and later.json()["appended"] == 1
    assert store.sessions[session_id]["end_reason"] == api.voice_calls.VOICE_END_REASON


def test_writes_are_rate_limited_per_profile(client, hermes, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "_voice_write_limiter", api.core._MintLimiter(2, 60.0))
    assert save(client, turns=turns(("user", "a"))).status_code == 200
    assert save(client, call_id="call-2", turns=turns(("user", "b"))).status_code == 200
    assert save(client, call_id="call-3", turns=turns(("user", "c"))).status_code == 429
    assert client.get(f"{BASE}/voice/tags").status_code == 200  # reads have their own limit


def test_hermes_without_a_session_store_is_501(client, hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_state", None)
    assert save(client, turns=turns(("user", "a"))).status_code == 501


def test_saves_land_in_the_requested_profile(client, hermes):
    session_id = client.post(f"{BASE}/voice/sessions?profile=coder",
                             json={"engine": "gemini-live", "call_id": "c", "turns": turns(("user", "a"))}
                             ).json()["session_id"]
    assert session_id in hermes.stores["coder"].sessions
    assert "coder" in hermes.entered


# --- Tags -----------------------------------------------------------------------


def test_classic_and_job_tags_round_trip(client, hermes):
    call = save(client, turns=turns(("user", "a"))).json()["session_id"]
    assert client.post(f"{BASE}/voice/tags", json={"session_id": "s_classic", "kind": "classic"}).status_code == 200
    assert client.post(f"{BASE}/voice/tags", json={"session_id": "s_job", "kind": "job", "parent_id": call,
                                                    "parent_title": "Groceries"}).status_code == 200
    tags = client.get(f"{BASE}/voice/tags").json()["tags"]
    assert tags["s_classic"] == {"kind": "classic"}
    assert tags["s_job"] == {"kind": "job", "parent_id": call, "parent_title": "Groceries"}


@pytest.mark.parametrize("kind", ["call", "other", None])
def test_only_classic_and_job_tags_can_be_set_directly(client, hermes, kind):
    assert client.post(f"{BASE}/voice/tags", json={"session_id": "s", "kind": kind}).status_code == 400


def test_tags_prune_deleted_sessions_when_over_the_cap(client, hermes, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_TAGS", 2)
    live = save(client, turns=turns(("user", "a"))).json()["session_id"]
    client.post(f"{BASE}/voice/tags", json={"session_id": "deleted_1", "kind": "job"})
    client.post(f"{BASE}/voice/tags", json={"session_id": "deleted_2", "kind": "job"})
    tags = client.get(f"{BASE}/voice/tags").json()["tags"]
    assert live in tags and len(tags) <= 2


def test_the_tag_being_written_survives_the_cap(client, hermes, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_TAGS", 1)
    save(client, turns=turns(("user", "a")))
    assert client.post(f"{BASE}/voice/tags", json={"session_id": "not_saved_yet", "kind": "classic"}).status_code == 200
    assert client.get(f"{BASE}/voice/tags").json()["tags"] == {"not_saved_yet": {"kind": "classic"}}


def test_reads_work_on_a_store_without_the_write_helpers(client, hermes, monkeypatch):
    class ReadOnlyDB:
        def __init__(self, db_path=None):
            pass

        def get_meta(self, key):
            return None

        def close(self):
            pass

    sys.modules["hermes_state"].SessionDB = ReadOnlyDB
    assert client.get(f"{BASE}/voice/tags").status_code == 200
    assert client.get(f"{BASE}/voice/summary", params={"session_id": "s_1"}).status_code == 200
    assert save(client, turns=turns(("user", "a"))).status_code == 501
    assert client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1"}).status_code == 501


def test_unreadable_tags_start_over(client, hermes):
    save(client, turns=turns(("user", "a")))
    hermes.stores["default"].meta[api.voice_calls.VOICE_TAGS_KEY] = "{not json"
    assert client.get(f"{BASE}/voice/tags").json()["tags"] == {}


# --- Summary --------------------------------------------------------------------


def test_summary_round_trip(client, hermes):
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    assert client.get(f"{BASE}/voice/summary", params={"session_id": session_id}).json() == {
        "ok": True, "available": False, "text": "", "covers": 0}
    assert client.post(f"{BASE}/voice/summary", json={"session_id": session_id, "text": "We talked.",
                                                       "covers": 12}).status_code == 200
    assert client.get(f"{BASE}/voice/summary", params={"session_id": session_id}).json() == {
        "ok": True, "available": True, "text": "We talked.", "covers": 12}


def test_summary_for_a_deleted_session_is_422(client, hermes):
    save(client, turns=turns(("user", "a")))
    response = client.post(f"{BASE}/voice/summary", json={"session_id": "gone_1", "text": "x", "covers": 1})
    assert response.status_code == 422


@pytest.mark.parametrize("body", [{"text": "", "covers": 1}, {"text": "x", "covers": -1}, {"text": "x"}])
def test_summary_needs_text_and_covers(client, hermes, body):
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    assert client.post(f"{BASE}/voice/summary", json={"session_id": session_id, **body}).status_code == 400


# --- Calls attached to a chat (#556) ---------------------------------------------


def chat(hermes, chat_id="chat-1", profile="default"):
    store = FakeSessionDB.stores.setdefault(profile, FakeStore())
    store.sessions[chat_id] = {"id": chat_id, "source": "desktop", "end_reason": None}
    store.messages[chat_id] = [{"role": "user", "content": "daily brief"}]
    return store


def test_an_attached_call_makes_no_session_and_leaves_the_chat_alone(client, hermes):
    store = chat(hermes)
    body = save(client, chat_id="chat-1", turns=turns(("user", "hi"), ("assistant", "hello"))).json()
    assert body["ok"] and body["session_id"] is None and body["chat_id"] == "chat-1" and body["written"] == 2
    assert set(store.sessions) == {"chat-1"}
    assert store.messages["chat-1"] == [{"role": "user", "content": "daily brief"}]
    assert api.voice_calls.VOICE_TAGS_KEY not in store.meta
    listed = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1"}).json()["calls"]
    assert listed == [{"call_id": "call-1", "engine": "gemini-live"}], "a listing carries no turns"
    calls = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1", "call_id": "call-1"}).json()["calls"]
    assert calls == [{"call_id": "call-1", "engine": "gemini-live", "turns": [
        {"role": "user", "text": "hi", "at": 1_780_000_000},
        {"role": "assistant", "text": "hello", "at": 1_780_000_001}]}]


def test_a_saved_attached_call_releases_its_bots_held_updates(client, hermes, monkeypatch):
    chat(hermes)
    ended = []
    monkeypatch.setattr(api.voice_calls, "_call_left_chat", ended.append)
    save(client, chat_id="chat-1", turns=turns(("user", "hi"), ("assistant", "hello")))
    # A retry that stores nothing new still says the call is over.
    save(client, chat_id="chat-1", turns=turns(("user", "hi"), ("assistant", "hello")))
    save(client, turns=turns(("user", "standalone")))
    assert ended == ["chat-1", "chat-1"]


def test_a_saved_attached_call_tells_the_bots_work_it_ended(client, hermes, monkeypatch):
    chat(hermes)
    ended = []

    class Tool:
        @staticmethod
        def copy_for(home):
            return None

        @staticmethod
        def call_ended(home, chat_id):
            ended.append(chat_id)
            return True

    real = api.core._plugin_package_module
    monkeypatch.setattr(api.core, "_plugin_package_module",
                        lambda name: Tool if name == "work_tool" else real(name))
    save(client, chat_id="chat-1", turns=turns(("user", "hi"), ("assistant", "hello")))
    save(client, chat_id="chat-1", turns=turns(("user", "hi"), ("assistant", "hello")))
    assert ended == ["chat-1", "chat-1"]


def test_an_attached_call_continues_and_skips_replays(client, hermes):
    chat(hermes)
    save(client, chat_id="chat-1", turns=turns(("user", "a"), ("assistant", "b")))
    body = save(client, chat_id="chat-1", turns=turns(("assistant", "b"), ("user", "c"), start=1)).json()
    assert body["written"] == 3 and body["appended"] == 1 and body["skipped"] == 1
    assert save(client, chat_id="chat-1", turns=turns(("user", "gap"), start=5)).status_code == 400
    save(client, chat_id="chat-1", call_id="call-2", turns=turns(("user", "again")))
    def said(call_id):
        calls = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1", "call_id": call_id}).json()["calls"]
        return [t["text"] for t in calls[0]["turns"]]
    assert said("call-1") == ["a", "b", "c"]
    assert said("call-2") == ["again"]


def test_an_attached_call_ends_only_into_memory_under_the_chat(client, hermes):
    store = chat(hermes)
    save(client, engine="gpt-live", chat_id="chat-1", turns=turns(("user", "hi"), ("assistant", "hello")))
    save(client, engine="gpt-live", chat_id="chat-1", turns=turns(("user", "hi"), ("assistant", "hello")))
    assert hermes.ends == [(None, "chat-1", "gpt-live", [
        {"role": "user", "content": "hi", "timestamp": 1_780_000_000, "platform_message_id": "conduit-voice:call-1:0"},
        {"role": "assistant", "content": "hello", "timestamp": 1_780_000_001, "platform_message_id": "conduit-voice:call-1:1"}], "chat")]
    assert "platform_message_id" not in store.meta[api.voice_calls.VOICE_CHAT_CALL_KEY.format(call_id="call-1")]


def test_a_gone_chat_is_422_and_a_call_keeps_its_chat(client, hermes):
    assert save(client, chat_id="nope", turns=turns(("user", "a"))).status_code == 422
    chat(hermes)
    chat(hermes, "chat-2")
    save(client, chat_id="chat-1", turns=turns(("user", "a")))
    assert save(client, chat_id="chat-2", turns=turns(("user", "a"), ("user", "b"))).status_code == 400
    assert client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-2"}).json()["calls"] == []


def test_an_attached_call_with_a_row_appends_to_the_row(client, hermes):
    chat(hermes)
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    body = save(client, session_id=session_id, chat_id="chat-1", call_id="call-2", turns=turns(("user", "b"))).json()
    assert body["session_id"] == session_id


def test_a_save_that_fails_midway_leaves_the_call_listed_after_the_retry(client, hermes, monkeypatch):
    store = chat(hermes)
    original = FakeSessionDB.set_meta
    failed = []

    def flaky(self, key, value):
        if key.startswith("conduit.voice.chat_call:") and not failed:
            failed.append(key)
            raise RuntimeError("disk full")
        original(self, key, value)

    monkeypatch.setattr(FakeSessionDB, "set_meta", flaky)
    assert save(client, chat_id="chat-1", turns=turns(("user", "a"))).status_code >= 500
    # The list went first; a call it names but that isn't stored yet is skipped.
    assert client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1"}).json()["calls"] == []
    assert save(client, chat_id="chat-1", turns=turns(("user", "a"))).status_code == 200
    calls = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1"}).json()["calls"]
    assert [c["call_id"] for c in calls] == ["call-1"]
    assert store.meta["conduit.voice.chat_calls:chat-1"] == '["call-1"]'


def test_a_stored_call_missing_from_the_list_is_listed_again(client, hermes):
    store = chat(hermes)
    save(client, chat_id="chat-1", turns=turns(("user", "a")))
    store.meta["conduit.voice.chat_calls:chat-1"] = "[]"
    save(client, chat_id="chat-1", turns=turns(("user", "a")))
    assert [c["call_id"] for c in client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1"}).json()["calls"]] == ["call-1"]


def test_a_chat_call_is_bounded(client, hermes, monkeypatch):
    chat(hermes)
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_CHAT_CALL_TURNS", 2)
    save(client, chat_id="chat-1", turns=turns(("user", "a"), ("assistant", "b")))
    assert save(client, chat_id="chat-1", turns=turns(("user", "c"), start=2)).status_code == 413


def test_a_gone_chats_unreadable_calls_are_dropped_too(client, hermes):
    store = chat(hermes)
    save(client, chat_id="chat-1", turns=turns(("user", "a")))
    store.meta["conduit.voice.chat_call:call-1"] = "{not json"
    del store.sessions["chat-1"]
    assert save(client, chat_id="chat-1", call_id="call-2", turns=turns(("user", "b"))).status_code == 422
    assert store.meta["conduit.voice.chat_call:call-1"] == ""


def test_a_chats_calls_can_be_read_one_at_a_time(client, hermes):
    chat(hermes)
    save(client, chat_id="chat-1", call_id="call-1", turns=turns(("user", "a")))
    save(client, chat_id="chat-1", call_id="call-2", turns=turns(("user", "b")))
    calls = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1", "call_id": "call-2"}).json()["calls"]
    assert [call["call_id"] for call in calls] == ["call-2"]


def test_a_chat_call_keeps_its_first_engine(client, hermes):
    store = chat(hermes)
    save(client, chat_id="chat-1", engine="gpt-live", turns=turns(("user", "a")))
    save(client, chat_id="chat-1", engine="gemini-live", turns=turns(("user", "b"), start=1))
    assert json.loads(store.meta["conduit.voice.chat_call:call-1"])["engine"] == "gpt-live"


def test_an_empty_chat_id_is_refused(client, hermes):
    assert save(client, chat_id="", turns=turns(("user", "a"))).status_code == 400


def test_a_saved_call_row_is_not_a_chat(client, hermes):
    row = save(client, turns=turns(("user", "a"))).json()["session_id"]
    assert save(client, chat_id=row, call_id="call-2", turns=turns(("user", "b"))).status_code == 422


def test_a_gone_chats_calls_are_dropped(client, hermes):
    store = chat(hermes)
    save(client, chat_id="chat-1", turns=turns(("user", "a")))
    del store.sessions["chat-1"]
    assert save(client, chat_id="chat-1", call_id="call-2", turns=turns(("user", "b"))).status_code == 422
    assert store.meta["conduit.voice.chat_calls:chat-1"] == ""
    assert store.meta["conduit.voice.chat_call:call-1"] == ""


def test_a_gone_chat_lists_no_calls(client, hermes):
    store = chat(hermes)
    save(client, chat_id="chat-1", turns=turns(("user", "a")))
    del store.sessions["chat-1"]
    response = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1"})
    assert response.json()["calls"] == []


def test_a_full_chat_list_forgets_its_oldest_call(client, hermes, monkeypatch):
    store = chat(hermes)
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_CHAT_CALLS", 2)
    for call_id in ("call-1", "call-2", "call-3"):
        save(client, chat_id="chat-1", call_id=call_id, turns=turns(("user", call_id)))
    assert json.loads(store.meta["conduit.voice.chat_calls:chat-1"]) == ["call-2", "call-3"]
    assert store.meta["conduit.voice.chat_call:call-1"] == ""


def test_an_attached_call_ends_without_ending_the_chat(hermes, lifecycle):
    api.voice_calls._run_voice_call_end(None, "chat-1", "gpt-live", CALL, chat_call=True)
    assert [event[0] for event in lifecycle.events] == [
        "initialize", "sync_turn", "flush_pending", "shutdown"], "the chat's memory session goes on"
    assert lifecycle.events[0][2] == "chat-1"
    assert lifecycle.events[1] == ("sync_turn", "remind me to call mum", "Will do.", "chat-1")


# --- Call end -------------------------------------------------------------------


def test_a_save_with_new_turns_ends_the_call(client, hermes):
    session_id = save(client, engine="gpt-live", turns=turns(("user", "hi"), ("assistant", "hello"))).json()["session_id"]
    assert hermes.ends == [(None, session_id, "gpt-live", [
        {"role": "user", "content": "hi", "timestamp": 1_780_000_000,
         "platform_message_id": "conduit-voice:call-1:0"},
        {"role": "assistant", "content": "hello", "timestamp": 1_780_000_001,
         "platform_message_id": "conduit-voice:call-1:1"}])]


def test_a_replayed_save_ends_nothing_twice(client, hermes):
    first = save(client, turns=turns(("user", "a"))).json()
    # The response was lost and Conduit resends the same turns.
    save(client, turns=turns(("user", "a")))
    save(client, session_id=first["session_id"], turns=turns(("user", "a")))
    assert len(hermes.ends) == 1


def _lose_the_watermark(hermes, session_id, before):
    """What a save that died after its append, before its watermark write,
    leaves behind: the turns stored, the watermark and the end not."""
    meta = hermes.stores["default"].meta
    key = api.voice_calls.VOICE_CALLS_KEY.format(session_id=session_id)
    if before is None:
        meta.pop(key, None)
    else:
        meta[key] = before
    hermes.ends.clear()


def test_a_retry_after_a_lost_watermark_doesnt_store_its_turns_twice(client, hermes):
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    meta = hermes.stores["default"].meta
    before = meta[api.voice_calls.VOICE_CALLS_KEY.format(session_id=session_id)]
    second = turns(("user", "b"), ("assistant", "c"), start=1)
    save(client, session_id=session_id, turns=second)
    _lose_the_watermark(hermes, session_id, before)
    retried = save(client, session_id=session_id, turns=second)
    assert retried.status_code == 200
    assert retried.json() == {"ok": True, "session_id": session_id, "written": 3, "appended": 0,
                              "skipped": 2, "created": False}
    stored = hermes.stores["default"].messages[session_id]
    assert [m["content"] for m in stored] == ["a", "b", "c"]
    assert json.loads(meta[api.voice_calls.VOICE_CALLS_KEY.format(session_id=session_id)]) == {"call-1": 2}
    # The attempt that stored them died before its end: the retry ends the call.
    assert [[m["content"] for m in end[3]] for end in hermes.ends] == [["b", "c"]]
    # And the next save continues after them.
    assert save(client, session_id=session_id, turns=turns(("user", "d"), start=3)).json()["appended"] == 1


def test_a_retry_carrying_more_turns_appends_only_the_new_ones(client, hermes):
    # The attempt that died stored turn 1; the retry also carries turn 2 (the
    # outbox merged a later flush into it).
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    before = hermes.stores["default"].meta[api.voice_calls.VOICE_CALLS_KEY.format(session_id=session_id)]
    stored = hermes.stores["default"].messages[session_id]
    stored.append({"role": "user", "content": "b", "timestamp": 1_780_000_000,
                   "platform_message_id": "conduit-voice:call-1:1"})
    _lose_the_watermark(hermes, session_id, before)
    retried = save(client, session_id=session_id, turns=turns(("user", "b"), ("assistant", "c"), start=1)).json()
    assert (retried["written"], retried["appended"], retried["skipped"]) == (3, 1, 1)
    assert [m["content"] for m in stored] == ["a", "b", "c"]
    assert [[m["content"] for m in end[3]] for end in hermes.ends] == [["b", "c"]]


def test_a_retried_create_after_a_lost_watermark_keeps_one_copy(client, hermes):
    first = turns(("user", "a"), ("assistant", "b"))
    session_id = save(client, turns=first).json()["session_id"]
    _lose_the_watermark(hermes, session_id, None)
    retried = save(client, turns=first).json()
    assert retried["session_id"] == session_id and retried["appended"] == 0 and retried["written"] == 2
    assert [m["content"] for m in hermes.stores["default"].messages[session_id]] == ["a", "b"]
    assert len(hermes.ends) == 1


def test_an_older_hermes_without_the_receipt_lookup_keeps_the_old_behavior(client, hermes, monkeypatch):
    monkeypatch.delattr(FakeSessionDB, "has_platform_message_id")
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    _lose_the_watermark(hermes, session_id, None)
    retried = save(client, session_id=session_id, turns=turns(("user", "a"))).json()
    assert retried["appended"] == 1
    assert [m["content"] for m in hermes.stores["default"].messages[session_id]] == ["a", "a"]


def test_a_hermes_that_only_appends_a_row_at_a_time_stores_no_receipt(client, hermes, monkeypatch):
    # append_message drops platform_message_id, so the lookup never finds
    # one and a retry after a lost watermark writes its turns again.
    monkeypatch.delattr(FakeSessionDB, "append_messages_batch")
    session_id = save(client, turns=turns(("user", "a"))).json()["session_id"]
    _lose_the_watermark(hermes, session_id, None)
    assert save(client, session_id=session_id, turns=turns(("user", "a"))).json()["appended"] == 1


def test_nothing_saved_ends_nothing(client, hermes):
    save(client, turns=[])
    assert save(client, turns=turns(("user", "a"), ("assistant", " "))).status_code == 400
    assert hermes.ends == []


def test_a_resumed_call_ends_with_only_its_own_turns(client, hermes):
    session_id = save(client, turns=turns(("user", "one"), ("assistant", "two"))).json()["session_id"]
    save(client, session_id=session_id, call_id="call-2", turns=turns(("user", "back"), ("assistant", "hi again")))
    assert [m["content"] for m in hermes.ends[-1][3]] == ["back", "hi again"]
    assert hermes.ends[-1][1] == session_id


def test_a_call_ends_in_the_profile_it_was_saved_to(client, hermes):
    client.post(f"{BASE}/voice/sessions?profile=coder", json={"engine": "gemini-live", "call_id": "c",
                                                               "turns": turns(("user", "a"))})
    assert hermes.ends[0][0] == "coder"


def test_exchanges_pair_what_the_user_said_with_the_reply():
    messages = [{"role": role, "content": text} for role, text in (
        ("assistant", "Hi, what's up?"),  # a greeting before the user spoke
        ("user", "What's the weather"), ("user", "in Paris?"),
        ("assistant", "Sunny."), ("assistant", "Started a background job: forecast."),
        ("user", "Thanks"), ("assistant", "Anytime."),
        ("user", "One more thing"),  # hung up before the answer
    )]
    assert api.voice_calls._voice_exchanges(messages) == [
        ("What's the weather\nin Paris?", "Sunny.\nStarted a background job: forecast.", messages[1:5]),
        ("Thanks", "Anytime.", messages[5:7]),
    ]


class EndProvider:
    """A memory provider that logs each call with the profile it ran in."""

    name = "honcho"

    def __init__(self, events, available=True):
        self.events = events
        self.available = available

    def is_available(self):
        return self.available

    def initialize(self, session_id, **kwargs):
        self.events.append(("initialize", _active_profile.get(), session_id, kwargs))

    def sync_turn(self, user, assistant, *, session_id=""):
        self.events.append(("sync_turn", user, assistant, session_id))

    def on_session_end(self, messages):
        self.events.append(("provider on_session_end", messages))

    def shutdown(self):
        self.events.append(("shutdown",))


class EndMemoryManager:
    """Hermes' MemoryManager, cut down to the calls a call's end makes."""

    events = None

    def __init__(self):
        self.providers = []

    def add_provider(self, provider):
        self.providers.append(provider)

    def initialize_all(self, session_id, **kwargs):
        for provider in self.providers:
            provider.initialize(session_id=session_id, **kwargs)

    def sync_all(self, user, assistant, *, session_id=""):
        for provider in self.providers:
            provider.sync_turn(user, assistant, session_id=session_id)

    def flush_pending(self, timeout=None):
        self.events.append(("flush_pending", timeout))
        return True

    def on_session_end(self, messages):
        for provider in self.providers:
            provider.on_session_end(messages)

    def shutdown_all(self):
        for provider in self.providers[::-1]:
            provider.shutdown()


class ReceiptMemoryManager(EndMemoryManager):
    def sync_all(self, user, assistant, *, session_id="", messages=None):
        if messages is None:
            return super().sync_all(user, assistant, session_id=session_id)
        self.events.append(("sync_all", user, assistant, session_id, messages))


@pytest.fixture
def lifecycle(hermes, monkeypatch):
    """Hermes' side of a call's end: lifecycle hooks, memory config and manager."""
    events = []
    module = types.ModuleType("hermes_cli.lifecycle")
    module.invoke_hook = lambda name, **kwargs: events.append((name, _active_profile.get(), kwargs))
    module.finalize_session = lambda **kwargs: events.append(("on_session_finalize", _active_profile.get(), kwargs))
    monkeypatch.setattr(sys.modules["hermes_cli"], "lifecycle", module, raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.lifecycle", module)
    memory_provider = types.ModuleType("agent.memory_provider")
    memory_provider.is_core_memory_provider = lambda name: str(name or "").strip().lower() in {
        "", "default", "builtin", "built-in", "none"}
    manager = types.ModuleType("agent.memory_manager")
    EndMemoryManager.events = events
    manager.MemoryManager = EndMemoryManager
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.memory_provider", memory_provider)
    monkeypatch.setitem(sys.modules, "agent.memory_manager", manager)
    state = types.SimpleNamespace(events=events, config={"memory": {"provider": "honcho"}},
                                  provider=EndProvider(events))
    monkeypatch.setattr(api.memory, "_hermes_memory_config", lambda: state.config)
    monkeypatch.setattr(api.memory, "_hermes_load_memory_provider", lambda name: state.provider)
    return state


CALL = [{"role": "user", "content": "remind me to call mum", "timestamp": 1.0},
        {"role": "assistant", "content": "Will do.", "timestamp": 2.0}]


def test_saved_call_receipts_follow_only_their_exchange(client, hermes, lifecycle, monkeypatch):
    monkeypatch.setattr(sys.modules["agent.memory_manager"], "MemoryManager", ReceiptMemoryManager)
    lifecycle.provider.voice_archive_protocol = "conduit.voice-archive.v1"
    parts = [("assistant", "Hi"), ("user", "How"), ("user", "are you?"), ("assistant", "Fine"),
             ("assistant", "thanks!"), ("user", "Bye"), ("assistant", "Bye"), ("user", "Wait")]
    sid = save(client, engine="gpt-live", call_id="abc:2", turns=turns(*parts)).json()["session_id"]
    api.voice_calls._run_voice_call_end(*hermes.ends[0])
    receipts = [{"role": role, "platform_message_id": f"conduit-voice:abc:2:{i}"}
                for i, (role, _) in enumerate(parts)]
    assert lifecycle.events[1][3]["voice_archive_protocol"] == "conduit.voice-archive.v1"
    assert lifecycle.events[2:-2] == [
        ("sync_all", "How\nare you?", "Fine\nthanks!", sid, receipts[1:5]),
        ("sync_all", "Bye", "Bye", sid, receipts[5:7]),
        ("flush_pending", api.voice_calls.VOICE_END_FLUSH_TIMEOUT_S),
        ("provider on_session_end", [{**receipt, "content": text} for receipt, (_, text) in zip(receipts, parts)]),
    ]


def test_attached_call_receipts_keep_saved_indices_without_ending_the_chat(client, hermes, lifecycle, monkeypatch):
    monkeypatch.setattr(sys.modules["agent.memory_manager"], "MemoryManager", ReceiptMemoryManager)
    lifecycle.provider.voice_archive_protocol = "conduit.voice-archive.v1"
    chat(hermes)
    parts = turns(("user", "a"), ("assistant", "b"), ("user", "c"), ("assistant", "d"))
    save(client, chat_id="chat-1", turns=parts[:2])
    save(client, chat_id="chat-1", turns=parts)
    api.voice_calls._run_voice_call_end(*hermes.ends[1][:4], chat_call=True)
    assert lifecycle.events[0][3]["voice_archive_protocol"] == "conduit.voice-archive.v1"
    assert lifecycle.events[1:] == [
        ("sync_all", "c", "d", "chat-1", [
            {"role": "user", "platform_message_id": "conduit-voice:call-1:2"},
            {"role": "assistant", "platform_message_id": "conduit-voice:call-1:3"}]),
        ("flush_pending", api.voice_calls.VOICE_END_FLUSH_TIMEOUT_S), ("shutdown",),
    ]


@pytest.mark.parametrize("missing", ["provider", "manager", "one receipt", "all receipts"])
def test_both_sides_and_every_row_must_support_receipts(hermes, lifecycle, monkeypatch, missing):
    if missing != "manager":
        monkeypatch.setattr(sys.modules["agent.memory_manager"], "MemoryManager", ReceiptMemoryManager)
    if missing != "provider":
        lifecycle.provider.voice_archive_protocol = "conduit.voice-archive.v1"
    rows = [dict(m) for m in CALL]
    for i, row in enumerate(rows):
        if missing != "all receipts" and not (missing == "one receipt" and i == 1):
            row["platform_message_id"] = f"conduit-voice:call-1:{i}"
    api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", rows)
    assert "voice_archive_protocol" not in lifecycle.events[1][3]
    assert lifecycle.events[2] == ("sync_turn", "remind me to call mum", "Will do.", "s_call")
    assert lifecycle.events[4] == ("provider on_session_end", [{"role": m["role"], "content": m["content"]} for m in CALL])


class StrictInitReceiptMemoryManager:
    """Accepts sync_all(messages=...) but its initializer lacks voice_archive_protocol."""

    events: list = []

    def __init__(self):
        self.providers = []

    def add_provider(self, provider):
        self.providers.append(provider)

    def initialize_all(self, session_id, platform=None, agent_context=None, hermes_home=None,
                       session_title=None, session_title_source=None, agent_identity=None,
                       agent_workspace=None):
        fields = {"platform": platform, "agent_context": agent_context, "hermes_home": hermes_home,
                  "session_title": session_title, "session_title_source": session_title_source,
                  "agent_identity": agent_identity, "agent_workspace": agent_workspace}
        self.events.append(("initialize", _active_profile.get(), session_id,
                            {key: value for key, value in fields.items() if value is not None}))

    def sync_all(self, user, assistant, *, session_id="", messages=None):
        if messages is None:
            for provider in self.providers:
                provider.sync_turn(user, assistant, session_id=session_id)
        else:
            self.events.append(("sync_all", user, assistant, session_id, messages))

    def flush_pending(self, timeout=None):
        self.events.append(("flush_pending", timeout))
        return True

    def on_session_end(self, messages):
        for provider in self.providers:
            provider.on_session_end(messages)

    def shutdown_all(self):
        for provider in self.providers[::-1]:
            provider.shutdown()


def test_strict_initialize_all_falls_back_to_one_legacy_sync_without_receipts(hermes, lifecycle, monkeypatch):
    StrictInitReceiptMemoryManager.events = lifecycle.events
    monkeypatch.setattr(sys.modules["agent.memory_manager"], "MemoryManager", StrictInitReceiptMemoryManager)
    lifecycle.provider.voice_archive_protocol = "conduit.voice-archive.v1"
    rows = [dict(m) for m in CALL]
    for i, row in enumerate(rows):
        row["platform_message_id"] = f"conduit-voice:call-1:{i}"
    api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", rows)
    initialized = next(event for event in lifecycle.events if event[0] == "initialize")
    assert "voice_archive_protocol" not in initialized[3]
    assert [event for event in lifecycle.events if event[0] in ("sync_turn", "sync_all")] == [
        ("sync_turn", "remind me to call mum", "Will do.", "s_call")]
    assert not any(event[0] == "sync_all" for event in lifecycle.events)
    ended = next(event for event in lifecycle.events if event[0] == "provider on_session_end")
    assert ended[1] == [{"role": m["role"], "content": m["content"]} for m in CALL]
    assert all("platform_message_id" not in row for row in ended[1])


def test_a_call_ends_like_a_desktop_chat(hermes, lifecycle):
    api.voice_calls._run_voice_call_end("coder", "s_call", "gemini-live", CALL)
    hook = {"session_id": "s_call", "platform": "desktop", "reason": "voice_call_ended"}
    events = lifecycle.events
    assert events[0] == ("on_session_end", "coder",
                         {**hook, "completed": True, "interrupted": False, "model": "gemini-live"})
    name, profile, session_id, kwargs = events[1]
    assert (name, profile, session_id) == ("initialize", "coder", "s_call")
    # Written as the row's own platform and as the primary agent, so the
    # provider writes; the recall provider's conduit_voice platform isn't used.
    assert kwargs["platform"] == "desktop" and kwargs["agent_context"] == "primary"
    assert kwargs["hermes_home"].endswith("coder")
    assert events[2:] == [
        ("sync_turn", "remind me to call mum", "Will do.", "s_call"),
        ("flush_pending", api.voice_calls.VOICE_END_FLUSH_TIMEOUT_S),
        ("provider on_session_end", [{"role": "user", "content": "remind me to call mum"},
                                     {"role": "assistant", "content": "Will do."}]),
        ("shutdown",),
        ("on_session_finalize", "coder", hook),
    ]


def test_the_provider_gets_the_rows_title(client, hermes, lifecycle):
    session_id = save(client, title="Groceries", turns=turns(("user", "a"), ("assistant", "b"))).json()["session_id"]
    api.voice_calls._run_voice_call_end(None, session_id, "gemini-live", CALL)
    kwargs = next(event for event in lifecycle.events if event[0] == "initialize")[3]
    assert kwargs["session_title"] == "Groceries" and kwargs["session_title_source"] == "user"


def test_without_an_external_provider_only_the_hooks_fire(hermes, lifecycle):
    lifecycle.config = {"memory": {"provider": "builtin"}}
    api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", CALL)
    assert [event[0] for event in lifecycle.events] == ["on_session_end", "on_session_finalize"]


def test_an_unavailable_provider_is_left_alone(hermes, lifecycle):
    lifecycle.provider.available = False
    api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", CALL)
    assert [event[0] for event in lifecycle.events] == ["on_session_end", "on_session_finalize"]


def test_a_failing_step_doesnt_stop_the_others(hermes, lifecycle, monkeypatch):
    def hook(name, **kwargs):
        raise RuntimeError("plugin bug")

    monkeypatch.setattr(sys.modules["hermes_cli.lifecycle"], "invoke_hook", hook)

    def broken_sync(*args, **kwargs):
        raise RuntimeError("honcho down")

    monkeypatch.setattr(lifecycle.provider, "sync_turn", broken_sync)
    api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", CALL)
    # The memory write stopped at sync_turn but still shut its provider down.
    assert [event[0] for event in lifecycle.events] == ["initialize", "shutdown", "on_session_finalize"]


def test_an_older_hermes_calls_the_plugin_hooks_directly(hermes, monkeypatch):
    events = []
    plugins = types.ModuleType("hermes_cli.plugins")
    plugins.invoke_hook = lambda name, **kwargs: events.append(name)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins", plugins)
    monkeypatch.setattr(api.memory, "_hermes_memory_config", lambda: {})
    api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", CALL)
    assert events == ["on_session_end", "on_session_finalize"]


def test_a_hermes_without_any_of_it_ends_quietly(hermes, caplog, monkeypatch):
    # No lifecycle, plugin or memory modules: nothing to call, nothing to warn about.
    # Inside a real Hermes install, its own already imported would answer from
    # behind the stand-in hermes_cli (notifier #322).
    for name in ("hermes_cli.lifecycle", "hermes_cli.plugins", "agent", "agent.memory_manager"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    with caplog.at_level("DEBUG"):
        api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", CALL)
    assert [r.message for r in caplog.records if r.levelname == "WARNING"] == []
    assert any("this Hermes has no" in r.message for r in caplog.records)


def test_a_wedged_end_is_abandoned(hermes, lifecycle, monkeypatch):
    release = threading.Event()
    finished = threading.Event()

    def wedged(name, **kwargs):
        release.wait(5)
        finished.set()

    monkeypatch.setattr(sys.modules["hermes_cli.lifecycle"], "invoke_hook", wedged)
    monkeypatch.setattr(api.voice_calls, "_voice_end_abandoned", {})
    monkeypatch.setattr(api.voice_calls, "VOICE_END_TIMEOUT_S", 0.05)
    started = time.monotonic()
    api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", CALL)
    assert time.monotonic() - started < 2
    assert api.voice_calls._voice_end_abandoned == {"": 1}
    release.set()
    # Once it finishes it no longer counts as stuck.
    assert finished.wait(5)
    deadline = time.monotonic() + 5
    while api.voice_calls._voice_end_abandoned and time.monotonic() < deadline:
        time.sleep(0.01)
    assert api.voice_calls._voice_end_abandoned == {}


def test_a_profile_with_stuck_ends_skips_its_next_calls_only(hermes, lifecycle, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "_voice_end_abandoned", {"coder": api.voice_calls.VOICE_END_MAX_ABANDONED})
    api.voice_calls._run_voice_call_end("coder", "s_coder", "gpt-live", CALL)
    assert lifecycle.events == []
    api.voice_calls._run_voice_call_end("writer", "s_writer", "gpt-live", CALL)
    assert ("on_session_finalize", "writer",
            {"session_id": "s_writer", "platform": "desktop", "reason": "voice_call_ended"}) in lifecycle.events


def test_a_saved_call_ends_in_the_background(client, hermes, lifecycle, monkeypatch):
    finalized = threading.Event()
    finalize = sys.modules["hermes_cli.lifecycle"].finalize_session

    def finalize_and_signal(**kwargs):
        finalize(**kwargs)
        finalized.set()

    monkeypatch.setattr(sys.modules["hermes_cli.lifecycle"], "finalize_session", finalize_and_signal)
    monkeypatch.setattr(api.voice_calls, "_queue_voice_call_end", _queue_voice_call_end)
    session_id = client.post(f"{BASE}/voice/sessions?profile=coder", json={
        "engine": "grok-live", "call_id": "c", "turns": turns(("user", "hi"), ("assistant", "hello"))}).json()["session_id"]
    assert finalized.wait(5)
    # Let the worker finish the job (its count drops after the hooks) so no
    # other test sees it.
    deadline = time.monotonic() + 5
    while api.voice_calls._voice_end_pending and time.monotonic() < deadline:
        time.sleep(0.01)
    assert api.voice_calls._voice_end_pending == 0
    assert ("on_session_finalize", "coder",
            {"session_id": session_id, "platform": "desktop", "reason": "voice_call_ended"}) in lifecycle.events
    assert ("sync_turn", "hi", "hello", session_id) in lifecycle.events


def test_ends_past_the_backlog_are_skipped(hermes, monkeypatch):
    monkeypatch.setattr(api.voice_calls, "_voice_end_pending", 0)
    monkeypatch.setattr(api.voice_calls, "_voice_end_jobs", queue.SimpleQueue())
    monkeypatch.setattr(api.voice_calls, "VOICE_END_MAX_PENDING", 0)
    ran = []
    monkeypatch.setattr(api.voice_calls, "_run_voice_call_end", lambda *args: ran.append(args))
    _queue_voice_call_end(None, "s_call", "gpt-live", CALL)
    assert ran == [] and api.voice_calls._voice_end_pending == 0 and api.voice_calls._voice_end_jobs.empty()


def test_an_end_that_cant_be_queued_holds_no_slot(hermes, monkeypatch):
    class Full:
        def put(self, job):
            raise MemoryError

    monkeypatch.setattr(api.voice_calls, "_voice_end_pending", 0)
    monkeypatch.setattr(api.voice_calls, "_voice_end_jobs", Full())
    _queue_voice_call_end(None, "s_call", "gpt-live", CALL)
    assert api.voice_calls._voice_end_pending == 0


def test_a_provider_that_fails_to_start_is_still_shut_down(hermes, lifecycle, monkeypatch):
    def broken(session_id, **kwargs):
        raise RuntimeError("honcho unreachable")

    monkeypatch.setattr(lifecycle.provider, "initialize", broken)
    api.voice_calls._run_voice_call_end(None, "s_call", "gpt-live", CALL)
    assert [event[0] for event in lifecycle.events] == ["on_session_end", "shutdown", "on_session_finalize"]


def test_a_queueing_failure_never_fails_a_stored_save(client, hermes, monkeypatch):
    def broken(*args):
        raise RuntimeError("queue gone")

    monkeypatch.setattr(api.voice_calls, "_queue_voice_call_end", _queue_voice_call_end)
    monkeypatch.setattr(api.voice_calls, "_enqueue_voice_call_end", broken)
    assert save(client, turns=turns(("user", "a"))).status_code == 200


def test_the_end_runs_after_the_store_is_closed_under_the_save_lock(hermes, monkeypatch):
    opened = []
    original = FakeSessionDB.__init__

    def tracked(self, db_path=None):
        original(self, db_path)
        opened.append(self)

    monkeypatch.setattr(FakeSessionDB, "__init__", tracked)
    seen = []
    api.voice_calls.save_voice_turns({"call_id": "c", "engine": "gemini-live", "turns": turns(("user", "a"))},
                         on_end=lambda *args: seen.append((all(db.closed for db in opened),
                                                           api.voice_calls._voice_lock().locked())))
    assert seen == [(True, True)]


# --- Cards a live model showed --------------------------------------------------

CARD = {"type": "place", "places": [{"name": "Tartine", "lat": 37.76, "lon": -122.42, "rating": {"value": 4.6}}]}
CLEAN_CARD = {"type": "place", "places": [{"name": "Tartine", "lat": 37.76, "lon": -122.42}]}


def test_a_chat_calls_cards_are_kept_with_its_turns(client, hermes):
    chat(hermes)
    shown = turns(("user", "where's good"), ("assistant", "On screen: Tartine"))
    shown[1]["cards"] = [CARD, {"type": "weather"}]
    assert save(client, chat_id="chat-1", turns=shown).json()["written"] == 2
    [call] = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1", "call_id": "call-1"}).json()["calls"]
    assert "cards" not in call["turns"][0]
    assert call["turns"][1]["cards"] == [CLEAN_CARD], "only valid cards, normalized"


def test_a_saved_rows_cards_become_markdown(client, hermes):
    shown = turns(("assistant", "On screen: Tartine"))
    shown[0]["cards"] = [CARD]
    session_id = save(client, turns=shown).json()["session_id"]
    [message] = hermes.stores["default"].messages[session_id]
    assert "cards" not in message, "a session row holds text only"
    assert message["content"].startswith("On screen: Tartine\n\n**Tartine**")
    assert "maps.apple.com" in message["content"] and "4.6" not in message["content"]


def test_only_assistant_turns_carry_cards(client, hermes):
    chat(hermes)
    shown = turns(("user", "show me"))
    shown[0]["cards"] = [CARD]
    save(client, chat_id="chat-1", turns=shown)
    [call] = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "chat-1", "call_id": "call-1"}).json()["calls"]
    assert "cards" not in call["turns"][0]


# --- Voice jobs leave Desktop's list once answered ------------------------------

JOB_PROMPT = "[Background job started from a Conduit voice conversation. Nobody is watching.]\n\nCheck the GPU box"


def test_a_job_tagged_after_hermes_answered_it_is_archived(client, hermes, monkeypatch):
    # A live call tags its jobs when it ends; the job may be done by then.
    _archives_like_hermes(monkeypatch)
    store = chat(hermes, "done")
    store.messages["done"] = [{"role": "user", "content": JOB_PROMPT}, {"role": "assistant", "content": "Idle."}]
    chat(hermes, "running").messages["running"] = [{"role": "user", "content": JOB_PROMPT}]
    store.messages["typed"] = [{"role": "user", "content": JOB_PROMPT}, {"role": "assistant", "content": "Idle."},
                               {"role": "user", "content": "now the NAS"}, {"role": "assistant", "content": "Full."}]
    store.sessions["typed"] = {"id": "typed", "end_reason": None}
    for session_id in ("done", "running", "typed"):
        assert client.post(f"{BASE}/voice/tags", json={"session_id": session_id, "kind": "job",
                                                        "parent_id": "call-1"}).status_code == 200
    assert store.sessions["done"]["archived"] == 1 and store.sessions["done"]["auto_archived"] == 1
    assert "archived" not in store.sessions["running"] and "archived" not in store.sessions["typed"]
    # A Classic chat is archived only when its call ends, through /voice/archive.
    classic = chat(hermes, "classic")
    classic.messages["classic"] = [{"role": "user", "content": "(voice) hi"}, {"role": "assistant", "content": "hi"}]
    client.post(f"{BASE}/voice/tags", json={"session_id": "classic", "kind": "classic"})
    assert "archived" not in store.sessions["classic"]


def test_a_failed_job_archive_still_stores_the_tag(client, hermes, monkeypatch):
    _archives_like_hermes(monkeypatch, fail=True)
    store = chat(hermes, "done")
    store.messages["done"] = [{"role": "user", "content": JOB_PROMPT}, {"role": "assistant", "content": "Idle."}]
    assert client.post(f"{BASE}/voice/tags", json={"session_id": "done", "kind": "job"}).status_code == 200
    assert client.get(f"{BASE}/voice/tags").json()["tags"]["done"] == {"kind": "job"}


# --- Every chat's kept calls, for every device -----------------------------------


def test_the_tags_answer_lists_every_chats_calls(client, hermes):
    chat(hermes)
    chat(hermes, "chat-2")
    assert client.get(f"{BASE}/voice/tags").json()["chat_calls"] == []
    save(client, chat_id="chat-1", turns=turns(("user", "a"), ("assistant", "b")))
    save(client, chat_id="chat-2", call_id="call-2", engine="gpt-live", turns=turns(("user", "c")))
    # A reconnect continues call-1: it keeps its place, to its new last turn.
    save(client, chat_id="chat-1", turns=[{"index": 2, "role": "user", "text": "d", "at": 1_780_000_002}])
    listed = client.get(f"{BASE}/voice/tags").json()["chat_calls"]
    assert listed == [
        {"call_id": "call-1", "chat_id": "chat-1", "engine": "gemini-live",
         "started_at": 1_780_000_000, "ended_at": 1_780_000_002},
        {"call_id": "call-2", "chat_id": "chat-2", "engine": "gpt-live",
         "started_at": 1_780_000_000, "ended_at": 1_780_000_000},
    ]


def test_calls_a_chat_forgot_or_lost_leave_the_list(client, hermes, monkeypatch):
    store = chat(hermes)
    chat(hermes, "chat-2")
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_CHAT_CALLS", 2)
    for call_id in ("call-1", "call-2", "call-3"):
        save(client, chat_id="chat-1", call_id=call_id, turns=turns(("user", call_id)))
    save(client, chat_id="chat-2", call_id="call-4", turns=turns(("user", "x")))
    listed = lambda: [e["call_id"] for e in client.get(f"{BASE}/voice/tags").json()["chat_calls"]]
    assert listed() == ["call-2", "call-3", "call-4"]
    del store.sessions["chat-1"]
    assert save(client, chat_id="chat-1", call_id="call-5", turns=turns(("user", "y"))).status_code == 422
    assert listed() == ["call-4"]


def test_the_list_is_bounded_and_its_entries_checked(client, hermes, monkeypatch):
    store = chat(hermes)
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_CHAT_CALL_INDEX", 2)
    for call_id in ("call-1", "call-2", "call-3"):
        save(client, chat_id="chat-1", call_id=call_id, turns=turns(("user", call_id)))
    assert [e["call_id"] for e in client.get(f"{BASE}/voice/tags").json()["chat_calls"]] == ["call-2", "call-3"]
    store.meta[api.voice_calls.VOICE_CHAT_CALL_INDEX_KEY] = json.dumps([{"call_id": "ok", "chat_id": "chat-1"}, {"call_id": 3},
                                                            {"call_id": "x", "chat_id": "chat-1", "started_at": True}])
    assert client.get(f"{BASE}/voice/tags").json()["chat_calls"] == [
        {"call_id": "ok", "chat_id": "chat-1"}, {"call_id": "x", "chat_id": "chat-1"}]


def test_a_host_whose_calls_predate_the_list_reads_them_once(client, hermes, tmp_path):
    # Saved by an older plugin: the calls are in state_meta, the list isn't.
    home = tmp_path / "default"
    home.mkdir(exist_ok=True)
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.executemany("INSERT INTO state_meta VALUES (?, ?)", [
        ("conduit.voice.chat_call:late", json.dumps({"chat_id": "chat-1", "engine": "grok-live", "turns": [
            {"role": "user", "content": "a", "timestamp": 1_780_000_100},
            {"role": "assistant", "content": "b", "timestamp": 1_780_000_160}]})),
        ("conduit.voice.chat_call:early", json.dumps({"chat_id": "chat-2", "engine": "gpt-live", "turns": [
            {"role": "user", "content": "c", "timestamp": 1_780_000_000}]})),
        ("conduit.voice.chat_call:gone", ""),
        ("conduit.voice.chat_calls:chat-1", json.dumps(["late"])),
        ("conduit.voice.chat_callXlookalike", json.dumps({"chat_id": "chat-3", "turns": []})),
    ])
    conn.commit()
    conn.close()
    store = chat(hermes)
    chat(hermes, "chat-2")
    both = [
        {"call_id": "early", "chat_id": "chat-2", "engine": "gpt-live",
         "started_at": 1_780_000_000, "ended_at": 1_780_000_000},
        {"call_id": "late", "chat_id": "chat-1", "engine": "grok-live",
         "started_at": 1_780_000_100, "ended_at": 1_780_000_160},
    ]
    assert client.get(f"{BASE}/voice/tags").json()["chat_calls"] == both
    assert len(json.loads(store.meta[api.voice_calls.VOICE_CHAT_CALL_INDEX_KEY])) == 2, "kept from then on"
    # An unreadable list is read from the calls again, not emptied.
    store.meta[api.voice_calls.VOICE_CHAT_CALL_INDEX_KEY] = "not json"
    assert client.get(f"{BASE}/voice/tags").json()["chat_calls"] == both
    assert len(json.loads(store.meta[api.voice_calls.VOICE_CHAT_CALL_INDEX_KEY])) == 2


def test_a_failed_read_of_the_older_calls_is_tried_again(client, hermes, monkeypatch):
    store = chat(hermes)
    disk = [None]
    monkeypatch.setattr(api.voice_calls, "_chat_calls_on_disk", lambda: disk[0])
    assert client.get(f"{BASE}/voice/tags").json()["chat_calls"] == []
    # A save meanwhile doesn't start the list without them either.
    save(client, chat_id="chat-1", call_id="call-2", turns=turns(("user", "b")))
    assert api.voice_calls.VOICE_CHAT_CALL_INDEX_KEY not in store.meta
    disk[0] = [{"call_id": "call-1", "chat_id": "chat-1"}, {"call_id": "call-2", "chat_id": "chat-1"}]
    assert [e["call_id"] for e in client.get(f"{BASE}/voice/tags").json()["chat_calls"]] == ["call-1", "call-2"]
    assert api.voice_calls.VOICE_CHAT_CALL_INDEX_KEY in store.meta


def test_a_failed_backfill_write_still_answers(client, hermes, monkeypatch):
    store = chat(hermes)
    store.set_meta = lambda key, value: (_ for _ in ()).throw(RuntimeError("locked"))
    monkeypatch.setattr(api.voice_calls, "_chat_calls_on_disk", lambda: [{"call_id": "call-1", "chat_id": "chat-1"}])
    answer = client.get(f"{BASE}/voice/tags")
    assert answer.status_code == 200
    assert answer.json()["chat_calls"] == [{"call_id": "call-1", "chat_id": "chat-1"}]


def test_a_chat_deleted_in_desktop_leaves_the_list_when_asked(client, hermes):
    store = chat(hermes)
    chat(hermes, "chat-2")
    save(client, chat_id="chat-1", turns=turns(("user", "a")))
    save(client, chat_id="chat-2", call_id="call-2", turns=turns(("user", "b")))
    del store.sessions["chat-1"]  # no save reaches it again
    assert [e["call_id"] for e in client.get(f"{BASE}/voice/tags").json()["chat_calls"]] == ["call-2"]
    assert [e["call_id"] for e in json.loads(store.meta[api.voice_calls.VOICE_CHAT_CALL_INDEX_KEY])] == ["call-2"]
    assert store.meta[api.voice_calls.VOICE_CHAT_CALL_KEY.format(call_id="call-1")] == ""


def test_a_call_whose_list_write_failed_is_listed_on_the_retry(client, hermes, monkeypatch):
    store = chat(hermes)
    real = api.voice_calls._index_chat_call
    monkeypatch.setattr(api.voice_calls, "_index_chat_call", lambda *a: (_ for _ in ()).throw(RuntimeError("locked")))
    assert save(client, chat_id="chat-1", turns=turns(("user", "a"))).status_code >= 500
    monkeypatch.setattr(api.voice_calls, "_index_chat_call", real)
    assert save(client, chat_id="chat-1", turns=turns(("user", "a"))).json()["appended"] == 0
    assert [e["call_id"] for e in client.get(f"{BASE}/voice/tags").json()["chat_calls"]] == ["call-1"]


# --- A compressed chat keeps its calls (hermes-conduit issue 4015) ----------------


def compressed(hermes, tmp_path, *chain, others=()):
    """Hermes' session store after compressions continued the chat from one of
    ``chain`` to the next (``compression.in_place: false``); ``others`` are
    extra rows as (id, parent, parent's end reason kept as it is)."""
    home = tmp_path / "default"
    home.mkdir(exist_ok=True)
    conn = sqlite3.connect(home / "state.db")
    columns = api.session_usage._COLUMNS
    conn.execute(f"CREATE TABLE IF NOT EXISTS sessions ({', '.join(columns)})")

    def add(sid, parent, started, ended, end_reason, config=None):
        conn.execute("INSERT INTO sessions (id, source, parent_session_id, started_at, ended_at, end_reason, model_config) "
                     "VALUES (?, 'desktop', ?, ?, ?, ?, ?)", (sid, parent, started, ended, end_reason, config))

    for i, sid in enumerate(chain):
        last = i == len(chain) - 1
        add(sid, chain[i - 1] if i else None, 100 * i, None if last else 100 * (i + 1), None if last else "compression")
        chat(hermes, sid)
    for sid, parent, config in others:
        add(sid, parent, 1000, None, None, config)
        chat(hermes, sid)
    conn.commit()
    conn.close()
    return FakeSessionDB.stores["default"]


def test_a_call_from_before_a_compression_is_listed_with_the_chat_as_it_is_now(client, hermes, tmp_path):
    chat(hermes, "seg-1")
    save(client, chat_id="seg-1", turns=turns(("user", "a")))
    store = compressed(hermes, tmp_path, "seg-1", "seg-2", "seg-3")
    save(client, chat_id="seg-3", call_id="call-2", turns=turns(("user", "b")))
    answer = client.get(f"{BASE}/voice/tags").json()
    listed = answer["chat_calls"]
    assert [(e["call_id"], e["chat_id"]) for e in listed] == [("call-1", "seg-3"), ("call-2", "seg-3")]
    # Every id the chat has had, for a device that holds it by an earlier one.
    assert answer["chat_chains"] == {"seg-3": ["seg-1", "seg-2", "seg-3"]}
    # Each call stays filed under the row it was saved to.
    assert json.loads(store.meta["conduit.voice.chat_calls:seg-1"]) == ["call-1"]
    assert [e["chat_id"] for e in json.loads(store.meta[api.voice_calls.VOICE_CHAT_CALL_INDEX_KEY])] == ["seg-1", "seg-3"]


def test_a_compressed_chat_answers_for_the_calls_of_the_rows_it_was(client, hermes, tmp_path):
    chat(hermes, "seg-1")
    save(client, chat_id="seg-1", turns=turns(("user", "a")))
    compressed(hermes, tmp_path, "seg-1", "seg-2")
    save(client, chat_id="seg-2", call_id="call-2", turns=turns(("user", "b")))
    calls = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "seg-2"}).json()
    assert calls["chat_id"] == "seg-2" and [c["call_id"] for c in calls["calls"]] == ["call-1", "call-2"]
    one = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "seg-2", "call_id": "call-1"}).json()["calls"]
    assert [t["text"] for t in one[0]["turns"]] == ["a"]
    # A device still holding the earlier id reads them the same.
    early = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "seg-1", "call_id": "call-1"}).json()["calls"]
    assert [t["text"] for t in early[0]["turns"]] == ["a"]


def test_a_branch_or_a_subagents_run_is_not_the_chat(client, hermes, tmp_path):
    chat(hermes, "seg-1")
    save(client, chat_id="seg-1", turns=turns(("user", "a")))
    compressed(hermes, tmp_path, "seg-1", "seg-2", others=[
        ("branch", "seg-1", json.dumps({"_branched_from": "seg-1"})),
        ("run", "seg-2", json.dumps({"_delegate_from": "seg-2"})),
    ])
    answer = client.get(f"{BASE}/voice/tags").json()
    assert [e["chat_id"] for e in answer["chat_calls"]] == ["seg-2"]
    assert answer["chat_chains"] == {"seg-2": ["seg-1", "seg-2"]}
    for other in ("branch", "run"):
        assert client.get(f"{BASE}/voice/chat-calls", params={"chat_id": other}).json()["calls"] == []
        assert save(client, chat_id=other, turns=turns(("user", "a"), ("user", "b"))).status_code == 400


def test_a_resumed_call_continues_under_the_row_it_was_saved_to(client, hermes, tmp_path):
    chat(hermes, "seg-1")
    save(client, chat_id="seg-1", turns=turns(("user", "a")))
    store = compressed(hermes, tmp_path, "seg-1", "seg-2")
    body = save(client, chat_id="seg-2", turns=turns(("user", "a"), ("user", "b"))).json()
    assert body["chat_id"] == "seg-2" and body["written"] == 2 and body["appended"] == 1
    assert json.loads(store.meta["conduit.voice.chat_call:call-1"])["chat_id"] == "seg-1"
    assert json.loads(store.meta["conduit.voice.chat_calls:seg-1"]) == ["call-1"]
    assert "conduit.voice.chat_calls:seg-2" not in store.meta
    listed = client.get(f"{BASE}/voice/tags").json()["chat_calls"]
    assert [(e["call_id"], e["chat_id"], e["ended_at"]) for e in listed] == [("call-1", "seg-2", 1_780_000_001)]


def test_a_resumed_save_asks_again_when_the_compressions_cant_be_read_for_now(client, hermes, tmp_path, monkeypatch):
    chat(hermes, "seg-1")
    save(client, chat_id="seg-1", turns=turns(("user", "a")))
    store = compressed(hermes, tmp_path, "seg-1", "seg-2")
    real = api.session_usage._chain

    def busy(conn, start):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(api.session_usage, "_chain", busy)
    # Retryable, not "another chat's": Conduit keeps the turns and saves again.
    assert save(client, chat_id="seg-2", turns=turns(("user", "a"), ("user", "b"))).status_code == 409
    assert len(json.loads(store.meta["conduit.voice.chat_call:call-1"])["turns"]) == 1
    # The list still answers, each call under the id it was saved to.
    assert [e["chat_id"] for e in client.get(f"{BASE}/voice/tags").json()["chat_calls"]] == ["seg-1"]
    monkeypatch.setattr(api.session_usage, "_chain", real)
    assert save(client, chat_id="seg-2", turns=turns(("user", "a"), ("user", "b"))).json()["appended"] == 1


def test_a_long_chain_names_its_newest_ids(client, hermes, tmp_path, monkeypatch):
    chat(hermes, "seg-1")
    save(client, chat_id="seg-1", turns=turns(("user", "a")))
    compressed(hermes, tmp_path, "seg-1", "seg-2", "seg-3", "seg-4")
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_CHAT_CHAIN", 2)
    assert client.get(f"{BASE}/voice/tags").json()["chat_chains"] == {"seg-4": ["seg-3", "seg-4"]}


def test_a_store_whose_compressions_cant_be_read_lists_calls_as_saved(client, hermes, tmp_path):
    chat(hermes, "seg-1")
    save(client, chat_id="seg-1", turns=turns(("user", "a")))
    home = tmp_path / "default"
    home.mkdir(exist_ok=True)
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id, source, started_at)")  # an older Hermes
    conn.execute("INSERT INTO sessions VALUES ('seg-1', 'desktop', 1)")
    conn.commit()
    conn.close()
    answer = client.get(f"{BASE}/voice/tags").json()
    assert [e["chat_id"] for e in answer["chat_calls"]] == ["seg-1"] and answer["chat_chains"] == {}
    calls = client.get(f"{BASE}/voice/chat-calls", params={"chat_id": "seg-1"}).json()["calls"]
    assert [c["call_id"] for c in calls] == ["call-1"]


# --- A call Hermes placed hands its words to its chat (notifier 1205) ------------

@pytest.fixture
def handed(monkeypatch):
    """Runs each call's sender in place, through the real record. The chat
    takes a hand-off when ``taken["ok"]`` is True and refuses it when False;
    with None the sender waits in ``pending`` until ``flush()``. Refusals
    aren't retried unless a test sets CALL_HAND_OFF_RETRY_S; ``on_wait`` runs
    in each wait between tries, ``on_send`` while the chat is being handed."""
    sent = _HandOffList()
    sent.taken = {"ok": True}  # type: ignore[attr-defined]
    sent.pending = []  # type: ignore[attr-defined]
    sent.on_wait = []  # type: ignore[attr-defined]
    sent.on_send = []  # type: ignore[attr-defined]

    def hand(chat_id, lines, side_chat=None):
        said = [(m["role"], m["content"]) for m in lines]
        sent.append((chat_id, said, side_chat) if side_chat else (chat_id, said))
        if sent.on_send:
            sent.on_send.pop(0)()
        return bool(sent.taken["ok"])

    class Thread:
        def __init__(self, target, name, daemon):
            self.target, self.name, self.daemon = target, name, daemon

        def start(self):
            if self.name != "conduit-voice-hand-off":
                return threading.Thread(target=self.target, name=self.name, daemon=self.daemon).start()
            if sent.taken["ok"] is None:
                sent.pending.append(self.target)
            else:
                self.target()

    def flush():
        while sent.pending:
            sent.pending.pop(0)()

    def wait(seconds):
        if sent.on_wait:
            sent.on_wait.pop(0)()

    monkeypatch.setattr(api.voice_calls, "_hand_off_call", hand)
    monkeypatch.setattr(api.voice_calls, "threading",
                        types.SimpleNamespace(Thread=Thread, Lock=threading.Lock, Event=threading.Event))
    monkeypatch.setattr(api.voice_calls, "_sleep", wait)
    monkeypatch.setattr(api.voice_calls, "CALL_HAND_OFF_RETRY_S", ())
    sent.flush = flush  # type: ignore[attr-defined]
    return sent


class _HandOffList(list):
    pass


def _stored_call(store, call_id="call-1"):
    return json.loads(store.meta[api.voice_calls.VOICE_CHAT_CALL_KEY.format(call_id=call_id)])


def test_a_placed_calls_words_go_to_its_chat_once_per_save(client, hermes, handed):
    chat(hermes)
    save(client, chat_id="chat-1", ring_id="ring-7",
         turns=turns(("assistant", "Did the test work?"), ("user", "Yep, everything works")))
    # A reconnect's next save hands over only what it stored; the ring id isn't sent again.
    save(client, chat_id="chat-1", turns=turns(("assistant", "Did the test work?"), ("user", "Yep, everything works"),
                                               ("assistant", "Great"), ("user", "Run the next one")))
    assert handed == [("chat-1", [("assistant", "Did the test work?"), ("user", "Yep, everything works")]),
                      ("chat-1", [("assistant", "Great"), ("user", "Run the next one")])]


def test_a_scheduled_runs_chat_is_handed_nothing(client, hermes, handed):
    # Hermes refuses every message to a scheduled job's run (cron_session_read_only),
    # so neither a placed call's words nor a side chat's recap go there (issue 4376).
    store = chat(hermes)
    store.sessions["chat-1"]["source"] = "cron"
    body = save(client, chat_id="chat-1", ring_id="ring-7", side_chat_id="side-1",
                turns=turns(("assistant", "Traffic is heavy on the bridge."), ("user", "Check it again"))).json()
    assert body["ok"] and body["chat_id"] == "chat-1" and body["written"] == 2
    assert handed == []
    stored = _stored_call(store)
    assert "placed" not in stored and "side_chat" not in stored and "handing" not in stored


def test_only_what_came_after_the_last_hand_off_goes(client, hermes, handed):
    chat(hermes)
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(
        ("user", "Yep, this worked"),
        ("assistant", "Asked the chat: Yep, this worked. [Open chat](conduit://session/chat-1)"),
        ("assistant", "Good, I'll wrap that in."),
        ("user", "Also bump the version")))
    assert handed == [("chat-1", [("assistant", "Good, I'll wrap that in."), ("user", "Also bump the version")])]


def test_nothing_goes_when_the_user_said_nothing_new_or_hermes_didnt_place_it(client, hermes, handed):
    chat(hermes)
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(
        ("user", "Okay, bye"), ("assistant", "Asked the chat: Okay, bye. [Open chat](conduit://session/chat-1)")))
    save(client, chat_id="chat-1", call_id="call-2", turns=turns(("user", "a call I started"), ("assistant", "hi")))
    save(client, chat_id="chat-1", call_id="call-3", ring_id="not a ring id!", turns=turns(("user", "hello")))
    assert handed == []


def test_the_hand_off_reads_as_the_calls_lines_newest_kept():
    text = api.voice_calls.call_hand_off_text([{"role": "assistant", "content": "Did it ring?"},
                                               {"role": "user", "content": "Yes,\n  it did"}])
    assert "You (on the call): Did it ring?\nUser: Yes, it did" in text
    assert text.endswith("answer with exactly [SILENT] and nothing else.]")
    long = api.voice_calls.call_hand_off_text([{"role": "user", "content": "old " * 2000},
                                               {"role": "user", "content": "the newest line"}])
    assert "User: the newest line" in long and len(long) < api.voice_calls.CALL_HAND_OFF_MAX_CHARS + 1000


def test_a_side_chat_calls_words_recap_to_its_chat_once_per_save(client, hermes, handed):
    # Notifier issue 1247: the call's requests ran in a side chat, so its chat
    # hears all of it, its request notes included, and a reconnect's save only what's new.
    chat(hermes)
    said = [("user", "Book the table for eight"),
            ("assistant", "Asked Hermes: book the table. [Open chat](conduit://session/side-1)"),
            ("assistant", "Done, it's booked for eight.")]
    save(client, chat_id="chat-1", side_chat_id="side-1", turns=turns(*said))
    save(client, chat_id="chat-1", turns=turns(*said, ("user", "Thanks, and remind me at seven")))
    # A retry of the same turns hands nothing again.
    save(client, chat_id="chat-1", turns=turns(*said, ("user", "Thanks, and remind me at seven")))
    assert handed == [("chat-1", [(role, text) for role, text in said], "side-1"),
                      ("chat-1", [("user", "Thanks, and remind me at seven")], "side-1")]
    assert _stored_call(hermes.stores["default"])["side_chat"] == "side-1"


def test_a_side_chat_call_recaps_nothing_until_the_user_said_something(client, hermes, handed):
    chat(hermes)
    save(client, chat_id="chat-1", side_chat_id="side-1", turns=turns(("assistant", "Hi, what can I do?")))
    assert handed == []
    save(client, chat_id="chat-1", turns=turns(("assistant", "Hi, what can I do?"), ("user", "Nothing, bye")))
    assert handed == [("chat-1", [("assistant", "Hi, what can I do?"), ("user", "Nothing, bye")], "side-1")]


def test_a_placed_call_hands_its_words_even_naming_a_side_chat(client, hermes, handed):
    chat(hermes)
    save(client, chat_id="chat-1", ring_id="ring-7", side_chat_id="side-1", turns=turns(("user", "Yes, go ahead")))
    assert handed == [("chat-1", [("user", "Yes, go ahead")])]
    assert "side_chat" not in _stored_call(hermes.stores["default"])


def test_a_bad_side_chat_id_recaps_nothing(client, hermes, handed):
    chat(hermes)
    save(client, chat_id="chat-1", side_chat_id="not a chat id!", turns=turns(("user", "hello")))
    assert handed == []


def test_the_recap_reads_as_the_calls_lines_and_names_the_side_chat():
    text = api.voice_calls.call_hand_off_text([{"role": "user", "content": "Book it"},
                                               {"role": "assistant", "content": "Booked."}], "side-9")
    assert "side chat (Hermes session side-9)" in text
    assert "User: Book it\nYou (on the call): Booked." in text
    assert text.endswith("answer with exactly [SILENT] and nothing else.]")


def test_the_hand_off_wakes_the_chat_through_the_broker(hermes, monkeypatch):
    woke = []

    class Broker:
        def __init__(self, home):
            self.home = home

        def wake(self, chat_id, text):
            woke.append((chat_id, text))
            return "queued"

    module = types.SimpleNamespace(Broker=Broker, WAKE_SENT=frozenset({"queued"}))
    real = api.core._plugin_package_module
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: module if name == "work_broker" else real(name))
    api.voice_calls._hand_off_call("chat-1", [{"role": "user", "content": "yes go ahead"}])
    assert woke and woke[0][0] == "chat-1" and "User: yes go ahead" in woke[0][1]


def test_a_side_chat_calls_reply_in_a_later_save_is_recapped_too(client, hermes, handed):
    # notifier#1275 review: the user's words recapped, the side chat's reply comes in the next save alone.
    chat(hermes)
    asked = [("user", "Book the table for eight")]
    save(client, chat_id="chat-1", side_chat_id="side-1", turns=turns(*asked))
    save(client, chat_id="chat-1", turns=turns(*asked, ("assistant", "Booked it for eight.")))
    assert handed == [("chat-1", [("user", "Book the table for eight")], "side-1"),
                      ("chat-1", [("assistant", "Booked it for eight.")], "side-1")]


def test_a_save_while_a_side_chat_recap_is_on_its_way_joins_it(client, hermes, handed):
    # As a placed call's save joins its hand-off on the way: one recap, every line once.
    chat(hermes)
    handed.taken["ok"] = None
    asked = [("user", "Book the table for eight")]
    save(client, chat_id="chat-1", side_chat_id="side-1", turns=turns(*asked))
    save(client, chat_id="chat-1", turns=turns(*asked, ("assistant", "Booked it for eight.")))
    assert handed == [] and len(handed.pending) == 1
    handed.taken["ok"] = True
    handed.flush()
    assert handed == [("chat-1", [*asked, ("assistant", "Booked it for eight.")], "side-1")]


def test_a_side_chat_recap_the_chat_didnt_take_goes_with_the_next_save(client, hermes, handed):
    chat(hermes)
    handed.taken["ok"] = False
    asked = [("user", "Book the table"), ("assistant", "Asking Hermes.")]
    save(client, chat_id="chat-1", side_chat_id="side-1", turns=turns(*asked))
    handed.taken["ok"] = True
    save(client, chat_id="chat-1", turns=turns(*asked, ("assistant", "Booked.")))
    assert handed == [("chat-1", [("user", "Book the table"), ("assistant", "Asking Hermes.")], "side-1"),
                      ("chat-1", [("user", "Book the table"), ("assistant", "Asking Hermes."), ("assistant", "Booked.")], "side-1")]


def test_a_hand_off_the_chat_didnt_take_goes_with_the_next_save(client, hermes, handed):
    # notifier#1209: what the chat didn't hear is handed again, with what came after.
    chat(hermes)
    handed.taken["ok"] = False
    said = [("assistant", "Did the test work?"), ("user", "Yep")]
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(*said))
    handed.taken["ok"] = True
    save(client, chat_id="chat-1", turns=turns(*said, ("user", "And ship it")))
    # A retry with nothing new hands nothing: the chat has it all.
    save(client, chat_id="chat-1", turns=turns(*said, ("user", "And ship it")))
    assert handed == [("chat-1", [("assistant", "Did the test work?"), ("user", "Yep")]),
                      ("chat-1", [("assistant", "Did the test work?"), ("user", "Yep"), ("user", "And ship it")])]


def test_a_retry_with_nothing_new_hands_what_the_chat_didnt_hear(client, hermes, handed):
    chat(hermes)
    handed.taken["ok"] = False
    said = [("user", "Book it for six")]
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(*said))
    handed.taken["ok"] = True
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(*said))
    assert handed == [("chat-1", [("user", "Book it for six")])] * 2


def test_a_refused_hand_off_is_tried_again_then_taken(client, hermes, handed, monkeypatch):
    store = chat(hermes)
    monkeypatch.setattr(api.voice_calls, "CALL_HAND_OFF_RETRY_S", (10.0, 30.0))
    handed.taken["ok"] = False
    handed.on_wait.extend([lambda: None, lambda: handed.taken.update(ok=True)])
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(("user", "Book it")))
    assert handed == [("chat-1", [("user", "Book it")])] * 3
    assert _stored_call(store)["handed"] == 1 and "handing" not in _stored_call(store)


def test_a_hand_off_refused_on_every_try_goes_with_the_next_save(client, hermes, handed, monkeypatch):
    store = chat(hermes)
    monkeypatch.setattr(api.voice_calls, "CALL_HAND_OFF_RETRY_S", (10.0,))
    handed.taken["ok"] = False
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(("user", "Book it")))
    assert len(handed) == 2 and "handing" not in _stored_call(store)
    handed.taken["ok"] = True
    save(client, chat_id="chat-1", turns=turns(("user", "Book it")))
    assert handed[-1] == ("chat-1", [("user", "Book it")]) and _stored_call(store)["handed"] == 1


def test_the_calls_own_line_waits_for_the_users_answer(client, hermes, handed):
    # A save with only the call's question keeps it for the answer's hand-off.
    chat(hermes)
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(("assistant", "I'll book it for six, okay?")))
    save(client, chat_id="chat-1", turns=turns(("assistant", "I'll book it for six, okay?"), ("user", "👍")))
    save(client, chat_id="chat-1", turns=turns(("assistant", "I'll book it for six, okay?"), ("user", "👍"),
                                               ("user", "Yes")))
    assert handed == [("chat-1", [("assistant", "I'll book it for six, okay?"), ("user", "👍"), ("user", "Yes")])]


def test_a_mark_that_fails_once_is_tried_again_and_the_chat_isnt_woken_twice(client, hermes, handed, monkeypatch):
    store = chat(hermes)
    monkeypatch.setattr(api.voice_calls, "CALL_HAND_OFF_RETRY_S", (10.0,))
    real, fails = api.voice_calls._mark_call_handed, iter([True])

    def mark(call_id, upto):
        if next(fails, False):
            raise RuntimeError("locked")
        real(call_id, upto)

    monkeypatch.setattr(api.voice_calls, "_mark_call_handed", mark)
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(("user", "Book it")))
    save(client, chat_id="chat-1", turns=turns(("user", "Book it"), ("user", "for six")))
    assert handed == [("chat-1", [("user", "Book it")]), ("chat-1", [("user", "for six")])]
    assert _stored_call(store)["handed"] == 2


def test_a_mark_that_never_holds_lets_the_next_save_hand_again(client, hermes, handed, monkeypatch):
    # Saves never join a hand-off nobody sends: the chat may hear the first
    # line twice, but the new one isn't stalled.
    store = chat(hermes)
    monkeypatch.setattr(api.voice_calls, "_mark_call_handed",
                        lambda call_id, upto: (_ for _ in ()).throw(RuntimeError("locked")))
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(("user", "Book it")))
    assert handed == [("chat-1", [("user", "Book it")])] and "handing" not in _stored_call(store)
    save(client, chat_id="chat-1", turns=turns(("user", "Book it"), ("user", "for six")))
    assert handed[-1] == ("chat-1", [("user", "Book it"), ("user", "for six")])


def test_a_hand_off_with_no_thread_lets_the_next_save_start_one(client, hermes, handed, monkeypatch):
    store = chat(hermes)
    threads = api.voice_calls.threading

    class NoThread:
        def __init__(self, target, name, daemon):
            self.name = name

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(api.voice_calls, "threading", types.SimpleNamespace(
        Thread=NoThread, Lock=threading.Lock, Event=threading.Event))
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(("user", "Book it")))
    assert handed == [] and "handing" not in _stored_call(store)
    monkeypatch.setattr(api.voice_calls, "threading", threads)
    save(client, chat_id="chat-1", turns=turns(("user", "Book it")))
    assert handed == [("chat-1", [("user", "Book it")])]


def test_a_handed_count_that_isnt_one_reads_as_none(client, hermes, handed):
    store = chat(hermes)
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(("user", "Book it")))
    key = api.voice_calls.VOICE_CHAT_CALL_KEY.format(call_id="call-1")
    store.meta[key] = json.dumps({**json.loads(store.meta[key]), "handed": "x"})
    assert save(client, chat_id="chat-1", turns=turns(("user", "Book it"), ("user", "for six"))).status_code == 200
    assert handed[-1] == ("chat-1", [("user", "Book it"), ("user", "for six")])


def test_a_save_while_a_hand_off_is_on_its_way_joins_it(client, hermes, handed):
    # Conduit retrying a save whose answer it lost, and the call's next save,
    # while the first hand-off hasn't gone yet: one hand-off, every line once.
    chat(hermes)
    handed.taken["ok"] = None
    said = [("assistant", "Did the test work?"), ("user", "Yep")]
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(*said))
    save(client, chat_id="chat-1", turns=turns(*said))
    save(client, chat_id="chat-1", turns=turns(*said, ("user", "And ship it")))
    assert handed == [] and len(handed.pending) == 1
    handed.taken["ok"] = True
    handed.flush()
    assert handed == [("chat-1", [*said, ("user", "And ship it")])]


def test_a_save_while_the_chat_takes_a_hand_off_goes_right_after_it(client, hermes, handed):
    store = chat(hermes)
    said = [("user", "Yep")]
    handed.on_send.append(lambda: save(client, chat_id="chat-1", turns=turns(*said, ("user", "And ship it"))))
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(*said))
    assert handed == [("chat-1", said), ("chat-1", [("user", "And ship it")])]
    assert _stored_call(store)["handed"] == 2 and "handing" not in _stored_call(store)


def test_a_save_while_a_hand_off_waits_to_retry_doesnt_lose_its_lines(client, hermes, handed, monkeypatch):
    # The first try is refused; a save comes in during the wait. The retry
    # carries the first lines with the new ones, so none is lost.
    store = chat(hermes)
    monkeypatch.setattr(api.voice_calls, "CALL_HAND_OFF_RETRY_S", (10.0,))
    said = [("assistant", "Did the test work?"), ("user", "Yep")]
    handed.taken["ok"] = False

    def save_meanwhile():
        save(client, chat_id="chat-1", turns=turns(*said, ("user", "And ship it")))
        handed.taken["ok"] = True

    handed.on_wait.append(save_meanwhile)
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(*said))
    assert handed == [("chat-1", said), ("chat-1", [*said, ("user", "And ship it")])]
    assert _stored_call(store)["handed"] == 3


def test_a_hand_off_on_its_way_lapses(client, hermes, handed, monkeypatch):
    chat(hermes)
    handed.taken["ok"] = None
    said = [("user", "Book it for six")]
    save(client, chat_id="chat-1", ring_id="ring-7", turns=turns(*said))
    now = api.voice_calls.time.time()
    monkeypatch.setattr(api.voice_calls.time, "time", lambda: now + api.voice_calls.CALL_HAND_OFF_IN_FLIGHT_S + 1)
    handed.taken["ok"] = True
    save(client, chat_id="chat-1", turns=turns(*said))
    assert handed == [("chat-1", [("user", "Book it for six")])]
    # The sender that went quiet finds another took over, and stands down.
    handed.flush()
    assert handed == [("chat-1", [("user", "Book it for six")])]


# --- A resumed call from a long chat recaps to its home (hermes-conduit 3916) ---

def _stored_row_recap(store, call_id="call-2"):
    return json.loads(store.meta[api.voice_calls.VOICE_ROW_RECAP_KEY.format(call_id=call_id)])


def _standalone_row(client) -> str:
    """A saved call of its own, which a Resume appends to."""
    return save(client, turns=turns(("user", "The call before"))).json()["session_id"]


def _frozen_row_recap(client, store, call_id="call-2"):
    """A resumed call whose row holds turns 0-3, but whose record stopped at 1.

    The shape 0.242.0/0.242.1 left when a save named no home: the unnamed
    save's turns reached the row and never the record.
    """
    row = _standalone_row(client)
    save(client, session_id=row, call_id=call_id, chat_id="chat-1", side_chat_id="side-2",
         turns=turns(("user", "one"), ("assistant", "two"), ("user", "three"), ("assistant", "four")))
    store.meta[api.voice_calls.VOICE_ROW_RECAP_KEY.format(call_id=call_id)] = json.dumps({
        "session_id": row, "chat_id": "chat-1", "engine": "gemini-live", "first": 0,
        "turns": [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}],
        "handed": 2, "side_chat": "side-2",
    })
    return row


def test_a_resumed_calls_new_turns_recap_to_its_home(client, hermes, handed):
    store = chat(hermes)
    row = _standalone_row(client)
    said = [("user", "Book the table for eight"), ("assistant", "Booked it for eight.")]
    body = save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
                turns=turns(*said)).json()
    assert body["ok"] and body["session_id"] == row and body["written"] == 2
    assert handed == [("chat-1", said, "side-2")]
    # The row holds the new call's turns too.
    assert [m["content"] for m in store.messages[row]][-2:] == [text for _, text in said]
    assert _stored_row_recap(store)["side_chat"] == "side-2"


def test_a_resumed_call_from_a_scheduled_run_recaps_nothing_to_it(client, hermes, handed):
    # A scheduled job's run takes no messages (issue 4376): a resumed call homed there hands it no recap.
    store = chat(hermes)
    store.sessions["chat-1"]["source"] = "cron"
    row = _standalone_row(client)
    body = save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
                turns=turns(("user", "Check the bridge again"), ("assistant", "Still closed."))).json()
    assert body["ok"] and body["session_id"] == row and body["written"] == 2
    assert handed == []


def test_a_resumed_calls_retry_recaps_nothing_again(client, hermes, handed):
    chat(hermes)
    row = _standalone_row(client)
    said = [("user", "Book it"), ("assistant", "Booked.")]
    for _ in range(2):
        save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
             turns=turns(*said))
    assert handed == [("chat-1", said, "side-2")]


def test_a_resumed_call_naming_a_chat_that_isnt_one_saves_without_recapping(client, hermes, handed):
    chat(hermes)
    row = _standalone_row(client)
    # The row itself, and a chat that is gone, are never a home.
    save(client, session_id=row, call_id="call-2", chat_id=row, side_chat_id="side-2",
         turns=turns(("user", "hello")))
    save(client, session_id=row, call_id="call-3", chat_id="chat-gone", side_chat_id="side-3",
         turns=turns(("user", "hello")))
    assert handed == []
    assert api.voice_calls.VOICE_ROW_RECAP_KEY.format(call_id="call-2") not in hermes.stores["default"].meta


def test_a_resumed_call_with_a_bad_side_chat_recaps_nothing(client, hermes, handed):
    chat(hermes)
    row = _standalone_row(client)
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="not a chat id!",
         turns=turns(("user", "hello")))
    assert handed == []


def test_a_second_resume_recaps_only_its_own_turns(client, hermes, handed):
    chat(hermes)
    row = _standalone_row(client)
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(("user", "First resume")))
    save(client, session_id=row, call_id="call-3", chat_id="chat-1", side_chat_id="side-3",
         turns=turns(("user", "Second resume")))
    assert handed == [("chat-1", [("user", "First resume")], "side-2"),
                      ("chat-1", [("user", "Second resume")], "side-3")]


def test_a_resumed_chat_call_that_joined_first_recaps_only_its_new_turns(client, hermes, handed):
    # The call ran in its chat first, so the chat already heard it; a resume
    # that first names a side chat recaps from there, not the whole call.
    chat(hermes)
    before = [("user", "The call before"), ("assistant", "I'll look.")]
    save(client, chat_id="chat-1", turns=turns(*before))
    assert handed == []
    save(client, chat_id="chat-1", side_chat_id="side-1",
         turns=turns(*before, ("user", "The resumed part")))
    assert handed == [("chat-1", [("user", "The resumed part")], "side-1")]


def test_a_row_recaps_only_its_newest_turns(client, hermes, handed, monkeypatch):
    chat(hermes)
    row = _standalone_row(client)
    monkeypatch.setattr(api.voice_calls, "VOICE_MAX_CHAT_CALL_TURNS", 3)
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(("user", "one"), ("assistant", "two"), ("user", "three")))
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(("user", "four"), ("assistant", "five"), start=3))
    record = _stored_row_recap(hermes.stores["default"])
    assert [t["content"] for t in record["turns"]] == ["three", "four", "five"]
    assert record["first"] == 2
    assert handed == [("chat-1", [("user", "one"), ("assistant", "two"), ("user", "three")], "side-2"),
                      ("chat-1", [("user", "four"), ("assistant", "five")], "side-2")]


def test_a_row_save_with_no_turns_waits_for_a_turn_to_seed_its_recap(client, hermes, handed):
    store = chat(hermes)
    row = _standalone_row(client)
    save(client, session_id=row, call_id="call-2", turns=turns(("user", "one"), ("assistant", "two")))
    # A home-naming save with no turns records nothing yet: a base at 0 would
    # refuse the turn 2 that arrives next.
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2", turns=[])
    assert not store.meta.get(api.voice_calls.VOICE_ROW_RECAP_KEY.format(call_id="call-2"))
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(("user", "three"), start=2))
    assert handed == [("chat-1", [("user", "three")], "side-2")]


def test_a_row_recap_starting_mid_call_recaps_from_its_first_turn(client, hermes, handed):
    chat(hermes)
    row = _standalone_row(client)
    # An older save named no home; the first save that does starts at turn 2.
    save(client, session_id=row, call_id="call-2", turns=turns(("user", "one"), ("assistant", "two")))
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(("user", "three"), ("assistant", "four"), start=2))
    assert handed == [("chat-1", [("user", "three"), ("assistant", "four")], "side-2")]


def test_an_unnamed_save_keeps_a_resumed_calls_recap_going(client, hermes, handed):
    store = chat(hermes)
    row = _standalone_row(client)
    first = [("user", "Book the table for eight"), ("assistant", "Booked it.")]
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(*first))
    assert handed == [("chat-1", first, "side-2")]
    # A reconnect's save names only the row, not the home or a side chat.
    second = [("user", "Make it nine"), ("assistant", "Nine it is.")]
    save(client, session_id=row, call_id="call-2", turns=turns(*second, start=2))
    assert handed == [("chat-1", first, "side-2"), ("chat-1", second, "side-2")]
    # The next save names a new side chat; its turns continue the row and record.
    third = [("user", "And a high chair"), ("assistant", "Added.")]
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-3",
         turns=turns(*third, start=4))
    assert handed == [("chat-1", first, "side-2"), ("chat-1", second, "side-2"),
                      ("chat-1", third, "side-3")]
    record = _stored_row_recap(store)
    assert record["side_chat"] == "side-3" and record["handed"] == 6
    assert [t["content"] for t in record["turns"]] == [text for _, text in first + second + third]


def test_a_frozen_row_recap_continues_on_an_unnamed_save(client, hermes, handed):
    store = chat(hermes)
    row = _frozen_row_recap(client, store)
    handed.clear()
    later = [("user", "five"), ("assistant", "six")]
    # The row already holds turns 2-3; an unnamed save starting at 4 used to
    # freeze the record for good. It now restarts it there.
    save(client, session_id=row, call_id="call-2", turns=turns(*later, start=4))
    assert handed == [("chat-1", later, "side-2")]
    record = _stored_row_recap(store)
    assert record["first"] == 4 and record["handed"] == 6
    assert record["side_chat"] == "side-2"
    assert [t["content"] for t in record["turns"]] == [text for _, text in later]


def test_a_frozen_row_recap_restarts_at_a_named_save(client, hermes, handed, caplog):
    store = chat(hermes)
    row = _frozen_row_recap(client, store)
    handed.clear()
    later = [("user", "five"), ("assistant", "six")]
    with caplog.at_level("WARNING"):
        save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-3",
             turns=turns(*later, start=4))
    assert handed == [("chat-1", later, "side-3")]
    assert "restarting it at turn 4 (turns 2-3 stay in the row)" in caplog.text
    record = _stored_row_recap(store)
    assert record["first"] == 4 and record["handed"] == 6
    assert record["side_chat"] == "side-3"
    assert [t["content"] for t in record["turns"]] == [text for _, text in later]


def test_an_unnamed_save_joins_a_row_recaps_hand_off(client, hermes, handed):
    chat(hermes)
    row = _standalone_row(client)
    handed.taken["ok"] = None
    first = [("user", "Book it"), ("assistant", "Booked.")]
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(*first))
    second = [("user", "Make it nine"), ("assistant", "Nine it is.")]
    save(client, session_id=row, call_id="call-2", turns=turns(*second, start=2))
    assert handed == [] and len(handed.pending) == 1
    handed.taken["ok"] = True
    handed.flush()
    assert handed == [("chat-1", first + second, "side-2")]


def test_an_unnamed_save_with_no_turns_hands_nothing_again(client, hermes, handed):
    store = chat(hermes)
    row = _standalone_row(client)
    first = [("user", "Book it"), ("assistant", "Booked.")]
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(*first))
    handed.clear()
    save(client, session_id=row, call_id="call-2", turns=[])
    assert handed == []
    assert [t["content"] for t in _stored_row_recap(store)["turns"]] == [text for _, text in first]


def test_an_unnamed_save_with_a_bad_side_chat_recaps_nothing(client, hermes, handed):
    store = chat(hermes)
    row = _standalone_row(client)
    first = [("user", "Book it"), ("assistant", "Booked.")]
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(*first))
    handed.clear()
    # A malformed side chat still stores the row's turns but recaps nothing.
    save(client, session_id=row, call_id="call-2", side_chat_id="not a chat id!",
         turns=turns(("user", "Make it nine"), ("assistant", "Nine it is."), start=2))
    assert handed == []
    record = _stored_row_recap(store)
    assert [t["content"] for t in record["turns"]] == [text for _, text in first]
    assert record["handed"] == 2
    # A later usable save restarts it from there; the malformed run stays in the row.
    later = [("user", "five"), ("assistant", "six")]
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-3",
         turns=turns(*later, start=4))
    assert handed == [("chat-1", later, "side-3")]
    assert _stored_row_recap(store)["first"] == 4


def test_an_unnamed_save_with_a_bad_side_chat_and_no_recap_warns_nothing(client, hermes, handed, caplog):
    # Issue 1385: with no recap record there is no recap to stop, so the bad id isn't one to report.
    chat(hermes)
    row = _standalone_row(client)
    with caplog.at_level("WARNING"):
        response = save(client, session_id=row, call_id="call-2", side_chat_id="not a chat id!",
                        turns=turns(("user", "Make it nine"), ("assistant", "Nine it is.")))
    assert response.status_code == 200 and handed == []
    assert "isn't one" not in caplog.text


def test_an_unnamed_save_with_an_empty_side_chat_uses_the_record(client, hermes, handed):
    store = chat(hermes)
    row = _standalone_row(client)
    first = [("user", "Book it"), ("assistant", "Booked.")]
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(*first))
    handed.clear()
    second = [("user", "Make it nine"), ("assistant", "Nine it is.")]
    save(client, session_id=row, call_id="call-2", side_chat_id="", turns=turns(*second, start=2))
    assert handed == [("chat-1", second, "side-2")]
    record = _stored_row_recap(store)
    assert record["side_chat"] == "side-2"
    assert [t["content"] for t in record["turns"]] == [text for _, text in first + second]


def test_an_unnamed_save_with_a_side_chat_names_it(client, hermes, handed):
    store = chat(hermes)
    row = _standalone_row(client)
    first = [("user", "Book it"), ("assistant", "Booked.")]
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(*first))
    handed.clear()
    second = [("user", "Make it nine"), ("assistant", "Nine it is.")]
    save(client, session_id=row, call_id="call-2", side_chat_id="side-3",
         turns=turns(*second, start=2))
    assert handed == [("chat-1", second, "side-3")]
    record = _stored_row_recap(store)
    assert record["side_chat"] == "side-3"
    assert [t["content"] for t in record["turns"]] == [text for _, text in first + second]


def test_a_resumed_chat_call_names_its_new_side_chat(client, hermes, handed):
    chat(hermes)
    said = [("user", "The call before")]
    save(client, chat_id="chat-1", side_chat_id="side-1", turns=turns(*said))
    save(client, chat_id="chat-1", side_chat_id="side-2",
         turns=turns(*said, ("user", "The resumed part")))
    assert handed == [("chat-1", said, "side-1"),
                      ("chat-1", [("user", "The resumed part")], "side-2")]
    assert _stored_call(hermes.stores["default"])["side_chat"] == "side-2"


def test_deleting_a_resumed_calls_row_clears_its_recap(client, hermes, handed):
    store = chat(hermes)
    row = _standalone_row(client)
    save(client, session_id=row, call_id="call-2", chat_id="chat-1", side_chat_id="side-2",
         turns=turns(("user", "hello")))
    del store.sessions[row]
    save(client, session_id=row, call_id="call-2", turns=turns(("user", "hello")))
    # A gone row's save is refused; its recap record is let go with it.
    assert not store.meta.get(api.voice_calls.VOICE_ROW_RECAP_KEY.format(call_id="call-2"))
