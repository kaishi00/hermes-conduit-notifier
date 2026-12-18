"""A guest's turn through Hermes' API server (guest_turns.py; guest access, stage 1).

The guest lane makes a session with ``POST /api/sessions`` and runs each turn
through ``POST /api/sessions/{id}/chat/stream``, reading its server-sent
events: ``assistant.delta`` frames, then ``done``. This starts a gateway with
the API server on and a fake model, and runs a turn the way the lane does,
from where room_setup finds the API server and the profile's key.

The turn runs in a child with the gateway's Hermes home, since Hermes reads
its home from the environment as its modules load.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from conftest import READY_TIMEOUT_S, ROOT, _free_port, _hermes_bin, own_host

WORDS = ["Sunny ", "and ", "warm."]

CHILD = r"""
import importlib.util, json, sys, types
from pathlib import Path

root, home, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
package = types.ModuleType("conduit_push")
package.__path__ = [str(root)]
sys.modules["conduit_push"] = package
for name in ("room_identity", "room_choices", "room_envelope", "guest_protocol", "room_setup", "guest_turns"):
    spec = importlib.util.spec_from_file_location(f"conduit_push.{name}", root / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
turns = sys.modules["conduit_push.guest_turns"]

url, key = turns.api_endpoint(home, "default")
if mode == "refused":
    key = "x" * 64
try:
    chat = turns.create_chat(url, key, guest_id="g-ayaka")
except turns.GuestTurnError as exc:
    print(json.dumps({"create_error": exc.code}))
    raise SystemExit(0)
items = []
result = turns.run_turn(url, key, chat, "What's the weather?", on_item=items.append,
                        author={"id": "guest:g-ayaka", "name": "Ayaka", "is_bot": False})
refused = turns.run_turn(url, "x" * 64, chat, "again", on_item=items.append,
                         author={"id": "guest:g-ayaka", "name": "Ayaka", "is_bot": False})
turns.delete_chat(url, key, chat)
gone = turns.run_turn(url, key, chat, "after", on_item=items.append,
                      author={"id": "guest:g-ayaka", "name": "Ayaka", "is_bot": False})
print(json.dumps({"url": url, "chat": chat, "items": items, "text": result.text, "failed": result.failed,
                  "usage": result.usage, "first_delta": result.first_delta_at is not None,
                  "refused": refused.failed, "gone": gone.failed}))
"""


class _Model(BaseHTTPRequestHandler):
    """An OpenAI-compatible model that streams WORDS."""

    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        raw = json.dumps({"data": [{"id": "fake-model", "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")

        def chunk(delta: dict, finish: Any = None, usage: Any = None) -> bytes:
            body = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "fake-model",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if usage:
                body["usage"] = usage
            return f"data: {json.dumps(body)}\n\n".encode()

        usage = {"prompt_tokens": 7, "completion_tokens": len(WORDS), "total_tokens": 7 + len(WORDS)}
        if not request.get("stream"):
            raw = json.dumps({"id": "x", "object": "chat.completion", "created": 0, "model": "fake-model",
                              "choices": [{"index": 0, "finish_reason": "stop",
                                           "message": {"role": "assistant", "content": "".join(WORDS)}}],
                              "usage": usage}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for word in WORDS:
                self.wfile.write(chunk({"content": word}))
                self.wfile.flush()
                time.sleep(0.1)
            self.wfile.write(chunk({}, "stop", usage) + b"data: [DONE]\n\n")


@pytest.fixture(scope="module")
def api_server(tmp_path_factory: pytest.TempPathFactory):
    home = tmp_path_factory.mktemp("hermes-guest-home")
    model = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    port = _free_port()
    (home / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": "fake-model", "provider": "custom",
                  "base_url": f"http://127.0.0.1:{model.server_address[1]}/v1", "api_key": "fake"},
    }))
    # Made at run time: the install scan refuses a literal that looks like a token.
    (home / ".env").write_text(f"API_SERVER_KEY={secrets.token_hex(32)}\nAPI_SERVER_PORT={port}\n")
    env = {**os.environ, "HERMES_HOME": str(home), "NO_COLOR": "1", **own_host(home)}
    log = (home / "gateway.log").open("a")
    proc = subprocess.Popen([_hermes_bin(), "gateway", "run"], env=env, stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    try:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"the gateway exited ({proc.returncode}):\n"
                                   f"{(home / 'gateway.log').read_text()[-4000:]}")
            if time.monotonic() > deadline:
                raise RuntimeError(f"the API server did not start:\n{(home / 'gateway.log').read_text()[-4000:]}")
            with contextlib.suppress(OSError):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                    if resp.status == 200:
                        break
            time.sleep(0.5)
        yield home, env, port
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(15)
        log.close()
        model.shutdown()
        model.server_close()
        if os.environ.get("UPSTREAM_CONTRACT_LOG"):
            print((home / "gateway.log").read_text()[-8000:])


def _child(api_server: Any, mode: str = "turn") -> dict:
    home, env, _ = api_server
    out = subprocess.run([sys.executable, "-c", CHILD, str(ROOT), str(home), mode], env=env, capture_output=True,
                         text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_guest_turn_streams_deltas_then_done(api_server: Any) -> None:
    seen = _child(api_server)
    # room_setup found the running API server, and the profile's key opened it.
    assert seen["url"] == f"http://127.0.0.1:{api_server[2]}", seen
    # The reply came as deltas, in order, and the stream ended with done (failed is None, not stream_lost).
    assert seen["failed"] is None, seen
    deltas = [item["text"] for item in seen["items"] if item["t"] == "delta"]
    assert "".join(deltas) == "".join(WORDS) == seen["text"], seen
    assert seen["first_delta"] and seen["usage"].get("total_tokens"), seen
    # A wrong key is refused, and a deleted chat takes no more turns.
    assert seen["refused"] == "api_key_refused" and seen["gone"] == "turn_failed", seen


def test_a_refused_key_makes_no_chat(api_server: Any) -> None:
    assert _child(api_server, "refused") == {"create_error": "api_key_refused"}
