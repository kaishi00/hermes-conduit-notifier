"""A new chat's context before its first message (hermes-conduit's map entry
"Context ring before the first message"): `hermes prompt-size --json` read as
Hermes' breakdown categories, against Hermes' window for the model."""

import importlib.util
import json
import os
import pathlib
import subprocess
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


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_context_baseline",
                                                  ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()
baseline = api.context_baseline

PROMPT_SIZE = {
    "platform": "cli", "model": "m",
    "system_prompt": {"chars": 40000, "bytes": 40000},
    "skills_index": {"chars": 8000, "bytes": 8000},
    "memory": {"chars": 2000, "bytes": 2000},
    "user_profile": {"chars": 400, "bytes": 400},
    "tools": {"count": 30, "json_bytes": 60000},
    "sections": [["stable (identity/guidance/skills)", 25000, 25000], ["context (AGENTS.md/cwd files)", 4000, 4000],
                 ["volatile (memory/profile/timestamp)", 11000, 11000]],
}


def _model_metadata(windows):
    module = types.ModuleType("agent.model_metadata")
    module.get_model_context_length = lambda model, **kwargs: windows.append((model, kwargs)) or 200000
    return module


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path, raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_dashboard", None)
    runs, windows = [], []

    def run(argv, **kwargs):
        runs.append((argv, kwargs["env"]["HERMES_HOME"]))
        return subprocess.CompletedProcess(argv, 0, stdout="Loading…\n" + json.dumps(PROMPT_SIZE) + "\nDone.\n", stderr="")

    monkeypatch.setattr(baseline.subprocess, "run", run)
    config = types.ModuleType("hermes_cli.config")
    config.load_config = lambda: {"model": {"default": "m", "provider": "openrouter", "context_length": 0}}
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    monkeypatch.setitem(sys.modules, "agent.model_metadata", _model_metadata(windows))
    baseline._cache.clear()
    return types.SimpleNamespace(runs=runs, windows=windows, home=str(tmp_path))


def _get(query=""):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app).get(f"{BASE}/context/baseline{query}")


def test_the_prompt_is_read_as_hermes_breakdown_categories(host):
    body = _get().json()
    tokens = {c["id"]: c["tokens"] for c in body["categories"]}
    # The rules, skills index and memory come out of the system prompt, as Hermes counts them.
    assert tokens == {"system_prompt": 6400, "tool_definitions": 15000, "rules": 1000, "skills": 2000, "memory": 600}
    assert body["context_used"] == 25000 and body["estimated_total"] == 25000
    assert body["context_max"] == 200000 and body["context_percent"] == 12
    assert body["context_estimated"] is True and body["model"] == "m"
    assert host.runs[0][0][-3:] == ["hermes_cli.main", "prompt-size", "--json"] and host.runs[0][1] == host.home


def test_the_profiles_own_model_brings_its_configured_route(host):
    _get()
    assert host.windows[-1][0] == "m" and host.windows[-1][1]["provider"] == "openrouter"


def test_a_picked_model_gets_its_own_window_without_the_profiles_route(host):
    body = _get("?model=other&provider=anthropic").json()
    assert body["model"] == "other"
    assert host.windows[-1] == ("other", {"base_url": "", "provider": "anthropic", "config_context_length": None,
                                          "custom_providers": None})


def test_the_profiles_model_on_another_provider_leaves_the_profiles_route(host):
    _get("?model=m&provider=anthropic")
    assert host.windows[-1] == ("m", {"base_url": "", "provider": "anthropic", "config_context_length": None,
                                      "custom_providers": None})


def test_the_prompt_is_measured_once_for_a_while(host):
    _get()
    _get("?model=other")
    assert len(host.runs) == 1


def test_a_failed_measurement_says_so(host, monkeypatch):
    monkeypatch.setattr(baseline.subprocess, "run",
                        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom"))
    answer = _get()
    assert answer.status_code == 502 and answer.headers["cache-control"] == "no-store"
