"""A hidden turn answered with only a silence marker stays silent on the
gateway (hidden_silence, hermes-conduit#3697).

A bot's work update and Conduit's predictive nudge are hidden turns that tell
the model to answer exactly [SILENT] when the user has nothing to hear.
Hermes' gateway lets a bare marker through only on its own internal turns
(gateway/response_filters.py, ``silence_allowed``), and ``hidden``, the one
kind a client may set, isn't one, so a Bot Chat on the gateway's session
authority showed "The model returned only a silence marker for a message that
needed a reply." in place of the silence.

``test_hermes_lets_a_hidden_turn_stay_silent`` asks Hermes' own rule, without
the plugin: a known failure until Hermes allows it, when the guard gets
another look. The other test puts the guard on and asks the gateway's own
check, the one that wrote the warning in the issue.
"""

from __future__ import annotations

import importlib.util
import sys
from types import SimpleNamespace
from typing import Any

from conftest import ROOT


def _decides(display_kind: Any, reply_expected: Any = None) -> bool:
    """What the gateway's check says for a healthy turn ending on a bare
    marker in a local chat that sets no allow_silence (the issue's case)."""
    from gateway.run_config_loaders import GatewayConfigLoadersMixin

    runner = SimpleNamespace(_room_allow_silence=lambda source: None, _silence_notice_suppressed=lambda source: False)
    source = SimpleNamespace(chat_type="dm", chat_id="bot-chat", platform=SimpleNamespace(value="local"))
    return GatewayConfigLoadersMixin._silence_allowed_for_source(
        runner, source, display_kind, reply_expected, {"completed": True})


def test_hermes_lets_a_hidden_turn_stay_silent(known_failure: Any) -> None:
    from gateway.response_filters import silence_allowed

    # Hermes' own internal turns may stay silent; a human's may not.
    assert silence_allowed("internal_notification") is True
    assert silence_allowed(None) is False
    allowed = silence_allowed("hidden")
    known_failure(allowed is True, "hidden turn's silence rejected", f"silence_allowed('hidden') returned {allowed!r}")


def test_the_guard_is_on_hermes_rule() -> None:
    from gateway import response_filters

    spec = importlib.util.spec_from_file_location("conduit_hidden_silence", ROOT / "hidden_silence.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    own = response_filters.silence_allowed
    try:
        assert module.install()
        assert _decides("hidden") is True
        # Every other turn is Hermes' to judge: a human's still gets the warning.
        assert _decides(None) is False
        assert _decides("hidden", True) is False
        assert _decides("internal_notification") is True
    finally:
        module.uninstall()
    assert response_filters.silence_allowed is own
