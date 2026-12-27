"""A chat model picked to decide who hears about a finding (Edit Bot > Work), through Hermes' own clients.

Hermes answers some providers with a wrapper that only has ``chat.completions.create``: a ChatGPT plan
(openai-codex) goes over the Responses API, an Anthropic endpoint over Messages. The wrappers have no
``with_options`` and their usage is no pydantic model, so a picked one failed while Automatic worked
(notifier#2051). Each case here takes the Test button and one real report between two open workstreams
through ``resolve_provider_client`` to a local endpoint that speaks that provider's own wire."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List

import pytest

from conftest import ROOT, _hermes_bin

MODEL = "gpt-6.2-sol"
USAGE = {"input_tokens": 70, "output_tokens": 6}

PROBE = r"""
import importlib.util, json, sys
from pathlib import Path

root, home = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules["conduit_push"] = package
spec.loader.exec_module(package)
from conduit_push import work_decision, work_routes, work_runtime, work_store

(home / "conduit").mkdir(exist_ok=True)
for name in ("assignment-v1", "passive-v1", "worker-ask-v1"):
    (home / "conduit" / name).write_text(str(home))
store = work_store.Store(home)
store.set_coordination("auto")
refs = []
for title, goal in (("Runtime", "Upgrade the shared runtime"), ("Tests", "Run the iOS regression suite")):
    work = store.add("workstream", title=title, goal=goal, coordinator="bot-chat", status="running",
                     session_id="session-" + title, requested_by={"by": "user", "via": "bot-chat"},
                     reply_to={"to": "coordinator", "session": "bot-chat"})
    store.update(work.ref, host=work_store.host_stamp())
    work_runtime.attach(store, store.get(work.ref))
    refs.append(work.ref)
tested = work_decision.trial(home)
store.event_add(refs[0], "changed", "worker", "The old test command no longer starts", source="session:session-Runtime")
work_routes.batch(store, store.events(refs[0], kinds=("changed",)), 1)
print(json.dumps({
    "tested": tested,
    "routed": [[e["source"] == refs[1], e["text"], json.loads(e["detail"]).get("why")]
               for e in store.events(refs[0], kinds=("impact_batch",))],
    "heard": [e["text"] for e in store.events(refs[1], kinds=("inform",))],
    "metered": [json.loads(e["detail"]) for e in store.events("", kinds=("meter",)) if e["text"] == "call"],
}))
"""


def _said(cases: Dict[str, Any]) -> str:
    return json.dumps({slot: "INFORM" for slot in cases})


def _responses(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """What the ChatGPT backend streams: the text in its items, none in the completed response."""
    asked = body["input"][-1]["content"]
    text = _said(json.loads(asked if isinstance(asked, str) else asked[0]["text"]))
    item = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}
    done = {"id": "resp_1", "object": "response", "created_at": 1, "model": body["model"], "status": "completed",
            "output": [], "usage": {**USAGE, "total_tokens": 76}}
    return [{"type": "response.created", "response": {**done, "status": "in_progress", "usage": None}},
            {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": text},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": done}]


def _messages(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    asked = body["messages"][-1]["content"]
    text = _said(json.loads(asked if isinstance(asked, str) else asked[0]["text"]))
    return [{"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": [],
                                                  "model": body["model"], "stop_reason": None, "usage": USAGE}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 6}},
            {"type": "message_stop"}]


@pytest.fixture
def endpoint():
    asked: List[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            asked.append(self.path)
            if self.path.endswith("/chat/completions"):
                kind = "application/json"
                out = json.dumps({
                    "id": "c1", "object": "chat.completion", "created": 1, "model": body["model"],
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {
                        "role": "assistant", "content": _said(json.loads(body["messages"][-1]["content"]))}}],
                    "usage": {"prompt_tokens": 70, "completion_tokens": 6, "total_tokens": 76}})
            else:
                kind = "text/event-stream"
                events = _responses(body) if self.path.endswith("/responses") else _messages(body)
                out = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(out.encode())))
            self.end_headers()
            self.wfile.write(out.encode())

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", asked
    server.shutdown()
    server.server_close()


def _signed_in() -> Dict[str, Any]:
    """A ChatGPT sign-in as Hermes keeps it, made at run time: the install scan refuses anything like a token."""
    part = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    token = ".".join((part({"alg": "none"}), part({"exp": int(time.time()) + 86400}), "none"))
    return {"version": 1, "providers": {"openai-codex": {"tokens": {"access_token": token, "refresh_token": "none"}}}}


@pytest.mark.parametrize("wire,path", [("codex", "/responses"), ("anthropic", "/messages"), ("chat", "/chat/completions")])
def test_a_picked_chat_model_answers_the_test_and_a_real_report(tmp_path, endpoint, wire, path):
    url, asked = endpoint
    home = tmp_path / "home"
    home.mkdir()
    slot = {"provider": "openai-codex", "model": MODEL}
    if wire != "codex":
        slot = {"provider": "custom", "model": "picked-model", "api_key": "none",
                "base_url": url + ("/anthropic" if wire == "anthropic" else "/v1")}
    (home / "config.yaml").write_text(json.dumps({"auxiliary": {"conduit_work_watch": slot}}))
    (home / "auth.json").write_text(json.dumps(_signed_in()))
    (home / ".env").write_text(f"HERMES_CODEX_BASE_URL={url}/codex\n")
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_BASE_URL")) and "proxy" not in k.lower()}
    env.update(HERMES_HOME=str(home), HOME=str(tmp_path), HERMES_CODEX_BASE_URL=url + "/codex")
    python = os.path.join(os.path.dirname(_hermes_bin()), "python")
    ran = subprocess.run([python, "-c", PROBE, str(ROOT), str(home)], env=env, cwd=tmp_path, capture_output=True,
                         text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr[-3000:]
    got = json.loads(ran.stdout.strip().splitlines()[-1])
    assert got["tested"] == {"works": True, "why": "", "format": "chat", "model": slot["model"]}, ran.stderr[-3000:]
    assert got["routed"] == [[True, "INFORM", None]], got
    assert len(got["heard"]) == 1 and "The old test command no longer starts" in got["heard"][0]
    assert [(m["input"], m["output"]) for m in got["metered"]] == [(70, 6)]
    # Once for the Test and once for the report: no retry, and nowhere else.
    assert len(asked) == 2 and all(p.endswith(path) for p in asked), asked
