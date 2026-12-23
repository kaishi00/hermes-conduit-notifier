"""Interactive cards' state, kept on the host (card_state_store, dashboard/api/boards.py)."""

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


card_state_store = _load("conduit_push.card_state_store", ROOT / "card_state_store.py")
CardStateStore = card_state_store.CardStateStore
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_card_state", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)

STATE = [{"name": "servings", "number": 10}, {"name": "metric", "on": True}, {"name": "note", "text": "no salt"}]


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture()
def store(tmp_path):
    return CardStateStore(tmp_path, clock=Clock())


def _save(store, state=STATE, sessions=("s1",), key="bagels", title="Bagels"):
    return store.save({"sessions": list(sessions), "key": key, "title": title, "state": state})


def test_the_key_is_the_live_name_then_the_title():
    assert card_state_store.card_key({"live": "Bagels", "title": "Recipe"}) == "bagels"
    assert card_state_store.card_key({"title": "Recipe"}) == "recipe"
    assert card_state_store.card_key({}) == "card"


def test_a_state_is_kept_for_every_id_of_the_chat_and_the_newest_wins(store):
    assert _save(store, sessions=("s1", "runtime-1")) == {"bagels": STATE}
    assert store.states(["runtime-1"]) == {"bagels": STATE}
    store.clock.now += 5
    later = [{"name": "servings", "number": 2}]
    _save(store, later, sessions=("runtime-1",))
    assert store.states(["s1", "runtime-1"]) == {"bagels": later}
    assert store.states(["other"]) == {}


def test_hermes_hears_a_change_once(store):
    _save(store, sessions=("s1", "r1"))
    note = store.note("s1")
    assert note == '[Conduit: the user changed the card "Bagels" in this chat. Now: servings 10; metric on; ' \
                   'note "no salt".]'
    assert store.note("s1") is None and store.note("r1") is None, "heard under one id, heard under all"
    _save(store, sessions=("s1", "r1"))
    assert store.note("s1") is None, "the same state again is no news"
    _save(store, [{"name": "servings", "number": 3}], sessions=("s1",))
    assert "servings 3" in store.note("s1")


def test_typed_text_keeps_its_spaces_and_line_breaks_and_the_note_stays_one_line(store):
    _save(store, [{"name": "note", "text": "Buy milk \r\n\u200b\tand "}, {"name": "list", "texts": ["a \nb"]}])
    assert store.states(["s1"]) == {"bagels": [{"name": "note", "text": "Buy milk \n and "},
                                               {"name": "list", "texts": ["a \nb"]}]}
    assert "\n" not in store.note("s1")


def test_a_note_line_past_its_cap_is_cut_to_it(store):
    _save(store, [{"name": f"v{index}", "text": "x" * 500} for index in range(card_state_store.MAX_STATE)])
    note = store.note("s1")
    assert len(note) == card_state_store.MAX_NOTE_CHARS and note.endswith(" …]")


def test_an_unreadable_file_answers_try_again(route_home, monkeypatch):
    module = api.core._plugin_package_module("card_state_store")  # the copy the dashboard loads
    monkeypatch.setattr(module.CardStateStore, "_load", lambda self: (_ for _ in ()).throw(PermissionError("denied")))
    read = _http().get(f"{BASE}/boards/card-state", params={"session": "s1"})
    assert read.status_code == 503 and "can't be read" in read.json()["detail"]


def test_a_long_value_is_cut_in_what_hermes_hears(store):
    _save(store, [{"name": "words", "texts": ["x" * 200] * 50}])
    note = store.note("s1")
    assert len(note) <= card_state_store.MAX_NOTE_CHARS and "…" in note


@pytest.mark.parametrize("state", [
    "servings", [{"name": "1bad", "number": 1}], [{"name": "n"}], [{"name": "n", "number": 1, "text": "x"}],
    [{"name": "n", "number": "1"}], [{"name": "n", "on": 1}], [{"name": "n", "numbers": [1, "2"]}],
    [{"name": "n", "number": float("inf")}],
])
def test_a_state_of_the_wrong_shape_is_refused(store, state):
    with pytest.raises(card_state_store.CardStateError):
        _save(store, state)


def test_values_are_held_to_what_a_card_can_hold(store):
    saved = _save(store, [{"name": "t", "text": "y" * 900}, {"name": "list", "numbers": list(range(500))},
                          {"name": "t", "text": "dup"}])["bagels"]
    assert len(saved[0]["text"]) == card_state_store.MAX_TEXT
    assert len(saved[1]["numbers"]) == card_state_store.MAX_NUMBERS
    assert len(saved) == 2, "a repeated name keeps the first"


def test_an_old_card_is_forgotten(store):
    _save(store)
    store.clock.now += card_state_store.KEEP_S
    assert store.states(["s1"]) == {}


def test_a_forgotten_card_leaves_the_file_at_the_next_change(store):
    _save(store, key="old")
    store.clock.now += card_state_store.KEEP_S
    assert store.note("s1") is None
    assert json.loads(store.path.read_text(encoding="utf-8"))["cards"] == []


def test_the_largest_state_a_card_holds_saves_and_the_file_stays_bounded(store, monkeypatch):
    biggest = [{"name": f"v{index}", "texts": ["é" * 200] * 100} for index in range(card_state_store.MAX_STATE)]
    body = {"sessions": ["s1"], "key": "big", "title": "Big", "state": biggest}
    assert len(json.dumps(body).encode()) <= api.boards.CARD_STATE_MAX_BODY_BYTES
    monkeypatch.setattr(card_state_store, "MAX_FILE_CHARS", 5 * len(json.dumps(biggest, ensure_ascii=False)) // 2)
    for key in ("a", "b", "c"):
        store.clock.now += 1
        store.save({**body, "key": key})
    assert sorted(store.states(["s1"])) == ["b", "c"], "the oldest goes past the cap"


def test_a_turn_with_no_saved_card_writes_nothing(tmp_path):
    assert CardStateStore(tmp_path).note("s1") is None
    assert list(tmp_path.iterdir()) == []


def test_the_file_survives_a_broken_copy(store):
    store.path.write_text("{not json", encoding="utf-8")
    assert store.states(["s1"]) == {}
    _save(store)
    assert json.loads(store.path.read_text(encoding="utf-8"))["cards"][0]["key"] == "bagels"


# --- Route ---------------------------------------------------------------------


@pytest.fixture()
def route_home(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    api.boards._card_state_limiter._mints.clear()
    return tmp_path


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_the_routes_save_and_read_a_card(route_home):
    http = _http()
    body = {"sessions": ["s1", "r1"], "key": "bagels", "title": "Bagels", "state": STATE}
    response = http.post(f"{BASE}/boards/card-state?profile=work", json=body)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"states": {"bagels": STATE}}
    read = http.get(f"{BASE}/boards/card-state", params=[("session", "r1"), ("session", "x")])
    assert read.status_code == 200 and read.json() == {"states": {"bagels": STATE}}
    assert CardStateStore(route_home).note("s1").startswith('[Conduit: the user changed the card "Bagels"')


def test_the_routes_refuse_bad_requests(route_home):
    http = _http()
    assert http.get(f"{BASE}/boards/card-state").status_code == 400
    assert http.post(f"{BASE}/boards/card-state", json={"key": "k"}).status_code == 400
    assert http.post(f"{BASE}/boards/card-state", json=[1]).status_code == 400
    assert http.post(f"{BASE}/boards/card-state",
                     json={"sessions": ["s1"], "key": "k", "state": [{"name": "n", "number": "x"}]}).status_code == 400


def test_card_state_is_a_capability():
    assert "card-state" in api.capabilities.ROUTE_CAPABILITIES
