"""Connector events in a Bot Chat (event_routes, notifier issue 1626) on
Hermes' real admission hook.

The plugin brings an email or a Slack message that matches one of the bot's
rules to its Bot Chat from ``post_gateway_admission``, which Hermes fires
once per authorized inbound message (gateway/run_inbound_consumer.py). This
drives Hermes' own ``run_post_admission_hook`` with a real SessionSource and
the plugin's hook as its only consumer: one matching email is handed over
once, a duplicate isn't, an unmatched one isn't, and a Bot Chat only rule's
``handled`` makes Hermes skip the source turn. It also pins the delivery
door's id form (64 hex) the plugin keys a wake by.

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

root, home = Path(sys.argv[1]), Path(sys.argv[2])
package = types.ModuleType("conduit_push")
package.__path__ = [str(root)]
sys.modules["conduit_push"] = package
routes = importlib.import_module("conduit_push.event_routes")
store_module = importlib.import_module("conduit_push.event_routes_store")

from hermes_cli.plugins import VALID_HOOKS
import hermes_cli.lifecycle as lifecycle
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
import gateway.run_inbound_consumer as consumer
from bots.live_delivery import _delivery_id

started = []
routes._start = started.append
# A Bot Chat to take over to (a throwaway home has none): Bot Chat only skips the source turn only then.
importlib.import_module("conduit_push.cron_bot_chat")._bot_chat = lambda home: "botchat1"
seen = []


async def ainvoke(name, **kwargs):
    seen.append(sorted(kwargs))
    return [routes.on_admission(**kwargs)]


lifecycle.has_hook = lambda name: name == consumer.POST_ADMISSION_HOOK
lifecycle.ainvoke_hook = ainvoke
runner = types.SimpleNamespace(config=types.SimpleNamespace(multiplex_profiles=False))
store = store_module.EventRoutesStore(home)


def admit(sender, message_id, text="[Subject: Contract]\n\nPlease sign."):
    source = SessionSource(platform=Platform.EMAIL, chat_id=sender, user_id=sender, user_name="Alice")
    event = MessageEvent(text=text, source=source, message_id=message_id)
    return asyncio.run(consumer.run_post_admission_hook(runner, event, source, "agent:main:email:dm:" + sender))


rule = store.add({"source": "email", "senders": ["@acme.com"]})
out = {"hook_known": consumer.POST_ADMISSION_HOOK in VALID_HOOKS}
out["first"] = list(admit("alice@acme.com", "<m1@acme.com>"))
out["duplicate"] = list(admit("alice@acme.com", "<m1@acme.com>"))
out["unmatched"] = list(admit("bob@other.com", "<m2@other.com>"))
store.update(rule["id"], {"bot_chat_only": True})
out["only"] = list(admit("alice@acme.com", "<m3@acme.com>"))
out["started"] = len(started)
delivered = []
routes.deliver = lambda home, rule, event, key, admitted: delivered.append(admitted)
for run in started:
    run()  # the delivery thread's work: admit, then deliver or log the duplicate
out["delivered"] = len(delivered)
out["log"] = [entry["outcome"] for entry in store.log()]
out["kwargs"] = seen[0]
event = routes.Event("email", {"chat_id": "a@acme.com"}, "<m1@acme.com>", "x")
out["key_ok"] = _delivery_id(event.key(home)) == event.key(home)
json.dump(out, sys.stdout)
"""


def test_one_matching_email_is_handed_over_once(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    done = subprocess.run([sys.executable, "-c", CHILD, str(ROOT), str(home)], capture_output=True, text=True,
                          timeout=120, env={**os.environ, "HERMES_HOME": str(home)})
    assert done.returncode == 0, done.stderr[-4000:]
    out = json.loads(done.stdout)
    assert out["hook_known"] is True
    # Hermes passes what the plugin reads.
    assert {"platform", "source", "message_id", "text"} <= set(out["kwargs"])
    assert out["first"] == [False, None]  # handed over, and the email's own chat still runs
    assert out["duplicate"] == [False, None] and out["unmatched"] == [False, None]
    assert out["only"] == [True, None]  # Bot Chat only: Hermes skips the source turn
    assert out["started"] == 3  # the first, its duplicate and the Bot Chat only one; never the stranger
    assert out["delivered"] == 2  # the duplicate is only logged
    assert out["log"] == ["duplicate"]
    assert out["key_ok"] is True
