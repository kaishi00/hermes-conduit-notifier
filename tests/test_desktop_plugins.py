"""Hermes Desktop plugins listed and read for Conduit for desktop
(GET /desktop-plugins, GET /desktop-plugins/source; notifier issue 1409)."""

import importlib.util
import os
import pathlib
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

_spec = importlib.util.spec_from_file_location("conduit_plugin_api_desktop_plugins", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)


@pytest.fixture
def home(monkeypatch, tmp_path):
    constants = types.ModuleType("hermes_constants")
    constants.get_default_hermes_root = lambda: tmp_path
    constants.get_hermes_home = lambda: tmp_path
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    return tmp_path


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _plugin(folder: pathlib.Path, text: str = "export default { id: 'x', register() {} }") -> pathlib.Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.js").write_text(text)
    return folder


def _names(client):
    return {row["name"]: row for row in client.get(f"{BASE}/desktop-plugins").json()["plugins"]}


def test_lists_standalone_plugins_and_copied_halves(home, client):
    _plugin(home / "desktop-plugins" / "radio")
    half = _plugin(home / "desktop-plugins" / "memory-wiki")
    (half / ".hermes-package.json").write_text("{}")
    (home / "desktop-plugins" / "empty").mkdir()
    (home / "desktop-plugins" / ".hidden").mkdir()
    rows = _names(client)
    assert set(rows) == {"radio", "memory-wiki"}
    assert rows["radio"]["package"] is None and rows["memory-wiki"]["package"] == "memory-wiki"
    assert rows["radio"]["bytes"] == len("export default { id: 'x', register() {} }")


def test_a_half_nobody_copied_is_read_from_its_package(home, client):
    _plugin(home / "plugins" / "wiki" / "desktop", "// default home")
    _plugin(home / "profiles" / "nahida" / "plugins" / "wiki" / "desktop", "// nahida")
    _plugin(home / "profiles" / "nahida" / "plugins" / "rooted", "// at the package root")
    (home / "plugins" / "agent-only").mkdir(parents=True)
    rows = _names(client)
    assert set(rows) == {"wiki", "rooted"} and rows["wiki"]["package"] == "wiki"
    source = client.get(f"{BASE}/desktop-plugins/source", params={"name": "wiki"})
    assert source.status_code == 200 and source.json()["text"] == "// default home", "the default home's wins"
    assert source.headers["cache-control"] == "no-store"
    assert client.get(f"{BASE}/desktop-plugins/source", params={"name": "rooted"}).json()["text"] == "// at the package root"


def test_the_copied_half_wins_over_the_package(home, client):
    _plugin(home / "desktop-plugins" / "wiki", "// copied")
    _plugin(home / "plugins" / "wiki" / "desktop", "// package")
    assert client.get(f"{BASE}/desktop-plugins/source", params={"name": "wiki"}).json()["text"] == "// copied"


def test_conduits_own_half_is_left_out(home, client):
    _plugin(home / "plugins" / "conduit_push" / "desktop")
    _plugin(home / "desktop-plugins" / "conduit_push")
    assert _names(client) == {}
    assert client.get(f"{BASE}/desktop-plugins/source", params={"name": "conduit_push"}).status_code == 404


def test_a_name_is_never_a_path(home, client):
    (home / ".env").write_text("SECRET=1")
    _plugin(home / "desktop-plugins" / "radio")
    for name in ("../radio", "radio/../radio", "/etc", "", ".", "..", "a" * 65, "ra dio"):
        assert client.get(f"{BASE}/desktop-plugins/source", params={"name": name}).status_code == 400, name
    assert client.get(f"{BASE}/desktop-plugins/source").status_code == 400
    assert client.get(f"{BASE}/desktop-plugins/source", params={"name": "nope"}).status_code == 404


@pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege on Windows")
def test_a_linked_folder_is_followed_and_a_linked_file_is_not(home, client):
    (home / ".env").write_text("SECRET=1")
    elsewhere = _plugin(home / "src" / "dev-plugin", "// in a checkout")
    (home / "desktop-plugins").mkdir()
    (home / "desktop-plugins" / "dev").symlink_to(elsewhere, target_is_directory=True)
    leak = home / "desktop-plugins" / "leak"
    leak.mkdir()
    (leak / "plugin.js").symlink_to(home / ".env")
    rows = _names(client)
    assert set(rows) == {"dev"}
    assert client.get(f"{BASE}/desktop-plugins/source", params={"name": "dev"}).json()["text"] == "// in a checkout"
    assert client.get(f"{BASE}/desktop-plugins/source", params={"name": "leak"}).status_code == 404


def test_a_file_past_16_mb_is_refused_whole(home, client, monkeypatch):
    monkeypatch.setattr(api.desktop_plugins, "SOURCE_MAX_BYTES", 10)
    _plugin(home / "desktop-plugins" / "big", "x" * 11)
    _plugin(home / "desktop-plugins" / "fits", "x" * 10)
    assert client.get(f"{BASE}/desktop-plugins/source", params={"name": "big"}).status_code == 413
    assert client.get(f"{BASE}/desktop-plugins/source", params={"name": "fits"}).json()["bytes"] == 10


def test_the_capability_is_listed():
    assert "desktop-plugins" in api.capabilities.ROUTE_CAPABILITIES


def test_an_unreadable_plugin_gives_its_place_to_the_next(home, client, monkeypatch):
    for name in ("a", "b", "c"):
        _plugin(home / "desktop-plugins" / name)
    monkeypatch.setattr(api.desktop_plugins, "MAX_PLUGINS", 2)
    real = os.stat

    def stat(path, *args, **kwargs):
        if str(path).endswith(os.path.join("a", "plugin.js")):
            raise OSError("gone")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(api.desktop_plugins.os, "stat", stat)
    assert set(_names(client)) == {"b", "c"}
