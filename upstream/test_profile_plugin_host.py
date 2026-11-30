"""A second profile's plugin answers Conduit's first requests.

A gateway that serves several profiles runs each other profile's plugin in a
plugin host of its own, and the host loads the plugin's routes on the first
request it gets, on that request's thread (Hermes ``plugin_host_child.op_asgi``).
Conduit opens with several requests for a profile at once, and they all have
to be answered: before plugin 0.211.5 the loads threw each other's modules
out and the first requests after every gateway start came back 502.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from test_gateway_listener import SIBLING, listener  # noqa: F401

# What Conduit asks a profile for as it opens (the routes Eric's host logged as refused, 2026-11-29).
FIRST_REQUESTS = ("capabilities", "waiting", "chats/done", "notifications/muted-chats", "voice/tags", "capabilities")


def test_requests_arriving_together_for_a_second_profile_are_all_answered(listener):
    def ask(path: str) -> tuple:
        return (path, *listener.plugin_call(f"{path}?profile={SIBLING}", timeout=90))

    # First in this module, so the second profile's plugin host has loaded nothing yet.
    with ThreadPoolExecutor(len(FIRST_REQUESTS)) as pool:
        answers = list(pool.map(ask, FIRST_REQUESTS))
    refused = [(path, status, str(body)[:300]) for path, status, body in answers if status >= 500]
    assert not refused, refused
    # The second profile's plugin answered, not the launch profile's: its capabilities are a list.
    status, capabilities = listener.plugin_call(f"capabilities?profile={SIBLING}")
    assert status == 200 and isinstance(capabilities.get("capabilities"), list), (status, capabilities)
