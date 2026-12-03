"""A bot's Tools switches show the toolsets its runtime gives it (api/bot_toolsets.py, desktop issue 1110)."""
import importlib.util
import os
import pathlib
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_bot_toolsets", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()
toolsets = api.bot_toolsets

CATALOG = [("web", "Web", "search"), ("terminal", "Terminal", "shell"), ("connections", "Connections", "connectors"),
           ("kanban", "Kanban", "boards"), ("stt", "Speech to text", "voice"), ("discord", "Discord", "bot")]
BUNDLE = {"web", "terminal", "connections"}


def _platform_tools(cfg, platform, include_default_mcp_servers=True):
    """Hermes' runtime, shortened: the saved list with ``hermes-cli`` expanded."""
    assert platform == "cli" and include_default_mcp_servers is False
    saved = (cfg.get("platform_toolsets") or {}).get("cli")
    names = set()
    for name in saved if isinstance(saved, list) else ["hermes-cli"]:
        names |= BUNDLE if name == "hermes-cli" else {name}
    return names


RUNTIME = (_platform_tools, lambda: CATALOG, lambda name, platform: name != "discord",
           lambda name: [f"{name}_a", f"{name}_b"], {"stt"})


def _hermes_rows(cfg):
    """v0.23.6's `_describe_toolsets`: on only when the saved list names it."""
    saved = (cfg.get("platform_toolsets") or {}).get("cli")
    pinned = set(saved) if isinstance(saved, list) else None
    on = pinned if pinned is not None else _platform_tools(cfg, "cli", include_default_mcp_servers=False)
    rows = [{"name": n, "label": l, "description": d, "tool_count": 2, "enabled": n in on}
            for n, l, d in CATALOG if n != "discord" and not (n == "kanban" and n not in on)]
    return rows, pinned


def _enabled(rows):
    return [row["name"] for row in rows if row["enabled"]]


def test_a_bundle_on_the_saved_list_shows_its_toolsets_on():
    cfg = {"platform_toolsets": {"cli": ["hermes-cli", "connections"]}}
    rows, pinned = _hermes_rows(cfg)
    assert _enabled(rows) == ["connections"]  # the report
    fixed = toolsets.corrected(rows, pinned, cfg, RUNTIME)
    assert _enabled(fixed) == ["web", "terminal", "connections"]
    # Counted once each, in Hermes' order, the rows otherwise Hermes'.
    assert [row["name"] for row in fixed] == ["web", "terminal", "connections", "stt"]
    assert fixed[0] == {**rows[0], "enabled": True}


def test_a_default_off_toolset_the_runtime_has_gets_its_row():
    cfg = {"platform_toolsets": {"cli": ["hermes", "kanban"]}}
    rows, pinned = _hermes_rows(cfg)
    fixed = toolsets.corrected(rows, pinned, cfg, RUNTIME)
    assert "kanban" in _enabled(fixed)


def test_a_hidden_default_off_toolset_on_at_runtime_is_added():
    cfg = {"platform_toolsets": {"cli": ["web"]}}
    rows = [{"name": "web", "label": "Web", "description": "search", "tool_count": 2, "enabled": True}]
    runtime = (lambda cfg, platform, include_default_mcp_servers=True: {"web", "kanban"},) + RUNTIME[1:]
    fixed = toolsets.corrected(rows, {"web"}, cfg, runtime)
    assert fixed[-1] == {"name": "kanban", "label": "Kanban", "description": "boards", "tool_count": 2, "enabled": True}


def test_without_a_saved_list_hermes_answer_stands():
    cfg = {}
    rows, pinned = _hermes_rows(cfg)
    assert toolsets.corrected(rows, pinned, cfg, RUNTIME) is rows


def test_config_only_and_unknown_rows_keep_hermes_answer():
    cfg = {"platform_toolsets": {"cli": ["web"]}}
    rows = [{"name": "stt", "enabled": True}, {"name": "newer", "enabled": False}, {"name": "web", "enabled": True}]
    fixed = toolsets.corrected(rows, {"web"}, cfg, RUNTIME)
    assert fixed == [{"name": "web", "enabled": True}, {"name": "stt", "enabled": True}, {"name": "newer", "enabled": False}]


@pytest.fixture
def server(monkeypatch):
    module = types.ModuleType("tui_gateway.server")
    module._describe_toolsets = _hermes_rows
    monkeypatch.setitem(sys.modules, "tui_gateway.server", module)
    monkeypatch.setattr(toolsets, "_runtime", lambda: RUNTIME)
    yield module
    toolsets.uninstall()


def test_the_wrapper_goes_on_the_server_once(server):
    assert toolsets.ensure_installed()
    wrapped = server._describe_toolsets
    assert toolsets.ensure_installed() and server._describe_toolsets is wrapped
    rows, pinned = server._describe_toolsets({"platform_toolsets": {"cli": ["hermes-cli", "connections"]}})
    assert _enabled(rows) == ["web", "terminal", "connections"] and pinned == {"hermes-cli", "connections"}
    toolsets.uninstall()
    assert server._describe_toolsets is _hermes_rows


def test_a_reload_is_wrapped_again(server):
    assert toolsets.ensure_installed()
    # A reload puts Hermes' own back: the next request wraps it again.
    server._describe_toolsets = _hermes_rows
    assert toolsets.ensure_installed()
    assert server._describe_toolsets is not _hermes_rows


def test_a_conduit_request_installs_it(server, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/conduit_push")
    TestClient(app).get("/api/plugins/conduit_push/link-status")
    assert getattr(server._describe_toolsets, toolsets._GUARD_FLAG, False)


def test_a_failure_keeps_hermes_answer(server, monkeypatch):
    def broken():
        raise ImportError("no tools_config")
    monkeypatch.setattr(toolsets, "_runtime", broken)
    assert toolsets.ensure_installed()
    cfg = {"platform_toolsets": {"cli": ["hermes-cli", "connections"]}}
    assert server._describe_toolsets(cfg) == _hermes_rows(cfg)


def test_no_server_no_wrapper(monkeypatch):
    monkeypatch.delitem(sys.modules, "tui_gateway.server", raising=False)
    assert toolsets.ensure_installed() is False
