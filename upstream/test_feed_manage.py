"""Hermes asks the user before conduit_feed_manage changes a feed, on a real Hermes (notifier#1996).

A scratch HERMES_HOME holds a copy of the plugin. In a child process, after Hermes loads it, calls of the tool
go through Hermes' own dispatch (``handle_function_call``) and its own prompt, with a stand-in for the person:
at the terminal's panel, or on a gateway chat, where the request goes out through the chat's notifier and is
answered by its id, as Conduit's ``approval.respond`` does.

- It asks with approvals on, off, smart and under --yolo: a yes makes the feed; a no, or no answer in time,
  makes nothing.
- An "always" isn't remembered: the same request is asked about again.
- In a scheduled job, whatever ``approvals.cron_mode`` says, nobody is asked and nothing is made;
  it files a report in a feed the user let Hermes use, and in no other.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from conftest import COPY_IGNORE, PLUGIN, ROOT

PROBE = r"""
import json, os, sys, threading
from pathlib import Path
from hermes_cli.plugins import discover_plugins
discover_plugins(force=True)
from model_tools import handle_function_call
from tools.terminal_tool import set_approval_callback
try:
    from approval import gate
except ImportError:
    from tools import approval as gate

prompts, answers, gateway = [], json.loads(sys.argv[1]), "HERMES_SESSION_PLATFORM" in os.environ

def person(command, description, **kwargs):
    prompts.append(command)
    return answers.pop(0) if answers else "deny"

def notified(data):  # the gateway tells the chat; its answer comes back on another thread, by the request's id
    prompts.append(data["command"])
    if answers:
        threading.Thread(target=gate.resolve_gateway_approval, args=(os.environ["HERMES_SESSION_KEY"], answers.pop(0)),
                         kwargs={"request_id": data["request_id"]}).start()

if gateway:
    gate.register_gateway_notify(os.environ["HERMES_SESSION_KEY"], notified)
else:
    set_approval_callback(person)
store_module = next(m for name, m in sys.modules.items() if name.endswith(".feed_store") and "conduit" in name)
store = store_module.FeedStore(Path(os.environ["HERMES_HOME"]))
results = []
for args in json.loads(sys.argv[2]):
    if args == "forget":
        store.delete_feed(store.feeds()[0]["id"])
        continue
    if args == "allow":
        store.create_feed("Papers", hermes_reports=True)
        store.create_feed("Bills")
        continue
    results.append(json.loads(handle_function_call("conduit_feed_manage", args, session_id="chat-1996",
                                                   tool_call_id="c1", turn_id="t1")))
print(json.dumps({"prompts": prompts, "results": results, "feeds": [feed["name"] for feed in store.feeds()]}))
"""
MAKE = {"action": "create", "name": "Backups", "group": "Home lab", "push": "notify"}
ASKED = "Make an Inbox feed “Backups” in the folder “Home lab”. Notifications: Notify"
TERMINAL = {"HERMES_INTERACTIVE": "1"}
CHAT = {"HERMES_SESSION_PLATFORM": "desktop", "HERMES_SESSION_KEY": "chat-1996"}


def _run(tmp_path: Path, answers: list, calls: list, approvals: dict | None = None, where: dict = TERMINAL,
         **env: str) -> dict:
    home = tmp_path / "home"
    shutil.copytree(ROOT, home / "plugins" / PLUGIN, ignore=COPY_IGNORE)
    (home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": [PLUGIN]},
                                                      "approvals": {"timeout": 60, **(approvals or {})}}))
    out = subprocess.run([sys.executable, "-c", PROBE, json.dumps(answers), json.dumps(calls)],
                         env={"HERMES_HOME": str(home), "PATH": "/usr/bin:/bin", "NO_COLOR": "1", **where, **env},
                         capture_output=True, text=True, timeout=180, cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("where", [TERMINAL, CHAT], ids=["terminal", "chat"])
@pytest.mark.parametrize("approvals,env", [({"mode": "manual"}, {}), ({"mode": "smart"}, {}), ({"mode": "off"}, {}),
                                           ({}, {"HERMES_YOLO_MODE": "1"})], ids=["manual", "smart", "off", "yolo"])
def test_it_asks_whatever_the_approvals_say(tmp_path: Path, where: dict, approvals: dict, env: dict) -> None:
    said = _run(tmp_path, ["once", "deny"], [MAKE, {"action": "create", "name": "Doors"}], approvals, where, **env)
    assert said["feeds"] == ["Backups"], said
    assert said["prompts"] == [ASKED, "Make an Inbox feed “Doors”. Notifications: Badge only"], said
    assert said["results"][0]["ok"] is True and said["results"][1]["error"] == "not_confirmed", said


def test_no_answer_in_time_makes_nothing(tmp_path: Path) -> None:
    said = _run(tmp_path, [], [MAKE], {"mode": "off", "timeout": 2}, CHAT)
    assert said["prompts"] == [ASKED] and said["feeds"] == [], said
    assert said["results"][0]["error"] == "not_confirmed", said


@pytest.mark.parametrize("where", [TERMINAL, CHAT], ids=["terminal", "chat"])
def test_an_always_isnt_remembered(tmp_path: Path, where: dict) -> None:
    said = _run(tmp_path, ["always", "deny"], [MAKE, "forget", MAKE], where=where)
    assert said["prompts"] == [ASKED, ASKED] and said["feeds"] == [], said


@pytest.mark.parametrize("approvals", [{"cron_mode": "approve"}, {"cron_mode": "deny"},
                                       {"cron_mode": "approve", "mode": "off"}])
@pytest.mark.parametrize("where", [TERMINAL, CHAT], ids=["terminal", "chat"])
def test_a_scheduled_job_asks_nobody_and_makes_nothing(tmp_path: Path, where: dict, approvals: dict) -> None:
    said = _run(tmp_path, ["once"], [MAKE], approvals, where, HERMES_CRON_SESSION="1")
    assert said["prompts"] == [] and said["feeds"] == [], said
    assert said["results"][0]["error"] == "not_confirmed", said


def test_a_scheduled_job_files_only_where_the_user_let_it(tmp_path: Path) -> None:
    said = _run(tmp_path, [], ["allow", {"action": "report", "feed": "Papers", "title": "Three new"},
                               {"action": "report", "feed": "Bills", "title": "Three new"}],
                {"cron_mode": "deny"}, HERMES_CRON_SESSION="1")
    assert said["prompts"] == [] and said["results"][0]["ok"] is True, said
    assert said["results"][1]["error"] == "not_allowed", said
