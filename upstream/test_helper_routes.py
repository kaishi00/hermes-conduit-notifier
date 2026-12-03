"""The compaction helper's last fallback reaches the chat's own endpoint, and
grok-4.7 takes a reasoning setting (helper_routes).

When every compaction helper fails, Hermes falls back to the chat's own model
(agent/auxiliary_client.py, ``_try_main_agent_model_fallback``). For a chat
on a custom endpoint it asks ``resolve_provider_client("custom", model)``
with no base URL and no runtime, so it lands on whatever provider has a key
(Gemini, asked for StepFun's model, on Eric's server, 2026-12-03). And
agent/model_metadata.py's list of Grok models that take ``reasoning.effort``
stops at grok-4.6.

The ``test_hermes_*`` tests ask Hermes alone: known failures until Hermes
fixes them, when the guards get another look. The last puts the guards on
the real modules.
"""

from __future__ import annotations

import importlib.util
import sys
from typing import Any

import pytest

from conftest import ROOT

ENDPOINT = "http://127.0.0.1:9/v1"
MODEL = "step-3.7-flash"


@pytest.fixture
def custom_chat(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A turn whose chat runs on a custom endpoint, as the gateway binds it,
    with no provider key in the environment for Hermes to guess with."""
    from agent import auxiliary_client

    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "GOOGLE_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    token = auxiliary_client.set_runtime_main("custom", MODEL, base_url=ENDPOINT, api_key="test-key")
    saved = dict(auxiliary_client._aux_unhealthy_until)
    auxiliary_client._aux_unhealthy_until.clear()
    yield auxiliary_client
    auxiliary_client._aux_unhealthy_until.clear()
    auxiliary_client._aux_unhealthy_until.update(saved)
    auxiliary_client._RUNTIME_MAIN_CONTEXT.reset(token)


def _fallback_endpoint(client: Any) -> str:
    found, _model, _label = client._try_main_agent_model_fallback("xai", task="compression", reason="timeout")
    return str(getattr(found, "base_url", "") or "") if found is not None else ""


def test_hermes_falls_back_to_the_chats_own_custom_endpoint(custom_chat: Any, known_failure: Any) -> None:
    reached = _fallback_endpoint(custom_chat)
    known_failure(reached.rstrip("/").startswith(ENDPOINT), "main fallback loses custom endpoint",
                  f"the fallback reached {reached or 'nothing'!r}, not the chat's {ENDPOINT}")


def test_hermes_lets_grok_47_take_a_reasoning_setting(known_failure: Any) -> None:
    from agent.model_metadata import grok_supports_reasoning_effort

    known_failure(grok_supports_reasoning_effort("grok-4.7"), "grok-4.7 has no effort dial",
                  "agent/model_metadata.py lists no grok-4.7 among the models that take reasoning.effort")


def test_the_guards_are_on_hermes(custom_chat: Any) -> None:
    from agent import model_metadata

    spec = importlib.util.spec_from_file_location("conduit_helper_routes", ROOT / "helper_routes.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    own_fallback = custom_chat._try_main_agent_model_fallback
    own_resolve = custom_chat.resolve_provider_client
    own_prefixes = model_metadata._GROK_EFFORT_CAPABLE_PREFIXES
    try:
        assert module.install()
        assert _fallback_endpoint(custom_chat).rstrip("/").startswith(ENDPOINT)
        assert model_metadata.grok_supports_reasoning_effort("grok-4.7")
    finally:
        module.uninstall()
    assert custom_chat._try_main_agent_model_fallback is own_fallback
    assert custom_chat.resolve_provider_client is own_resolve
    assert model_metadata._GROK_EFFORT_CAPABLE_PREFIXES == own_prefixes
