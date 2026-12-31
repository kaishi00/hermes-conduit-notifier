"""The websocket test client drops only the cancel it asked for (conftest.py)."""

import asyncio
import concurrent.futures
import threading

import pytest
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from starlette.testclient import TestClient


def _client(route):
    return TestClient(Starlette(routes=[WebSocketRoute("/s", route)]))


def test_a_route_that_loses_the_clients_cancel_note_does_not_fail_the_test():
    ended = threading.Event()

    async def route(ws):
        await ws.accept()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            ended.set()
        raise asyncio.CancelledError()  # what a gather of cancelled tasks raises

    with _client(route).websocket_connect("/s"):
        pass
    assert ended.is_set()


def test_a_cancel_the_route_raises_by_itself_still_fails_the_test():
    async def route(ws):
        await ws.accept()
        await ws.receive_text()
        raise asyncio.CancelledError()

    with pytest.raises(concurrent.futures.CancelledError):
        with _client(route).websocket_connect("/s") as ws:
            ws.send_text("go")
            ws.portal.call(asyncio.sleep, 0.05)
