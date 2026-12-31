"""Pulse's chat stays small on a real Hermes, with no compaction by a model (pulse_transcript).

Pulse's turns all go into one chat, and Hermes sends a chat's whole
transcript with each. When Hermes couldn't compact it, the chat grew until
no turn got through (notifier issue 2170: 188k tokens). Before a turn goes,
Pulse archives its older ones through Hermes' own store.

The test runs Pulse on its own dashboard with a fake model whose replies are
long, in a chat a client holds open, as Conduit does: one turn of the user's,
then delivery checks (the turn Pulse sends with nothing else in it) until
they take far more room than Pulse leaves them. What the model is sent has to
stay small and keep the user's words, and the chat has to stay the same one.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

import pytest

from conftest import COPY_IGNORE, PLUGIN, ROOT, TOKEN, _free_port, _hermes_bin, once_the_gateway_is_up, own_host
from test_bot_work import _fake_llm, _text_of, _write_profile

WAIT_S = 120
CHECKS = 10
CHECK = "Pulse delivery check"
REPLY = "PULSE-REPLY " + "the quick brown fox jumps over the lazy dog. " * 270  # 12,000 characters
SAID = "USER-SAID: leave work out on Sundays."


def _sent_bytes(body: Dict[str, Any]) -> int:
    """What of the chat a request carries: every message but the system prompt."""
    return sum(len(_text_of(m).encode()) for m in body.get("messages") or [] if m.get("role") != "system")


def _query(path: Path, sql: str, *params: Any) -> List[Any]:
    con = sqlite3.connect(path, timeout=10)
    try:
        with con:
            return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _setting(home: Path, key: str, value: Any) -> None:
    _query(home / "conduit-pulse.db", "INSERT INTO settings(key, value_json) VALUES(?, ?) "
           "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", key, json.dumps(value))


def _request(port: int, path: str, method: str = "GET", body: Any = None) -> int:
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Hermes-Session-Token": TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.status


async def _talk(port: int, home: Path) -> str:
    from websockets.asyncio.client import connect

    async with connect(f"ws://127.0.0.1:{port}/api/ws?token={TOKEN}", open_timeout=30, max_size=None) as ws:
        async def call(key: str, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": key, "method": method, "params": params}))
            while True:
                frame = json.loads(await asyncio.wait_for(ws.recv(), WAIT_S))
                if frame.get("id") == key:
                    assert "error" not in frame, frame
                    return frame.get("result") or {}

        created = await call("create", "session.create", {"cols": 96, "source": "desktop", "title": "Pulse"})
        await call("say", "prompt.submit", {"session_id": created["session_id"], "text": SAID})
        while True:
            frame = json.loads(await asyncio.wait_for(ws.recv(), WAIT_S))
            if frame.get("method") == "event" and (frame.get("params") or {}).get("type") == "message.complete":
                break
        chat = created.get("stored_session_id") or created["session_id"]

        async def drain() -> None:
            with contextlib.suppress(Exception):
                while True:
                    await ws.recv()

        reader = asyncio.create_task(drain())  # the client keeps the chat open all along
        try:
            await asyncio.to_thread(_request, port, f"/api/plugins/{PLUGIN}/pulse", "PUT", {"enabled": True})
            _setting(home, "home_session_key", chat)
            for n in range(1, CHECKS + 1):
                _setting(home, "probe_requested", True)
                deadline = time.monotonic() + WAIT_S
                while True:
                    states = [row[0] for row in _query(home / "conduit-pulse.db",
                                                       "SELECT state FROM attempts WHERE kind='probe'")]
                    if len(states) >= n and all(state == "delivered" for state in states):
                        break
                    assert time.monotonic() < deadline, f"check {n} never landed: {states}"
                    await asyncio.sleep(0.2)
        finally:
            reader.cancel()
        return chat


@pytest.fixture(scope="module")
def ran(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Any]:
    fake = _fake_llm()
    tmp = tmp_path_factory.mktemp("pulse-chat")
    home = tmp / "home"
    home.mkdir()
    env = {**os.environ, "HERMES_HOME": str(home), "HERMES_DASHBOARD_SESSION_TOKEN": TOKEN, "NO_COLOR": "1",
           **own_host(home)}
    plugin = home / "plugins" / PLUGIN
    shutil.copytree(ROOT, plugin, ignore=COPY_IGNORE)
    # Pulse looks every 30 s; the test hasn't the time.
    source = (plugin / "pulse.py").read_text()
    assert "\nTICK_S = 30.0\n" in source
    (plugin / "pulse.py").write_text(source.replace("\nTICK_S = 30.0\n", "\nTICK_S = 1.0\n"))
    checks: List[Dict[str, Any]] = []

    def respond(record: Dict[str, Any]) -> Any:
        messages = record["body"].get("messages") or []
        last_user = next((_text_of(m) for m in reversed(messages) if m.get("role") == "user"), "")
        if CHECK in last_user and record["body"].get("tools"):
            checks.append(record["body"])
            return fake.Text(REPLY)
        return fake.Text("OK")

    server = fake.FakeLLMServer(respond, default_text="default")
    server.start()
    _write_profile(home, server.base_url, "launch", "")
    port = _free_port()
    log_path = tmp / "dashboard.log"
    with log_path.open("w") as log:
        proc = subprocess.Popen([_hermes_bin(), "dashboard", "--no-open", "--skip-build", "--port", str(port)],
                                env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 150
            while True:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"the dashboard did not start:\n{log_path.read_text()[-4000:]}")
                with contextlib.suppress(OSError):
                    if _request(port, "/api/health") == 200:
                        break
                time.sleep(0.5)
            chat = asyncio.run(once_the_gateway_is_up(lambda: _talk(port, home)))
            rows = _query(home / "state.db", "SELECT session_id, role, content, active FROM messages ORDER BY id")
            return {"checks": checks, "chat": chat, "rows": rows}
        finally:
            if os.environ.get("UPSTREAM_CONTRACT_LOG"):
                print(log_path.read_text()[-8000:])
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(20)
            with contextlib.suppress(OSError, ValueError, TypeError):
                os.kill(int(json.loads((home / "gateway.lock").read_text())["pid"]), signal.SIGTERM)
            server.stop()


def test_what_the_model_is_sent_stays_small(ran: Dict[str, Any]) -> None:
    sizes = [_sent_bytes(body) for body in ran["checks"]]
    assert len(sizes) >= CHECKS, sizes  # Pulse may add a check of its own
    # Pulse's MAX_BYTES, a reply over it at most, and the little the user and the note say.
    assert max(sizes) < 60_000 + 2 * len(REPLY), sizes
    assert any(after < before for before, after in zip(sizes, sizes[1:])), sizes  # it grew, then went down
    last = [_text_of(m) for m in ran["checks"][-1]["messages"]]
    assert any(SAID in text for text in last)
    assert sum("Pulse set its earlier messages" in text for text in last) == 1
    assert last[-1].count(CHECK) == 1


def test_nothing_is_lost_and_the_chat_is_the_same_one(ran: Dict[str, Any]) -> None:
    replies = [row for row in ran["rows"] if row[1] == "assistant" and (row[2] or "").startswith("PULSE-REPLY")]
    assert {row[0] for row in replies} == {ran["chat"]}
    assert len(replies) >= CHECKS and any(not row[3] for row in replies)
