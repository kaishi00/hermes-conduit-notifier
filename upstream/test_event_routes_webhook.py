"""Connector events from webhook routes and MCP events (event_routes, stage
2 of notifier issue 1626) on Hermes' real webhook listener.

A signed delivery to a webhook route enters through
``webhook_ingress.admit_producer``: Hermes fires ``pre_gateway_dispatch``
with the payload (``event.raw_message``) and then ``post_gateway_admission``
with the rendered prompt only, for the same session chat id and message id.
The plugin keeps the payload's facts from the first for the second, so a
rule can match the event type and the note can show the title and the link.
This posts a Linear-shaped delivery to a real ``WebhookAdapter`` with
durable admission (Hermes' own route-test authority), the plugin's two hooks
as the only plugins: the rule matches by route and event type, Bot Chat only
keeps the route's own run from being committed, and an unmatched route's
delivery is left to Hermes.

Run in a child with a Hermes home of its own, since Hermes reads its home from
the environment as its modules load.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

from conftest import ROOT

CHILD = r"""
import asyncio, importlib, json, sys, types
from pathlib import Path

root, home, hermes = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
sys.path.insert(0, str(hermes))  # Hermes' own route-test authority (tests/gateway/fixtures)
package = types.ModuleType("conduit_push")
package.__path__ = [str(root)]
sys.modules["conduit_push"] = package
routes = importlib.import_module("conduit_push.event_routes")
store_module = importlib.import_module("conduit_push.event_routes_store")
importlib.import_module("conduit_push.cron_bot_chat")._bot_chat = lambda home: "botchat1"

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from gateway.config import PlatformConfig
from gateway.platforms.webhook import WebhookAdapter
from hermes_cli.plugins import VALID_HOOKS, get_plugin_manager
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.fixtures.webhook_route_authority import mount_authority, standard_webhook_headers

started, seen = [], []
routes._start = started.append


def admission(**kwargs):
    seen.append({"platform": kwargs.get("platform"), "message_id": kwargs.get("message_id"),
                 "chat_id": (kwargs.get("source") or {}).get("chat_id")})
    return routes.on_admission(**kwargs)


manager = get_plugin_manager()
manager._discovered = True
manager._hooks.setdefault(routes.DISPATCH_HOOK, []).append(routes.on_dispatch)
manager._hooks.setdefault(routes.HOOK, []).append(admission)

store = store_module.EventRoutesStore(home)
rule = store.add({"source": "webhook", "routes": ["linear"], "events": ["Issue.create"], "bot_chat_only": True})
secret = "owned-secret"
adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={"secret": secret, "routes": {
    "linear": {"prompt": "Linear {type} {action}: {data.title}"}, "other": {"prompt": "{type}"}}}))
adapter._deliver_to = lambda *a, **k: asyncio.sleep(0)
app = web.Application()
mount_authority(app, adapter)
app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
payload = {"action": "create", "type": "Issue", "url": "https://linear.app/acme/issue/ENG-12",
           "data": {"identifier": "ENG-12", "title": "Login fails on Safari"}}
out = {"hooks_known": routes.HOOK in VALID_HOOKS and routes.DISPATCH_HOOK in VALID_HOOKS}


async def main():
    async def post(route, delivery_id, body):
        data = json.dumps(body).encode()
        response = await client.post(f"/webhooks/{route}", data=data,
                                     headers=standard_webhook_headers(secret, delivery_id, data))
        return response.status

    global client
    async with TestClient(TestServer(app)) as client:
        db = raw_holder(adapter._message_handler.__self__.session_authority.persistence)
        out["matched"] = await post("linear", "d-1", payload)
        out["committed_after_match"] = [r["request_id"] for r in db._read_all("SELECT request_id FROM session_admissions")]
        out["unmatched"] = await post("other", "d-2", payload)
        out["committed"] = [r["request_id"] for r in db._read_all("SELECT request_id FROM session_admissions")]

asyncio.run(main())
out["seen"] = seen
out["started"] = len(started)
handled = []
routes.deliver = lambda home, rule, event, key, admitted: handled.append(
    {"kind": event.kind, "headline": event.headline, "link": event.link, "sender": event.sender,
     "note": routes.note_text(rule, event, wake=False).splitlines()[:5]})
for run in started:
    run()
out["handled"] = handled
# The route list reads the listener's launch home as this Hermes names it.
# Static routes (config.yaml, as the adapter above was given them) and
# dynamic ones (webhook_subscriptions.json) both list.
(home / "config.yaml").write_text(json.dumps({"platforms": {"webhook": {"extra": {"routes": adapter.config.extra["routes"]}}}}))
(home / "webhook_subscriptions.json").write_text(json.dumps({"linear-dyn": {"description": "Linear"}}))
webhook_routes = importlib.import_module("conduit_push.webhook_routes")
out["listed"] = [r["name"] for r in webhook_routes.listed(webhook_routes.profile_for(home))]
json.dump(out, sys.stdout)
"""


def _hermes_dir() -> str:
    done = subprocess.run([sys.executable, "-c", "import hermes_constants, os; print(os.path.dirname(hermes_constants.__file__))"],
                          capture_output=True, text=True, timeout=60)
    return done.stdout.strip()


def test_a_linear_webhook_reaches_its_rule_with_its_event_type_and_link(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    done = subprocess.run([sys.executable, "-c", CHILD, str(ROOT), str(home), _hermes_dir()], capture_output=True,
                          text=True, timeout=180, env={**os.environ, "HERMES_HOME": str(home)})
    assert done.returncode == 0, done.stderr[-4000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["hooks_known"] is True
    assert out["matched"] == 202 and out["unmatched"] == 202
    # Bot Chat only: the matched delivery's own run was never committed; the other route's was.
    assert out["committed_after_match"] == []
    assert out["committed"] == ["d-2"]
    # Admission saw both, as webhook messages under the delivery ids.
    assert [(s["platform"], s["message_id"]) for s in out["seen"]] == [("webhook", "d-1"), ("webhook", "d-2")]
    assert out["started"] == 1
    (event,) = out["handled"]
    assert event["kind"] == "Issue.create" and event["sender"] == "linear"
    assert event["headline"] == "ENG-12 Login fails on Safari"
    assert event["link"] == "https://linear.app/acme/issue/ENG-12"
    assert event["note"][1:5] == ["From: linear", "Event: Issue.create", "Headline: ENG-12 Login fails on Safari",
                                  "Link: https://linear.app/acme/issue/ENG-12"]
    assert out["listed"] == ["linear", "linear-dyn", "other"]
