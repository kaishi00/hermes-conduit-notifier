"""The compaction helper's last fallback reaches the chat's own endpoint, and
grok-4.7 takes a reasoning setting (helper_routes)."""
import contextvars
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STEPFUN = "https://api.stepfun.ai/v1"


@pytest.fixture
def routes(monkeypatch):
    """helper_routes, loaded fresh, beside stand-ins for Hermes' auxiliary
    client and model metadata (upstream/test_helper_routes.py holds the real
    ones to it)."""
    client = types.ModuleType("agent.auxiliary_client")
    client._RUNTIME_MAIN_CONTEXT = contextvars.ContextVar("runtime", default=None)
    client.base_url = ""
    client._read_main_base_url = lambda: client.base_url
    asked = []

    def resolve_provider_client(provider, model=None, async_mode=False, raw_codex=False, explicit_base_url=None,
                                explicit_api_key=None, api_mode=None, main_runtime=None, **rest):
        asked.append({"provider": provider, "model": model, "explicit_base_url": explicit_base_url,
                      "main_runtime": main_runtime})
        return object(), model

    def _try_main_agent_model_fallback(failed_provider, task=None, reason="error", **rest):
        # Hermes looks the name up in its module, so a guard put there is the one called.
        client_, model = client.resolve_provider_client(provider="custom", model="step-3.7-flash")
        return client_, model, "main-agent(custom)"

    client.resolve_provider_client = resolve_provider_client
    client._try_main_agent_model_fallback = _try_main_agent_model_fallback
    metadata = types.ModuleType("agent.model_metadata")
    metadata._GROK_EFFORT_CAPABLE_PREFIXES = ("grok-3-mini", "grok-4.3", "grok-4.5", "grok-4.6")
    agent = types.ModuleType("agent")
    agent.auxiliary_client, agent.model_metadata = client, metadata
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.auxiliary_client", client)
    monkeypatch.setitem(sys.modules, "agent.model_metadata", metadata)
    monkeypatch.delitem(sys.modules, "conduit_push_helper_routes_grok", raising=False)
    spec = importlib.util.spec_from_file_location("conduit_push_helper_routes_test", ROOT / "helper_routes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.client, module.metadata, module.asked = client, metadata, asked
    yield module
    module.uninstall()


def test_the_main_model_fallback_reaches_the_chats_own_endpoint(routes):
    assert routes.install()
    runtime = {"provider": "custom", "model": "step-3.7-flash", "base_url": STEPFUN, "api_key": "k"}
    token = routes.client._RUNTIME_MAIN_CONTEXT.set(runtime)
    try:
        routes.client._try_main_agent_model_fallback("xai", task="compression")
    finally:
        routes.client._RUNTIME_MAIN_CONTEXT.reset(token)
    assert routes.asked[-1]["main_runtime"] is runtime


def test_with_no_runtime_it_takes_config_yamls_base_url(routes):
    assert routes.install()
    routes.client.base_url = STEPFUN
    routes.client._try_main_agent_model_fallback("xai", task="compression")
    assert routes.asked[-1]["explicit_base_url"] == STEPFUN
    # Nothing to go on: Hermes' own call, as it makes it.
    routes.client.base_url = ""
    routes.client._try_main_agent_model_fallback("xai", task="compression")
    assert routes.asked[-1]["explicit_base_url"] is None and routes.asked[-1]["main_runtime"] is None


def test_any_other_call_is_left_as_hermes_makes_it(routes):
    assert routes.install()
    routes.client.base_url = STEPFUN
    routes.client.resolve_provider_client("custom", model="step-3.7-flash")  # not the fallback
    routes.client.resolve_provider_client(provider="zai", model="glm-5.3-flash")
    assert [ask["explicit_base_url"] for ask in routes.asked] == [None, None]


def test_grok_47_takes_a_reasoning_setting_and_uninstall_puts_hermes_back(routes):
    own_fallback, own_resolve = routes.client._try_main_agent_model_fallback, routes.client.resolve_provider_client
    assert routes.install()
    assert "grok-4.7" in routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES
    assert routes.install()  # once per process
    assert routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES.count("grok-4.7") == 1
    routes.uninstall()
    assert "grok-4.7" not in routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES
    assert routes.client._try_main_agent_model_fallback is own_fallback
    assert routes.client.resolve_provider_client is own_resolve


def test_a_hermes_that_knows_grok_47_is_left_alone(routes):
    routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES += ("grok-4.7",)
    before = routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES
    routes.install()
    assert routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES == before


def test_a_route_that_cant_be_read_leaves_hermes_call_alone(routes):
    assert routes.install()

    def unreadable():
        raise OSError("config.yaml unreadable")

    routes.client._read_main_base_url = unreadable
    routes.client._try_main_agent_model_fallback("xai", task="compression")
    assert routes.asked[-1]["explicit_base_url"] is None and routes.asked[-1]["main_runtime"] is None


def test_grok_47_stays_until_the_last_load_that_wants_it_unloads(routes):
    """Each profile's load has its own module state: the first to unload
    doesn't take grok-4.7 away from the others."""
    spec = importlib.util.spec_from_file_location("conduit_push_helper_routes_test_b", ROOT / "helper_routes.py")
    other = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(other)
    own = routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES
    assert routes.install() and other.install()
    routes.uninstall()
    assert "grok-4.7" in routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES
    other.uninstall()
    assert routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES == own
    assert sys.modules[other.GROK_HOLDER].loads == set()


def test_grok_alone_counts_as_installed(routes, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent.auxiliary_client", None)  # no auxiliary client to route
    assert routes.install()
    assert "grok-4.7" in routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES


def test_a_record_of_another_shape_is_started_over(routes, monkeypatch):
    monkeypatch.setitem(sys.modules, routes.GROK_HOLDER, types.ModuleType(routes.GROK_HOLDER))
    assert routes.install()
    assert "grok-4.7" in routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES
    routes.uninstall()
    assert "grok-4.7" not in routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES


def test_an_older_loads_record_keeps_who_it_counted(routes, monkeypatch):
    """0.226.4's record has the loads and Hermes' list but no lock: a newer
    load joins it rather than wiping it."""
    own = routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES
    older = types.ModuleType(routes.GROK_HOLDER)
    older.loads, older.metadata, older.before = {12345}, routes.metadata, own
    routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES = own + ("grok-4.7",)
    monkeypatch.setitem(sys.modules, routes.GROK_HOLDER, older)
    assert routes.install()
    routes.uninstall()
    assert "grok-4.7" in routes.metadata._GROK_EFFORT_CAPABLE_PREFIXES  # the older load still wants it
    older.loads.discard(12345)
    assert older.before == own
