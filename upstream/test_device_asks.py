"""An ask waiting on the user's computer tells the phone (device_asks, notifier issue 1748).

Hermes asks the app on the user's computer before a ``device="user"`` tool call with ``device.authorize``, a
server request to that computer's socket alone, through ``gateway.user_device_bridge.SessionDeviceRoute.request``.
The plugin wraps that method. This drives Hermes' own ask (``tools.user_device.dispatch._authorize``) through a
real route with the wrapper on, the socket's answer held back past the notice delay, and checks the push names
the computer and what the bot asked to do, and that Hermes still gets the computer's answer.
"""

from __future__ import annotations

import importlib
import sys
import threading
import types
from typing import Any

from conftest import ROOT


def _asks() -> Any:
    if "conduit_push" not in sys.modules:
        package = types.ModuleType("conduit_push")
        package.__path__ = [str(ROOT)]
        sys.modules["conduit_push"] = package
    return importlib.import_module("conduit_push.device_asks")


def test_hermes_asks_the_computer_through_the_wrapped_route(monkeypatch: Any) -> None:
    from gateway import user_device_bridge as bridge
    from tools.user_device import dispatch

    asks = _asks()
    monkeypatch.setattr(asks, "NOTICE_AFTER_S", 0.05)
    monkeypatch.setattr(asks.live_activity.reporter, "waiting", lambda *args: None)
    monkeypatch.setattr(asks.live_activity.reporter, "_update", lambda *args, **kwargs: None)
    monkeypatch.setattr(asks.live_steps, "step", lambda *args, **kwargs: None)
    monkeypatch.setattr(asks.session_titles, "title", lambda key: "")
    monkeypatch.setattr(asks.session_titles, "bot_name", lambda: "")
    monkeypatch.setattr(asks.push_place, "place", lambda *args, **kwargs: "")

    held = threading.Event()
    asked: list[tuple[str, dict]] = []

    def answer_later(stream: Any, session_id: str, method: str, params: dict, **kwargs: Any) -> Any:
        asked.append((method, params))
        assert held.wait(5), "the push never came while the computer's card was open"
        return {"grant": "minted-by-the-app", "scope": "once"}, None

    monkeypatch.setattr(bridge, "ask_transport", answer_later)
    descriptor = {"device_id": "dev-12345678", "hostname": "Agriass-Air"}
    transport = types.SimpleNamespace(user_device=dict(descriptor), closed=False)
    # A local chat (Hermes refuses the user's computer to messaging chats); an authority that says so outright.
    authority = types.SimpleNamespace(profile_id="default", allows_unregistered_local_device=True,
                                      sessions={"sess-1": types.SimpleNamespace(event_stream=None)})
    route = bridge.SessionDeviceRoute(authority, "sess-1", descriptor, transport)

    pushed: list[dict] = []

    def push(event: dict) -> None:
        pushed.append(event)
        held.set()

    own = vars(bridge.SessionDeviceRoute)["request"]
    assert asks.install(push=push)
    try:
        grant, once = dispatch._authorize(route, "terminal", {"command": "ls ~/Desktop"}, "call-1")
    finally:
        asks.uninstall()
    assert vars(bridge.SessionDeviceRoute)["request"] is own
    assert (grant, once) == ("minted-by-the-app", True)
    assert [method for method, _ in asked] == ["device.authorize"]
    assert len(pushed) == 1 and pushed[0]["type"] == "input.needed"
    assert "Waiting for your Allow on Agriass-Air: Run a command: ls ~/Desktop" in repr(pushed[0])
