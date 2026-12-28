"""Read Bot Chats and group chats, kept on the host (bots_read_store, dashboard/api/bots_read.py)."""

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


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


reads = _load("conduit_push_bots_read_store_under_test", ROOT / "bots_read_store.py")
api = _load("conduit_plugin_api_bots_read", ROOT / "dashboard" / "plugin_api.py")


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture()
def store(tmp_path):
    return reads.BotsReadStore(tmp_path, clock=Clock())


def test_a_read_is_kept_at_the_hosts_time_by_the_bots_name(store):
    assert store.read() == {"bots": {}, "rooms": {}}
    answer = store.note({"bots": {"Atlas": 30}, "rooms": {"conduit-1": 12}})
    assert answer == {"bots": {"atlas": 999_970.0}, "rooms": {"conduit-1": 12}}
    assert store.read() == answer


def test_a_read_only_moves_forward(store):
    store.note({"bots": {"atlas": 0}, "rooms": {"r": 12}})
    store.clock.now += 10
    late = store.note({"bots": {"atlas": 500}, "rooms": {"r": 3}})
    assert late == {"bots": {"atlas": 1_000_000.0}, "rooms": {"r": 12}}
    assert store.note({"bots": {"atlas": 0}, "rooms": {"r": 13}}) == {"bots": {"atlas": 1_000_010.0}, "rooms": {"r": 13}}


def test_a_read_counts_back_from_when_its_request_came_in(store):
    # A reply posted while the request waited isn't read by it.
    assert store.note({"bots": {"atlas": 5}}, now=999_900.0)["bots"] == {"atlas": 999_895.0}


def test_one_bots_read_leaves_the_others(store):
    store.note({"bots": {"atlas": 0}})
    store.note({"rooms": {"r": 1}})
    assert store.note({"bots": {"nova": 5}}) == {"bots": {"atlas": 1_000_000.0, "nova": 999_995.0}, "rooms": {"r": 1}}


def test_the_ones_read_longest_ago_go_past_the_cap(store, monkeypatch):
    monkeypatch.setattr(reads, "MAX_ENTRIES", 2)
    for index in range(4):
        store.clock.now += 1
        # A quiet room read last outlives a busy one read long ago.
        store.note({"bots": {f"b{index}": 0}, "rooms": {f"r{index}": 100 - index}})
    assert set(store.read()["bots"]) == {"b2", "b3"} and set(store.read()["rooms"]) == {"r2", "r3"}


@pytest.mark.parametrize("body", [
    None, [], {"bots": ["atlas"]}, {"bots": {"atlas": -1}}, {"bots": {"atlas": "now"}}, {"bots": {"atlas": True}},
    {"bots": {"atlas": float("nan")}}, {"bots": {"": 1}}, {"bots": {"a\nb": 1}}, {"rooms": {"r": 1.5}},
    {"rooms": {"r": -1}}, {"rooms": {"r": 2 ** 60}}, {"rooms": {"x" * 201: 1}},
])
def test_a_bad_read_is_refused_and_changes_nothing(store, body):
    with pytest.raises(reads.BotsReadError):
        store.note(body)
    assert not store.path.exists()


def test_a_hand_edited_file_is_read_safely(store):
    store.path.write_text(json.dumps({"bots": {"a": 5, "b": "x", "c": float("inf")},
                                      "rooms": {"r": {"seq": 4, "at": 1}, "s": 9, "t": {"seq": "4", "at": 1}}}))
    assert store.read() == {"bots": {"a": 5}, "rooms": {"r": 4}}
    store.path.write_text("not json")
    assert store.read() == {"bots": {}, "rooms": {}}


def test_an_unreadable_file_is_not_overwritten(store, monkeypatch):
    store.note({"bots": {"atlas": 0}})
    saved = store.path.read_bytes()

    def unreadable(path, *args, **kwargs):
        raise PermissionError("busy")

    monkeypatch.setattr(type(store.path), "read_text", unreadable)
    with pytest.raises(OSError):
        store.note({"bots": {"nova": 0}})
    # Nor taken for a host where nothing was read.
    with pytest.raises(OSError):
        store.read()
    monkeypatch.undo()
    assert store.path.read_bytes() == saved


# --- Routes ----------------------------------------------------------------------------


@pytest.fixture()
def http(tmp_path, monkeypatch):
    # The dashboard runs on a bot's profile: the marks still go to the root.
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path / "profiles" / "atlas")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_default_hermes_root", lambda home=None: tmp_path,
                        raising=False)
    api.bots_read._bots_read_limiter._mints.clear()
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_a_read_on_one_device_is_read_on_another_whatever_its_profile(http, tmp_path):
    saved = http.post(f"{BASE}/bots/read", json={"bots": {"atlas": 0}, "rooms": {"r": 7}})
    assert saved.status_code == 200 and saved.headers["cache-control"] == "no-store"
    read = http.get(f"{BASE}/bots/read").json()
    assert read == saved.json() and read["ok"] is True and read["rooms"] == {"r": 7} and set(read["bots"]) == {"atlas"}
    assert (tmp_path / reads.FILE_NAME).is_file()


def test_marks_that_cant_be_read_are_said_to_be(http, monkeypatch):
    def unreadable(self):
        raise PermissionError("busy")

    monkeypatch.setattr(sys.modules[type(api.bots_read._store()[1]).__module__].BotsReadStore, "_load", unreadable)
    assert http.get(f"{BASE}/bots/read").status_code == 503
    assert http.post(f"{BASE}/bots/read", json={"rooms": {"r": 7}}).status_code == 503


def test_the_routes_refuse_a_bad_body_and_another_principals_ticket(http, monkeypatch):
    assert http.post(f"{BASE}/bots/read", json=[1]).status_code == 400
    assert http.post(f"{BASE}/bots/read", json={"rooms": {"r": "7"}}).status_code == 400
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "/somewhere")
    assert http.get(f"{BASE}/bots/read").status_code == 403
    assert http.post(f"{BASE}/bots/read", json={"rooms": {"r": 7}}).status_code == 403


def test_the_reads_are_a_capability():
    assert "bots-read" in api.capabilities.ROUTE_CAPABILITIES
