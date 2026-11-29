"""The plugin catalog built once and kept (hermes-conduit #3545): the same answer as Hermes' catalog
route, slimmed to what the apps read, built again only when something it depends on changes."""

import importlib.util
import pathlib
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

_spec = importlib.util.spec_from_file_location("conduit_plugin_api_plugin_catalog", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    """Hermes' catalog functions over one installed plugin, counting builds."""
    plugins = tmp_path / "plugins"
    (plugins / "weather").mkdir(parents=True)
    live_cache = tmp_path / "plugin-catalog.json"
    live_cache.write_text("{}")
    state = types.SimpleNamespace(builds=0, enabled={"weather"}, plugins=plugins, live_cache=live_cache)

    catalog = types.ModuleType("hermes_cli.plugin_catalog")
    catalog._live_cache_path = lambda: live_cache
    plugins_cmd = types.ModuleType("hermes_cli.plugins_cmd")
    plugins_cmd._discover_all_plugins = lambda: [("weather", "1.0", "", "git", str(plugins / "weather"), "weather")]
    plugins_cmd._get_enabled_set = lambda: set(state.enabled)
    plugins_cmd._get_disabled_set = lambda: set()
    plugins_cmd_catalog = types.ModuleType("hermes_cli.plugins_cmd_catalog")

    def installed_catalog_state(installed):
        state.builds += 1
        return {
            "entries": [
                {"name": "weather", "title": "Weather", "description": "Forecasts", "tier": "verified",
                 "installed": "weather" in installed, "update_available": False, "maintainer": "nous",
                 "category": "", "repo": "https://github.com/x/weather", "sha": "abc", "sha_short": "abc",
                 "capability_summary": "weather (verified) " + "x" * 200, "runtime_status": "enabled",
                 "capabilities": {"provides_tools": ["forecast"], "provides_hooks": [], "summary": "long"},
                 "readme": "y" * 500},
                "not an entry",
            ],
            "removed": [{"name": "old", "repo": "r", "reason": "gone", "date": "2026-11-01"}],
            "generated_at": "2026-11-29T00:00:00Z",
        }

    plugins_cmd_catalog.installed_catalog_state = installed_catalog_state
    web_server_dashboard = types.ModuleType("hermes_cli.web_server_dashboard")
    web_server_dashboard._plugin_runtime_status = lambda aliases, enabled, disabled: (
        "enabled" if aliases & enabled else "disabled")
    package = types.ModuleType("hermes_cli")
    package.__path__ = []
    for name, module in (("hermes_cli", package), ("hermes_cli.plugin_catalog", catalog),
                         ("hermes_cli.plugins_cmd", plugins_cmd), ("hermes_cli.plugins_cmd_catalog", plugins_cmd_catalog),
                         ("hermes_cli.web_server_dashboard", web_server_dashboard)):
        monkeypatch.setitem(sys.modules, name, module)
    api.plugin_catalog.forget()
    yield state
    api.plugin_catalog.forget()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_the_catalog_keeps_only_what_the_apps_read(hermes, client):
    answer = client.get(f"{BASE}/plugin-catalog")
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    assert body["entries"] == [{
        "name": "weather", "title": "Weather", "description": "Forecasts", "tier": "verified", "installed": True, "update_available": False,
        "maintainer": "nous", "repo": "https://github.com/x/weather",
        "capabilities": {"provides_tools": ["forecast"]},
    }]
    assert body["removed"] == [{"name": "old", "repo": "r", "reason": "gone", "date": "2026-11-01"}]
    assert body["generated_at"] == "2026-11-29T00:00:00Z"


def test_the_catalog_is_built_once_until_what_it_reads_changes(hermes, client, monkeypatch):
    for _ in range(3):
        assert client.get(f"{BASE}/plugin-catalog").status_code == 200
    assert hermes.builds == 1, "kept between reads"

    hermes.enabled = set()  # a plugin switched off
    client.get(f"{BASE}/plugin-catalog")
    assert hermes.builds == 2

    (hermes.plugins / ".install-metadata.json").write_text("{}")  # an install or update
    client.get(f"{BASE}/plugin-catalog")
    assert hermes.builds == 3

    hermes.live_cache.write_text('{"entries": []}  ')  # Hermes downloaded the catalog again
    client.get(f"{BASE}/plugin-catalog")
    assert hermes.builds == 4

    clock = [api.plugin_catalog.time.monotonic()]
    monkeypatch.setattr(api.plugin_catalog.time, "monotonic", lambda: clock[0])
    client.get(f"{BASE}/plugin-catalog")
    assert hermes.builds == 4
    clock[0] += api.plugin_catalog.PLUGIN_CATALOG_TTL_S + 1
    client.get(f"{BASE}/plugin-catalog")
    assert hermes.builds == 5, "built again once it's old"


def test_a_hermes_without_the_functions_answers_501(monkeypatch, client):
    package = types.ModuleType("hermes_cli")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "hermes_cli", package)
    for name in ("hermes_cli.plugin_catalog", "hermes_cli.plugins_cmd", "hermes_cli.plugins_cmd_catalog",
                 "hermes_cli.web_server_dashboard"):
        monkeypatch.setitem(sys.modules, name, None)
    api.plugin_catalog.forget()
    answer = client.get(f"{BASE}/plugin-catalog")
    assert answer.status_code == 501
    assert answer.headers["cache-control"] == "no-store"


def test_a_failing_build_says_so(hermes, client, monkeypatch):
    def broken(installed):
        raise RuntimeError("boom")

    monkeypatch.setattr(sys.modules["hermes_cli.plugins_cmd_catalog"], "installed_catalog_state", broken)
    answer = client.get(f"{BASE}/plugin-catalog")
    assert answer.status_code == 500
    assert "Plugin catalog" in answer.json()["detail"]
