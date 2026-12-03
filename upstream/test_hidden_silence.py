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
another look. ``test_the_guard_is_on_hermes_rule`` puts the guard on and asks
the gateway's own check, the one that wrote the warning in the issue, with
``reply_expected`` passed by hand. The last test drives the real thing: a
chat on the gateway's session authority, with the plugin loaded, a hidden
``prompt.submit`` the fake model answers with ``[SILENT]``, and no warning row
after it, which pins that a client's hidden turn reaches the rule with
``reply_expected`` unset (notifier#1231).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from types import SimpleNamespace
from typing import Any

from conftest import ROOT
from test_gateway_listener import SILENT_ASK, _create, _FakeModel, _resume, _submit
from test_gateway_listener import listener  # noqa: F401 (the gateway, with the plugin, as a fixture)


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


def test_a_hidden_turn_answered_silent_on_the_gateway_writes_no_warning(listener: Any) -> None:  # noqa: F811
    from gateway.run_turn import _unexpected_silence_reply

    warning = _unexpected_silence_reply()
    ask = f"{SILENT_ASK}: a work update. Answer exactly [SILENT] if there's nothing to say."

    async def script(sock: Any) -> Any:
        sid = (await sock.result("session.create", _create()))["session_id"]
        # As Conduit sends a work update or a nudge: hidden, no reply_expected.
        await sock.result("prompt.submit", {**_submit(sid, ask), "display_kind": "hidden"})
        await sock.event(sid, "message.complete", timeout=120)
        full = await sock.result("session.resume", _resume(sid, omit_messages=False))
        events = [event for event in sock.events if event.get("session_id") == sid]
        return full["messages"], events

    before = len(_FakeModel.seen)
    messages, events = listener.run(script)
    # This turn asked the model (not another test's request in the shared log).
    assert any(SILENT_ASK in json.dumps(seen["messages"]) for seen in _FakeModel.seen[before:]), "the model was never asked"
    # And the turn ended on the bare marker: had the ask missed the fake
    # model's silent branch, it would answer "ok" and write no warning either.
    replies = [(m.get("text") or m.get("content") or "").strip() for m in messages if m.get("role") == "assistant"]
    assert "[SILENT]" in replies and all(reply in ("", "[SILENT]") for reply in replies), replies
    # The finished turn's text and the stored rows, as Conduit reads them.
    shown = json.dumps([messages, events], ensure_ascii=False)
    assert warning not in shown, [m for m in messages if m.get("role") == "assistant"]
