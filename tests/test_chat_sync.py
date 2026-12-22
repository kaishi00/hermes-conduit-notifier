"""Composer drafts and starred chats synced across devices (chat_sync_store,
dashboard/api/chat_sync.py)."""

import contextlib
import importlib.util
import json
import os
import pathlib
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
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


sync_store = _load("conduit_push.chat_sync_store", ROOT / "chat_sync_store.py")
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_chat_sync", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)

ChatSyncStore = sync_store.ChatSyncStore
ChatSyncError = sync_store.ChatSyncError

PHONE = "phone-installation-1"
IPAD = "ipad-installation-2"


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def store(tmp_path, clock):
    return ChatSyncStore(tmp_path, clock=clock)


def _body(installation=PHONE, drafts=None, stars=None, **extra):
    body = {"installation_id": installation}
    if drafts is not None:
        body["drafts"] = drafts
    if stars is not None:
        body["stars"] = stars
    body.update(extra)
    return body


def _draft(text, updated_at, quotes=None, **extra):
    entry = {"text": text, "updated_at": updated_at}
    if quotes is not None:
        entry["quotes"] = quotes
    entry.update(extra)
    return entry


def _star(starred, updated_at):
    return {"starred": starred, "updated_at": updated_at}


# --- Store ----------------------------------------------------------------------


def test_a_new_profile_has_an_empty_snapshot_and_no_file(store, clock):
    assert store.snapshot() == {"revision": 0, "server_time": clock.now, "drafts": {}, "stars": {}}
    assert not store.path.exists()


def test_a_draft_and_a_star_reach_another_device_and_persist(store, clock):
    store.sync(_body(PHONE, drafts={"chat-1": _draft("hello", 1700000000000)},
                     stars={"chat-1": _star(True, 1700000000000)}))
    seen = ChatSyncStore(store.path.parent, clock=clock).snapshot()
    assert seen["revision"] == 1
    assert seen["drafts"]["chat-1"] == {"text": "hello", "quotes": [], "updated_at": 1700000000000.0,
                                        "by": PHONE, "by_name": "Conduit"}
    assert "cleared" not in seen["drafts"]["chat-1"]
    assert seen["stars"]["chat-1"] == {"starred": True, "updated_at": 1700000000000.0, "by": PHONE,
                                       "by_name": "Conduit"}


def test_quotes_round_trip_with_their_optional_comment(store):
    quotes = [{"author": "Sam", "text": "See you at 5", "comment": "about dinner"},
              {"author": "Alex", "text": "Sounds good"}]
    seen = store.sync(_body(PHONE, drafts={"c": _draft("Yes!", 10, quotes=quotes)}))
    assert seen["drafts"]["c"]["quotes"] == quotes


def test_the_newest_edit_wins_and_older_edits_are_ignored(store):
    store.sync(_body(PHONE, drafts={"c": _draft("one", 2000)}))
    seen = store.sync(_body(IPAD, drafts={"c": _draft("two", 3000)}))
    assert seen["drafts"]["c"]["text"] == "two" and seen["drafts"]["c"]["by"] == IPAD
    assert seen["revision"] == 2
    older = store.sync(_body(PHONE, drafts={"c": _draft("old", 2500)}))
    assert older["drafts"]["c"]["text"] == "two" and older["revision"] == 2


def test_a_tie_breaks_by_installation_id_and_the_same_device_may_replace(store):
    # "phone…" sorts after "ipad…".
    store.sync(_body(IPAD, drafts={"c": _draft("ipad", 4000)}))
    seen = store.sync(_body(PHONE, drafts={"c": _draft("phone", 4000)}))
    assert seen["drafts"]["c"]["text"] == "phone" and seen["drafts"]["c"]["by"] == PHONE
    assert seen["revision"] == 2
    lower = store.sync(_body(IPAD, drafts={"c": _draft("ipad again", 4000)}))
    assert lower["drafts"]["c"]["text"] == "phone" and lower["revision"] == 2
    replaced = store.sync(_body(PHONE, drafts={"c": _draft("phone edited", 4000)}))
    assert replaced["drafts"]["c"]["text"] == "phone edited" and replaced["revision"] == 3


def test_a_cleared_draft_is_a_tombstone_until_a_newer_edit(store):
    store.sync(_body(PHONE, drafts={"c": _draft("draft", 2000)}))
    cleared = store.sync(_body(PHONE, drafts={"c": {"cleared": True, "updated_at": 3000}}))
    assert cleared["drafts"]["c"] == {"cleared": True, "updated_at": 3000.0, "by": PHONE,
                                      "by_name": "Conduit"}
    assert cleared["revision"] == 2
    older = store.sync(_body(IPAD, drafts={"c": _draft("older", 2500)}))
    assert older["drafts"]["c"]["cleared"] is True and older["revision"] == 2
    newer = store.sync(_body(IPAD, drafts={"c": _draft("newer", 4000, quotes=[
        {"author": "Sam", "text": "hi", "comment": "note"}])}))
    entry = newer["drafts"]["c"]
    assert entry["text"] == "newer" and "cleared" not in entry
    assert entry["quotes"] == [{"author": "Sam", "text": "hi", "comment": "note"}]
    assert newer["revision"] == 3


def test_a_cleared_draft_with_cleared_false_is_a_normal_draft(store):
    seen = store.sync(_body(PHONE, drafts={"c": _draft("hi", 10, cleared=False)}))
    assert seen["drafts"]["c"]["text"] == "hi" and "cleared" not in seen["drafts"]["c"]


def test_stars_toggle_both_ways_and_older_toggles_are_ignored(store):
    seen = store.sync(_body(PHONE, stars={"c": _star(True, 1000)}))
    assert seen["stars"]["c"] == {"starred": True, "updated_at": 1000.0, "by": PHONE,
                                  "by_name": "Conduit"}
    seen = store.sync(_body(IPAD, stars={"c": _star(False, 2000)}))
    assert seen["stars"]["c"] == {"starred": False, "updated_at": 2000.0, "by": IPAD,
                                  "by_name": "Conduit"}
    ignored = store.sync(_body(PHONE, stars={"c": _star(True, 1500)}))
    assert ignored["stars"]["c"]["starred"] is False and ignored["revision"] == 2


@pytest.mark.parametrize("body", [
    None,
    [],
    "x",
    {"drafts": {}},
    {"installation_id": "short", "drafts": {}},
    {"installation_id": "bad id with spaces", "drafts": {}},
    {"installation_id": PHONE + "\n", "drafts": {}},
    {"installation_id": PHONE, "device": 5},
    {"installation_id": PHONE, "drafts": []},
    {"installation_id": PHONE, "stars": []},
    {"installation_id": PHONE, "drafts": {"": _draft("x", 1)}},
    {"installation_id": PHONE, "drafts": {"a" * 201: _draft("x", 1)}},
    {"installation_id": PHONE, "drafts": {"a\n": _draft("x", 1)}},
    {"installation_id": PHONE, "drafts": {"c": "text"}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x"}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": 1, "updated_at": 1}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": True}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": -1}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": 4102444800000}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": "1"}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": float("nan")}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x" * 20001, "updated_at": 1}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": 1, "quotes": "no"}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": 1,
                                                "quotes": [{"author": "a", "text": "b"}] * 51}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": 1,
                                                "quotes": [{"author": 1, "text": "b"}]}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": 1,
                                                "quotes": [{"author": "a", "text": "b" * 20001}]}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": 1,
                                                "quotes": [{"author": "a", "text": "b", "comment": 5}]}}},
    {"installation_id": PHONE, "drafts": {"c": {"cleared": "yes", "updated_at": 1}}},
    {"installation_id": PHONE, "drafts": {"c": {"cleared": 1, "updated_at": 1}}},
    {"installation_id": PHONE, "stars": {"c": {"starred": "yes", "updated_at": 1}}},
    {"installation_id": PHONE, "stars": {"c": {"starred": True}}},
    {"installation_id": PHONE, "stars": {"c": {"starred": True, "updated_at": -1}}},
])
def test_malformed_syncs_are_refused_and_keep_nothing(store, body):
    with pytest.raises(ChatSyncError):
        store.sync(body)
    assert not store.path.exists()


def test_revision_only_moves_when_something_changed(store):
    first = store.sync(_body(PHONE, drafts={"c": _draft("x", 1000)},
                             stars={"s": _star(True, 1000)}))
    assert first["revision"] == 1
    same = store.sync(_body(PHONE, drafts={"c": _draft("x", 1000)},
                            stars={"s": _star(True, 1000)}))
    assert same["revision"] == 1
    assert store.sync(_body(IPAD))["revision"] == 1
    older = store.sync(_body(IPAD, drafts={"c": _draft("old", 500)},
                             stars={"s": _star(False, 500)}))
    assert older["revision"] == 1
    newer = store.sync(_body(IPAD, drafts={"c": _draft("new", 2000)},
                             stars={"s": _star(False, 2000)}))
    assert newer["revision"] == 2


def test_an_empty_sync_leaves_the_file_unchanged(store):
    store.sync(_body(PHONE, drafts={"c": _draft("x", 1000)}))
    before = store.path.read_text(encoding="utf-8")
    assert store.sync(_body(IPAD))["revision"] == 1
    assert store.path.read_text(encoding="utf-8") == before


def test_tombstones_prune_after_thirty_days_and_stay_pruned(store, clock):
    store.sync(_body(PHONE, drafts={"a": _draft("keep", 1000), "b": _draft("gone", 2000)}))
    store.sync(_body(PHONE, drafts={"b": {"cleared": True, "updated_at": 3000}}))
    clock.now += sync_store.TOMBSTONE_TTL_S
    assert "b" in store.snapshot()["drafts"]
    clock.now += 1
    seen = store.snapshot()
    assert "b" not in seen["drafts"] and seen["drafts"]["a"]["text"] == "keep"
    store.sync(_body(PHONE, drafts={"c": _draft("later", 4000)}))
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert set(raw["drafts"]) == {"a", "c"}


def test_a_no_op_sync_persists_expired_tombstone_pruning(store, clock):
    store.sync(_body(PHONE, drafts={"a": _draft("keep", 1000), "b": _draft("gone", 2000)}))
    store.sync(_body(PHONE, drafts={"b": {"cleared": True, "updated_at": 3000}}))
    clock.now += sync_store.TOMBSTONE_TTL_S + 1
    # A read ages the tombstone out in memory; the file still holds it until a write.
    assert "b" not in store.snapshot()["drafts"]
    assert "b" in json.loads(store.path.read_text(encoding="utf-8"))["drafts"]
    seen = store.sync(_body(IPAD))  # changes nothing
    assert seen["revision"] == 2 and "b" not in seen["drafts"]
    assert set(json.loads(store.path.read_text(encoding="utf-8"))["drafts"]) == {"a"}


def test_drafts_and_stars_are_capped_dropping_the_oldest(store, monkeypatch):
    monkeypatch.setattr(sync_store, "MAX_DRAFTS", 2)
    monkeypatch.setattr(sync_store, "MAX_STARS", 2)
    seen = store.sync(_body(PHONE, drafts={"d1": _draft("1", 100), "d2": _draft("2", 300),
                                           "d3": _draft("3", 200)},
                            stars={"s1": _star(True, 10), "s2": _star(True, 30), "s3": _star(False, 20)}))
    assert set(seen["drafts"]) == {"d2", "d3"}
    assert set(seen["stars"]) == {"s2", "s3"}
    assert seen["revision"] == 1


def test_the_whole_file_is_pruned_to_fit(store, monkeypatch, clock):
    monkeypatch.setattr(sync_store, "MAX_TOTAL_BYTES", 600)
    store.sync(_body(PHONE, drafts={"a": _draft("x" * 300, 100)}))
    seen = store.sync(_body(PHONE, drafts={"b": _draft("y" * 300, 200)}))
    assert "a" not in seen["drafts"] and "b" in seen["drafts"]
    assert len(store.path.read_bytes()) <= 600
    assert seen["revision"] == 2


def test_a_corrupt_or_hand_edited_file_reads_safely(tmp_path, clock):
    store = ChatSyncStore(tmp_path, clock=clock)
    store.path.write_text("{not json", encoding="utf-8")
    assert store.snapshot() == {"revision": 0, "server_time": clock.now, "drafts": {}, "stars": {}}
    store.path.write_text(json.dumps({"revision": 5, "drafts": {
        "ok": {"text": "hi", "quotes": [], "updated_at": 10, "by": PHONE, "received": clock.now},
        "no-by": {"text": "x", "updated_at": 10, "by": "short", "received": clock.now},
        "bad-time": {"text": "x", "updated_at": 10, "by": PHONE, "received": True},
    }, "stars": {"s": {"starred": True, "updated_at": 5, "by": PHONE, "received": clock.now}}}))
    seen = store.snapshot()
    assert set(seen["drafts"]) == {"ok"} and seen["revision"] == 5
    assert seen["stars"]["s"]["starred"] is True


def test_the_file_is_private(store):
    store.sync(_body(PHONE, drafts={"c": _draft("x", 1)}))
    assert store.path.name == "conduit-chat-sync.json"
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_an_unreadable_file_is_not_overwritten(store, monkeypatch):
    store.sync(_body(PHONE, drafts={"c": _draft("x", 1)}))
    saved = store.path.read_text(encoding="utf-8")
    real = type(store.path).read_text

    def unreadable(path, *args, **kwargs):
        if path == store.path:
            raise PermissionError("busy")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(type(store.path), "read_text", unreadable)
    with pytest.raises(OSError):
        store.sync(_body(IPAD, drafts={"c": _draft("y", 2)}))
    monkeypatch.undo()
    assert store.path.read_text(encoding="utf-8") == saved


# --- Routes ---------------------------------------------------------------------


_profile = {"name": ""}


@contextlib.contextmanager
def _fake_scope(profile):
    previous = _profile["name"]
    _profile["name"] = (profile or "").strip()
    try:
        yield
    finally:
        _profile["name"] = previous


@pytest.fixture()
def route_home(tmp_path, monkeypatch):
    homes = {"default": tmp_path / "default", "work": tmp_path / "work"}
    monkeypatch.setattr(api.core, "_calls_home", lambda: homes[_profile["name"] or "default"])
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: _fake_scope(profile))
    api.chat_sync._chat_sync_limiter._mints.clear()
    return homes


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_the_routes_read_and_save_drafts_and_stars(route_home):
    http = _http()
    empty = http.get(f"{BASE}/chats/sync")
    assert empty.status_code == 200 and empty.headers["cache-control"] == "no-store"
    body = empty.json()
    assert body["ok"] is True and body["revision"] == 0
    assert isinstance(body["server_time"], float)
    assert body["drafts"] == {} and body["stars"] == {}

    post = http.post(f"{BASE}/chats/sync", json={
        "installation_id": PHONE, "device": "iPhone",
        "drafts": {"chat-1": _draft("hi", 1700000000000, quotes=[{"author": "Sam", "text": "there"}])},
        "stars": {"chat-1": _star(True, 1700000000000)},
    })
    assert post.status_code == 200 and post.headers["cache-control"] == "no-store"
    saved = post.json()
    assert saved["ok"] is True and saved["revision"] == 1
    assert saved["drafts"]["chat-1"] == {
        "text": "hi", "quotes": [{"author": "Sam", "text": "there"}],
        "updated_at": 1700000000000.0, "by": PHONE, "by_name": "iPhone"}
    assert saved["stars"]["chat-1"] == {"starred": True, "updated_at": 1700000000000.0, "by": PHONE,
                                        "by_name": "iPhone"}

    read = http.get(f"{BASE}/chats/sync")
    assert read.status_code == 200 and read.headers["cache-control"] == "no-store"
    assert read.json()["revision"] == 1
    assert read.json()["drafts"] == saved["drafts"] and read.json()["stars"] == saved["stars"]

    ignored = http.post(f"{BASE}/chats/sync", json={
        "installation_id": PHONE, "drafts": {"chat-1": _draft("older", 1600000000000)}}).json()
    assert ignored["revision"] == 1 and ignored["drafts"]["chat-1"]["text"] == "hi"


@pytest.mark.parametrize("body", [
    [], {"drafts": {}}, {"installation_id": "x"},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": -1}}},
    {"installation_id": PHONE, "drafts": {"c": {"text": "x", "updated_at": 1,
                                                "quotes": [{"author": "a"}]}}},
    {"installation_id": PHONE, "drafts": {"c": {"cleared": "true", "updated_at": 1}}},
    {"installation_id": PHONE, "stars": {"c": {"starred": 1, "updated_at": 1}}},
])
def test_the_route_refuses_malformed_bodies(route_home, body):
    response = _http().post(f"{BASE}/chats/sync", json=body)
    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"


def test_the_route_refuses_malformed_json_and_oversized_bodies(route_home):
    http = _http()
    bad = http.post(f"{BASE}/chats/sync", content=b"{not json", headers={"content-type": "application/json"})
    assert bad.status_code == 400 and bad.headers["cache-control"] == "no-store"
    big = http.post(f"{BASE}/chats/sync", content=b"x" * (600 * 1024 + 1),
                    headers={"content-type": "application/json"})
    assert big.status_code == 413 and big.headers["cache-control"] == "no-store"


def test_profiles_keep_their_own_drafts_and_stars(route_home):
    http = _http()
    assert http.post(f"{BASE}/chats/sync?profile=work",
                     json=_body(PHONE, drafts={"c": _draft("work", 1000)})).status_code == 200
    assert http.post(f"{BASE}/chats/sync",
                     json=_body(PHONE, drafts={"c": _draft("default", 2000)})).status_code == 200
    work = http.get(f"{BASE}/chats/sync?profile=work").json()
    default = http.get(f"{BASE}/chats/sync").json()
    assert work["drafts"]["c"]["text"] == "work" and default["drafts"]["c"]["text"] == "default"
    assert work["revision"] == 1 and default["revision"] == 1
    assert (route_home["work"] / sync_store.FILE_NAME).exists()
    assert (route_home["default"] / sync_store.FILE_NAME).exists()


def test_chat_sync_is_a_capability():
    assert "chat-sync" in api.capabilities.ROUTE_CAPABILITIES


def test_a_single_draft_too_large_for_the_file_is_refused_not_evicting_others(store, monkeypatch):
    monkeypatch.setattr(sync_store, "MAX_TOTAL_BYTES", 600)
    store.sync(_body(PHONE, drafts={"keep": _draft("a", 100)}))
    with pytest.raises(sync_store.ChatSyncError) as exc:
        store.sync(_body(IPAD, drafts={"huge": _draft("x" * 590, 200)}))
    assert exc.value.code == "too_large"
    assert set(store.snapshot()["drafts"]) == {"keep"}


def test_a_single_draft_is_measured_as_the_whole_file_it_needs(store, monkeypatch):
    # The old reserve was a byte short of the stored entry's own metadata
    # (by, by_name, received), the file's wrapper and the revision's digits:
    # a draft at the boundary was accepted and then dropped by _prune_size.
    monkeypatch.setattr(sync_store, "MAX_TOTAL_BYTES", 600)
    chat_id = "chat-" + "\U0001f600" * 20  # a multi-byte key, up to 200 characters
    device = "Eric's iPhone 15 Pro"
    installation = "ipad-installation-2-abcd"

    def single_file_bytes(text_len):
        stored = {"text": "x" * text_len, "quotes": [], "updated_at": 1000.0,
                  "by": installation, "by_name": device, "received": 1_000_000.0}
        state = {"version": 1, "revision": sync_store._REVISION_SLACK,
                 "drafts": {chat_id: stored}, "stars": {}}
        return len(sync_store._encoded(state).encode("utf-8"))

    fit = 600 - single_file_bytes(0)
    assert single_file_bytes(fit) == 600
    body = {"installation_id": installation, "device": device,
            "drafts": {chat_id: _draft("x" * fit, 1000)}}
    seen = store.sync(body)
    assert seen["drafts"][chat_id]["text"] == "x" * fit
    assert len(store.path.read_bytes()) <= 600
    too_big = {"installation_id": installation, "device": device,
               "drafts": {chat_id: _draft("x" * (fit + 1), 2000)}}
    with pytest.raises(sync_store.ChatSyncError) as exc:
        store.sync(too_big)
    assert exc.value.code == "too_large"
    assert store.snapshot()["drafts"][chat_id]["text"] == "x" * fit


def test_the_device_name_is_kept_and_echoed_as_by_name(store):
    seen = store.sync(_body(PHONE, drafts={"c": _draft("hi", 1000)},
                            device="  Eric's \n iPhone 10  "))
    assert seen["drafts"]["c"]["by_name"] == "Eric's iPhone 10"
    stored = json.loads(store.path.read_text(encoding="utf-8"))
    assert stored["drafts"]["c"]["by_name"] == "Eric's iPhone 10"
    long = store.sync(_body(IPAD, stars={"s": _star(True, 2000)}, device="D" * 80))
    assert long["stars"]["s"]["by_name"] == "D" * 60
    assert long["drafts"]["c"]["by_name"] == "Eric's iPhone 10"
    bare = store.sync(_body(IPAD, stars={"s2": _star(True, 3000)}))
    assert bare["stars"]["s2"]["by_name"] == "Conduit"
    assert store.sync(_body(PHONE, drafts={"c": {"cleared": True, "updated_at": 4000}},
                            device="Phone"))["drafts"]["c"]["by_name"] == "Phone"


def test_a_rename_refreshes_the_name_on_unchanged_records(store, clock):
    store.sync(_body(PHONE, drafts={"c": _draft("hi", 1000)}, stars={"s": _star(True, 1000)},
                     device="Old Phone"))
    clock.now += 50
    seen = store.sync(_body(PHONE, drafts={"c": _draft("hi", 1000)}, stars={"s": _star(True, 1000)},
                            device="New Phone"))
    assert seen["revision"] == 2
    assert seen["drafts"]["c"]["by_name"] == "New Phone" and seen["stars"]["s"]["by_name"] == "New Phone"
    stored = json.loads(store.path.read_text(encoding="utf-8"))
    assert stored["drafts"]["c"]["received"] == 1_000_000.0
    assert stored["drafts"]["c"]["by_name"] == "New Phone"
    again = store.sync(_body(PHONE, drafts={"c": _draft("hi", 1000)}, stars={"s": _star(True, 1000)},
                            device="New Phone"))
    assert again["revision"] == 2


def test_a_rename_does_not_renew_a_tombstone(store, clock):
    store.sync(_body(PHONE, drafts={"c": _draft("hi", 1000)}, device="Old"))
    cleared = store.sync(_body(PHONE, drafts={"c": {"cleared": True, "updated_at": 2000}}, device="Old"))
    assert cleared["drafts"]["c"]["by_name"] == "Old"
    tombstone_received = json.loads(store.path.read_text(encoding="utf-8"))["drafts"]["c"]["received"]
    clock.now = tombstone_received + sync_store.TOMBSTONE_TTL_S - 10
    seen = store.sync(_body(PHONE, drafts={"c": {"cleared": True, "updated_at": 2000}}, device="New"))
    assert seen["drafts"]["c"]["by_name"] == "New"
    assert json.loads(store.path.read_text(encoding="utf-8"))["drafts"]["c"]["received"] == tombstone_received
    clock.now += 11
    assert "c" not in store.snapshot()["drafts"]


def test_a_rename_does_not_evict_records_at_the_size_cap(store, monkeypatch, clock):
    store.sync(_body(PHONE, drafts={"old": _draft("old", 100), "c": _draft("hello", 2000)},
                     device="OldDeviceName"))
    clock.now += 50
    state = json.loads(store.path.read_text(encoding="utf-8"))
    state["revision"] = 9
    store.path.write_text(sync_store._encoded(state), encoding="utf-8")
    raw = store.path.read_bytes()
    monkeypatch.setattr(sync_store, "MAX_TOTAL_BYTES", len(raw))
    too_long = store.sync(_body(PHONE, drafts={"c": _draft("hello", 2000)},
                               device="Phone's very long new name"))
    assert set(too_long["drafts"]) == {"old", "c"}
    assert too_long["drafts"]["c"]["by_name"] == "OldDeviceName" and too_long["revision"] == 9
    assert store.path.read_bytes() == raw
    # A same-length name would fit now but not after the 9 -> 10 revision
    # rollover adds a byte, so it must not be saved over the cap.
    rolled = store.sync(_body(PHONE, drafts={"c": _draft("hello", 2000)}, device="NewDeviceName"))
    assert set(rolled["drafts"]) == {"old", "c"}
    assert rolled["drafts"]["c"]["by_name"] == "OldDeviceName" and rolled["revision"] == 9
    assert store.path.read_bytes() == raw
    # A shorter name frees enough bytes to fit even the longer revision.
    shorter = store.sync(_body(PHONE, drafts={"c": _draft("hello", 2000)}, device="P"))
    assert set(shorter["drafts"]) == {"old", "c"} and shorter["drafts"]["c"]["by_name"] == "P"
    assert shorter["revision"] == 10 and len(store.path.read_bytes()) <= len(raw)


def test_loading_an_older_file_does_not_grow_its_records(tmp_path, clock, monkeypatch):
    # A file written before by_name existed loads without gaining the field, so
    # a file at the size cap doesn't lose records to bytes it never held.
    store = ChatSyncStore(tmp_path, clock=clock)
    older = {"version": 1, "revision": 3, "drafts": {"c": {"text": "words", "quotes": [], "updated_at": 1000.0,
                                             "by": PHONE, "received": clock.now},
                                       "keep": {"text": "more", "quotes": [], "updated_at": 500.0,
                                                "by": PHONE, "received": clock.now}},
             "stars": {"s": {"starred": True, "updated_at": 400.0, "by": PHONE, "received": clock.now}}}
    text = json.dumps(older, separators=(",", ":")) + "\n"
    monkeypatch.setattr(sync_store, "MAX_TOTAL_BYTES", len(text.encode("utf-8")))
    store.path.write_text(text, encoding="utf-8")
    before = store.path.read_bytes()
    seen = store.snapshot()
    assert set(seen["drafts"]) == {"c", "keep"} and set(seen["stars"]) == {"s"}
    assert seen["drafts"]["c"]["by_name"] == ""
    assert store.sync(_body(IPAD))["revision"] == 3
    assert store.path.read_bytes() == before
    # A changed record does keep its device's name.
    monkeypatch.setattr(sync_store, "MAX_TOTAL_BYTES", 512 * 1024)
    changed = store.sync(_body(PHONE, drafts={"c": _draft("newer", 2000)}, device="Phone"))
    assert changed["drafts"]["c"]["by_name"] == "Phone"



def test_an_unreadable_file_is_not_read_as_an_empty_store(store, monkeypatch):
    store.sync(_body(PHONE, drafts={"c": _draft("x", 1)}))
    real = type(store.path).read_text

    def unreadable(path, *args, **kwargs):
        if path == store.path:
            raise PermissionError("busy")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(type(store.path), "read_text", unreadable)
    with pytest.raises(sync_store.ChatSyncError) as exc:
        store.snapshot()
    assert exc.value.code == "unavailable"


def test_a_change_and_a_rename_in_one_sync_share_a_revision(store, clock):
    store.sync(_body(PHONE, drafts={"a": _draft("same", 1000), "b": _draft("old", 1000)}, device="Old Phone"))
    seen = store.sync(_body(PHONE, drafts={"a": _draft("same", 1000), "b": _draft("new", 2000)},
                            device="New Phone"))
    assert seen["revision"] == 2
    assert seen["drafts"]["b"]["text"] == "new"
    assert {seen["drafts"][key]["by_name"] for key in ("a", "b")} == {"New Phone"}
    assert store.snapshot()["revision"] == 2
