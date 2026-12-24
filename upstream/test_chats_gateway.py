"""Routes that read or drive a chat follow it to the gateway a standalone
dashboard relays its chats to (notifier#1394, core.follows_chats).

With ``dashboard.sessions`` unset (Hermes' default since its 2026-12-03
canary), ``hermes dashboard`` pipes /api/ws to its gateway, and the chats are
that process's. A chat made on the dashboard's socket has to be found by the
plugin's dashboard routes all the same: the turn surface records onto it, and
Desktop views answer from the process that holds it (the gateway's authority,
which says so). On a Hermes that keeps the chats in the dashboard, the same
chat is found there.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import uuid
from typing import Any, Dict

from conftest import TOKEN, once_the_gateway_is_up


def _relays(dashboard) -> bool:
    """Whether this Hermes relays the dashboard's chats: its relay exists and the home leaves
    dashboard.sessions unset (the conftest's homes do), which means "gateway" off Hermes Cloud."""
    try:
        from hermes_cli import web_server_session_relay  # noqa: F401
    except ImportError:
        return False
    return True


async def _chat(dashboard) -> tuple:
    """A chat made on the dashboard's own socket, and the socket keeping it open."""
    from websockets.asyncio.client import connect

    ws = await connect(f"ws://127.0.0.1:{dashboard.port}/api/ws?token={TOKEN}", open_timeout=30, max_size=None)
    key = str(uuid.uuid4())
    await ws.send(json.dumps({"jsonrpc": "2.0", "id": key, "method": "session.create",
                              "params": {"title": "Chats in the gateway"}}))
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), 120))
        if frame.get("id") == key:
            break
    assert "result" in frame, frame
    return ws, frame["result"]["session_id"]


def test_the_turn_surface_finds_a_chat_the_dashboard_relays(dashboard):
    async def script() -> Dict[str, Any]:
        ws, session_id = await once_the_gateway_is_up(lambda: _chat(dashboard))
        try:
            loop = asyncio.get_running_loop()
            digest = hashlib.sha256(b"from the iPhone").hexdigest()
            recorded = await loop.run_in_executor(None, lambda: dashboard.request(
                "POST", "turn-surface", body={"session_id": session_id, "text_sha256": digest, "surface": "iphone"}))
            discarded = await loop.run_in_executor(None, lambda: dashboard.request(
                "POST", "turn-surface/discard", body={"session_id": session_id, "text_sha256": digest}))
            views = await loop.run_in_executor(None, lambda: dashboard.get("sessions/desktop-views"))
            return {"recorded": recorded, "discarded": discarded, "views": views}
        finally:
            with contextlib.suppress(Exception):
                await ws.close()

    seen = asyncio.run(script())
    assert seen["recorded"] == (200, {"ok": True, "recorded": True}), seen
    assert seen["discarded"] == (200, {"ok": True, "discarded": True}), seen
    status, views = seen["views"]
    assert status == 200, views
    if _relays(dashboard):
        # Answered by the gateway's own process, where the chats are, not the dashboard's.
        assert views.get("reason") == "gateway-authority", views
