"""Conduit Studio's film routes: the computer keeps each film's copy on the
host, the phone reads it and adds to its inbox, and the long poll wakes the
computer for what the phone did."""

import importlib.util
import os
import pathlib
import sys
import threading
import time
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

_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_studio_films", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)

PC = "asuka-computer-1"
MAC = "agriass-air-01"
FILM = "a1b2c3d4e5"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.delattr(sys.modules["hermes_constants"], "get_default_hermes_root", raising=False)
    folder = tmp_path / "profiles" / "nahida"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture()
def client(home, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: home)
    monkeypatch.setattr(api.studio, "_studio_limiter", api.core._MintLimiter(1000, 60))
    monkeypatch.setattr(api.workspace, "_managed_boundary", lambda: None)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    http = TestClient(app)
    module = api.studio._studio_store_class()
    http.films = module.FilmStore(home)
    http.films.studio.note_computer(PC, "Asuka", "windows")
    return http


def put_film(client, computer=PC, **view):
    return client.put(f"{BASE}/studio/films/{FILM}", params={"computer": computer},
                      json={"title": "Anime", "view": {"id": FILM, **view}})


def test_the_computer_keeps_a_film_and_the_phone_reads_it(client):
    response = put_film(client, plan={"shots": [1]})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    listed = client.get(f"{BASE}/studio/films").json()["films"]
    assert [(item["id"], item["title"], item["computer_name"], item["online"]) for item in listed] == \
        [(FILM, "Anime", "Asuka", True)]
    film = client.get(f"{BASE}/studio/films/{FILM}").json()["film"]
    assert film["view"]["plan"] == {"shots": [1]} and film["inbox"] == [] and film["previews"] == {}
    assert client.get(f"{BASE}/studio/films/f6e5d4c3b2").status_code == 404


def test_a_second_computer_cant_take_a_film(client):
    client.films.studio.note_computer(MAC, "Mac", "mac")
    put_film(client)
    assert put_film(client, computer=MAC).status_code == 409
    assert client.get(f"{BASE}/studio/films/{FILM}/inbox", params={"computer": MAC}).status_code == 409


def test_a_preview_goes_up_whole_and_plays_in_ranges(client):
    put_film(client)
    body = bytes(range(256)) * 4
    response = client.put(f"{BASE}/studio/films/{FILM}/preview",
                          params={"computer": PC, "f": "renders/working.mp4", "mime": "video/mp4"}, content=body)
    assert response.status_code == 200 and response.json()["preview"]["bytes"] == len(body)
    listed = client.get(f"{BASE}/studio/films/{FILM}/previews", params={"computer": PC}).json()["previews"]
    assert list(listed) == ["renders/working.mp4"]
    whole = client.get(f"{BASE}/studio/films/{FILM}/preview", params={"f": "renders/working.mp4"})
    assert whole.status_code == 200 and whole.content == body and whole.headers["content-type"] == "video/mp4"
    part = client.get(f"{BASE}/studio/films/{FILM}/preview", params={"f": "renders/working.mp4"},
                      headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == body[10:20]
    assert client.get(f"{BASE}/studio/films/{FILM}/preview", params={"f": "../film.json"}).status_code == 400
    dropped = client.delete(f"{BASE}/studio/films/{FILM}/preview", params={"computer": PC, "f": "renders/working.mp4"})
    assert dropped.json()["dropped"] is True
    assert client.get(f"{BASE}/studio/films/{FILM}/preview", params={"f": "renders/working.mp4"}).status_code == 404


def test_a_preview_too_large_leaves_nothing(client, monkeypatch):
    put_film(client)
    module = api.studio._studio_store_class()
    monkeypatch.setattr(module, "MAX_PREVIEW_BYTES", 4)
    response = client.put(f"{BASE}/studio/films/{FILM}/preview", params={"computer": PC, "f": "cut.mp4"},
                          content=b"12345")
    assert response.status_code == 413
    assert client.films.previews(FILM) == {}
    for name in ("previews", "incoming"):
        folder = client.films.root / FILM / name
        assert not folder.exists() or not list(folder.iterdir())


def test_the_phones_acts_wait_for_the_computer_which_settles_each_once(client):
    put_film(client)
    act = {"op": "change", "where": "cut", "cut": "working", "frame": 48, "text": "Hold the look"}
    added = client.post(f"{BASE}/studio/films/{FILM}/act", json={"act": act, "seen": 12.5})
    assert added.status_code == 200
    entry = added.json()["entry"]
    assert entry["act"] == act and entry["seen"] == 12.5
    assert client.post(f"{BASE}/studio/films/{FILM}/act", json={"act": {"op": "export-cut"}}).status_code == 400
    waiting = client.get(f"{BASE}/studio/films/{FILM}/inbox", params={"computer": PC}).json()["entries"]
    assert [item["id"] for item in waiting] == [entry["id"]]
    settle = lambda body: client.post(f"{BASE}/studio/films/{FILM}/inbox/{entry['id']}", params={"computer": PC},
                                      json=body)
    assert settle({"ok": "yes"}).status_code == 400
    assert settle({"ok": True}).json()["settled"] is True
    assert settle({"ok": False, "why": "again"}).json()["settled"] is False
    film = client.get(f"{BASE}/studio/films/{FILM}").json()["film"]
    assert film["inbox"][0]["state"] == "applied"


def test_a_phone_file_reaches_the_computer_and_can_be_taken_back(client):
    put_film(client)
    added = client.post(f"{BASE}/studio/films/{FILM}/upload", params={"name": "IMG_0042.mov", "need": "need-0001"},
                        content=b"clip")
    entry = added.json()["entry"]
    assert entry["act"] == {"op": "add-own", "name": "IMG_0042.mov", "bytes": 4, "need": "need-0001"}
    got = client.get(f"{BASE}/studio/films/{FILM}/upload/{entry['id']}", params={"computer": PC})
    assert got.status_code == 200 and got.content == b"clip"
    assert client.delete(f"{BASE}/studio/films/{FILM}/inbox/{entry['id']}").json()["withdrawn"] is True
    assert client.get(f"{BASE}/studio/films/{FILM}/upload/{entry['id']}", params={"computer": PC}).status_code == 404
    assert client.post(f"{BASE}/studio/films/f6e5d4c3b2/upload", params={"name": "a.png"},
                       content=b"x").status_code == 404


def test_next_names_films_with_something_waiting(client):
    put_film(client)
    first = client.get(f"{BASE}/studio/next", params={"computer": PC, "wait": 0}).json()
    assert first["requests"] == [] and first["films"] == []
    client.post(f"{BASE}/studio/films/{FILM}/act", json={"act": {"op": "approve-cut"}})
    assert client.get(f"{BASE}/studio/next", params={"computer": PC, "wait": 0}).json()["films"] == [FILM]


def test_next_wakes_when_the_phone_acts(client):
    put_film(client)
    timer = threading.Timer(0.3, lambda: client.films.add_entry(FILM, {"op": "approve-cut"}))
    timer.start()
    started = time.monotonic()
    found = client.get(f"{BASE}/studio/next", params={"computer": PC, "wait": 5}).json()
    assert found["films"] == [FILM] and time.monotonic() - started < 3


def test_forgetting_a_film_drops_its_copy(client):
    put_film(client)
    assert client.delete(f"{BASE}/studio/films/{FILM}", params={"computer": PC}).json()["forgot"] is True
    assert client.get(f"{BASE}/studio/films").json()["films"] == []


@pytest.mark.parametrize("boundary", ["/srv/files", "unknown"])
def test_a_hosted_hermes_keeps_no_film(client, monkeypatch, boundary):
    def managed():
        if boundary == "unknown":
            raise api.workspace._BoundaryUnknown()
        return boundary

    monkeypatch.setattr(api.workspace, "_managed_boundary", managed)
    assert put_film(client).status_code == 403
    assert client.get(f"{BASE}/studio/films").status_code == 403
    assert client.post(f"{BASE}/studio/films/{FILM}/act", json={"act": {"op": "approve-cut"}}).status_code == 403


def test_a_ticket_for_one_profile_is_refused(client, monkeypatch):
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "/home/x/.hermes/profiles/nahida")
    assert client.get(f"{BASE}/studio/films").status_code == 403
    assert put_film(client).status_code == 403


def test_a_host_films_file_plays_in_ranges_on_the_phone(client, monkeypatch, tmp_path):
    """The phone streams a clip of a film on the host from the file itself when
    no preview is kept yet (Eric 2026-12-16: videos stream everywhere)."""
    import json as _json
    root = tmp_path / "engine"
    data = root / "films" / "Duel" / ".conduit-studio"
    (data / "shelf").mkdir(parents=True)
    body = bytes(range(256)) * 4
    (data / "shelf" / "take.mp4").write_bytes(body)
    (root / "registry.json").write_text(_json.dumps([{"id": FILM, "folder": str(root / "films" / "Duel")}]))
    monkeypatch.setattr(api.studio_engine, "studio_root", lambda: root)
    probe = client.get(f"{BASE}/studio/films/{FILM}/file", params={"f": "shelf/take.mp4"}, headers={"Range": "bytes=0-1"})
    assert probe.status_code == 206 and probe.content == body[:2]
    assert probe.headers["content-range"] == f"bytes 0-1/{len(body)}" and probe.headers["content-type"] == "video/mp4"
    part = client.get(f"{BASE}/studio/films/{FILM}/file", params={"f": "shelf/take.mp4"}, headers={"Range": "bytes=512-"})
    assert part.status_code == 206 and part.content == body[512:]
    assert client.get(f"{BASE}/studio/films/{FILM}/file", params={"f": "shelf/none.mp4"}).status_code == 404
