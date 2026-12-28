"""Another plugin's pre_tool_call guard sees the Hermes tools Conduit runs, on a real Hermes
(notifier#1388, #1389).

A scratch HERMES_HOME holds a copy of the plugin and a second plugin, ``guard_probe``, whose
pre_tool_call hook writes down every call it sees and refuses cron jobs being created and
conduit_show. In a child process, after Hermes loads both:

- a call watch's cron changes (call_watches._cronjob) go through Hermes' dispatch: the guard sees
  the list and refuses one create, and the plugin's own hook lets them through (they're made
  inside its conduit_call_watch call);
- a job the guard lets through is created, changed, paused, resumed and removed with the fields
  call_watches sends, so Hermes' cronjob_manage takes every one of them;
- a watch set through conduit_call_watch in a turn: the guard sees that turn on each cron call, and
  the job's runs get the report and a terminal, though Hermes gives a job naming no toolsets
  neither (notifier#2083);
- a call at a time (its at) is a one-time job due then; once that ran it's set again as a new job, and
  a check that already ran becomes one that still will (notifier#2083);
- a conduit_show the model wrote out in its reply (transform_llm_output, as Hermes runs the hook)
  is a real call the guard refuses, and the reply keeps the cards' text, with no board line.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import yaml

from conftest import COPY_IGNORE, PLUGIN, ROOT

GUARD = "guard_probe"
GUARD_INIT = r'''
import json, os

def _guard(**kwargs):
    with open(os.environ["GUARD_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps({"tool": kwargs.get("tool_name"), "action": (kwargs.get("args") or {}).get("action"),
                              "session_id": kwargs.get("session_id"),
                              "turn_id": kwargs.get("turn_id")}) + "\n")
    args = kwargs.get("args") or {}
    if kwargs.get("tool_name") == "cronjob_manage" and args.get("action") == "create" \
            and "blocked" in str(args.get("name")):
        return {"action": "block", "message": "guard_probe: no new cron jobs here."}
    if kwargs.get("tool_name") == "conduit_show":
        return {"action": "block", "message": "guard_probe: no cards here."}
    return None

def register(ctx):
    ctx.register_hook("pre_tool_call", _guard)
'''

PROBE = r"""
import json, sys
from hermes_cli.plugins import discover_plugins, invoke_hook
discover_plugins(force=True)

def module(suffix):
    found = [m for name, m in sys.modules.items() if name.endswith(suffix) and "conduit" in name]
    assert found, sorted(name for name in sys.modules if "conduit" in name)[:40]
    return found[0]

watches = module(".call_watches")
cronjob = watches._cronjob("chat-1389")
listed = watches._call(cronjob, action="list", include_disabled=True)
created = watches._call(cronjob, action="create", name="Call watch: blocked", prompt="probe",
                        schedule="every 15m")
# The whole life of a watch's job, with the fields call_watches and location_tool send.
fields = {"name": watches.NAME_PREFIX + "probe", "prompt": "probe", "schedule": "every 15m"}
made = watches._call(cronjob, action="create", **fields)
job_id = str(made.get("job_id") or "")
life = {"create": made}
life["update"] = watches._call(cronjob, action="update", job_id=job_id, skills=[], script="",
                               monitor_script="", monitor_url="", **fields)
life["pause"] = watches._call(cronjob, action="pause", job_id=job_id, reason="Its one-time call is done.")
life["resume"] = watches._call(cronjob, action="resume", job_id=job_id)
life["remove"] = watches._call(cronjob, action="remove", job_id=job_id)
after = watches._call(cronjob, action="list", include_disabled=True)
# A watch set by the tool itself, in a turn: its runs get the report and a terminal (notifier#2083).
from cron import jobs as cron_jobs
from cron.scheduler import _resolve_cron_enabled_toolsets
from hermes_cli.config import load_config
from tools.toolsets import resolve_toolset
watches.calls.can_ring = watches._calls_when_asked = lambda: True
handle_function_call = module(".tool_dispatch").dispatcher()
watch = json.loads(handle_function_call("conduit_call_watch", {"action": "set", "watch": {
    "what": "homelab down", "how": "ping 192.168.1.10", "for_minutes": 10}}, session_id="chat-2083", turn_id="turn-2083"))
# One Hermes gave its own look-up list is told from a list the user chose, and fixed when set again.
unnamed = watches._call(cronjob, action="create", name="unnamed", prompt="probe", schedule="every 15m")
unnamed_job = {"job_id": unnamed.get("job_id"), "enabled_toolsets": cron_jobs.get_job(unnamed["job_id"]).get("enabled_toolsets")}
repaired = watches._toolsets_with_conduit(unnamed_job) if watches._pins_unnamed() else ["conduit", "terminal"]
watches._call(cronjob, action="remove", job_id=unnamed["job_id"])
[job] = [job for job in cron_jobs.load_jobs() if job["name"] == "Call watch: homelab down"]
run_tools = sorted({tool for name in _resolve_cron_enabled_toolsets(job, load_config()) for tool in resolve_toolset(name)})
# A call at a time: due then, set again after it ran, and made from a check that has run.
def at_watch(what, at, session="chat-at"):
    answer = json.loads(handle_function_call("conduit_call_watch", {"action": "set", "watch": {"what": what, "at": at}},
                                             session_id=session, turn_id="turn-at"))
    job = cron_jobs.get_job((answer.get("watch") or {}).get("id") or "none") or {}
    return {"answer": answer, "kind": (job.get("schedule") or {}).get("kind"), "next": job.get("next_run_at"),
            "state": job.get("state"), "at": watches._store().configs().get(job.get("id"), {}).get("at"),
            "repeat": job.get("repeat")}
timed = [at_watch("bread", "in 20m"), at_watch("bread", "in 40m")]
bread = timed[0]["answer"]["watch"]["id"]
watches._store().finish(bread)
cron_jobs.mark_job_run(bread, True)
over = [entry for entry in watches._call(watches._cronjob("chat-at"), action="list", include_disabled=True)["jobs"] if entry["job_id"] == bread]
timed.append(at_watch("bread", "in 50m"))
for _ in range(2):
    cron_jobs.mark_job_run(job["id"], True)
timed.append(at_watch("homelab down", "in 30m"))
# Half a minute past the last one's time, Hermes' tick finds it due.
from datetime import datetime, timedelta
late = datetime.fromisoformat(timed[-1]["next"]) + timedelta(seconds=30)
real_now, cron_jobs._hermes_now = cron_jobs._hermes_now, lambda: late
due = [entry["name"] for entry in cron_jobs.get_due_jobs()]
cron_jobs._hermes_now = real_now
names = [entry["name"] for entry in cron_jobs.load_jobs()]
cards = '[{"type": "table", "title": "Dinner", "table": {"columns": ["Dish"], "rows": [["Ramen"]]}}]'
reply = ("Here you go.<tool_call>\n<function=conduit_show>\n<parameter=title>Dinner</parameter>\n"
         "<parameter=cards>" + cards + "</parameter>\n</function>\n</tool_call>")
outs = invoke_hook("transform_llm_output", response_text=reply, session_id="chat-1388", turn_id="turn-1388",
                   model="m", platform="api_server")
print(json.dumps({"listed": listed, "created": created, "life": life, "after": after, "watch": watch, "run_tools": run_tools, "repaired": repaired, "timed": timed, "over": over, "names": names, "due": due, "outs": [o for o in outs if isinstance(o, str)]}))
"""


def _run(tmp_path: Path) -> tuple[dict, list[dict]]:
    home = tmp_path / "home"
    shutil.copytree(ROOT, home / "plugins" / PLUGIN, ignore=COPY_IGNORE)
    guard = home / "plugins" / GUARD
    guard.mkdir(parents=True)
    (guard / "plugin.yaml").write_text(yaml.safe_dump({"name": GUARD, "version": "0.0.1",
                                                      "description": "Refuses some tool calls, for a test."}))
    (guard / "__init__.py").write_text(GUARD_INIT)
    (home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": [PLUGIN, GUARD]}}))
    log = tmp_path / "guard.log"
    env = {"HERMES_HOME": str(home), "PATH": "/usr/bin:/bin", "NO_COLOR": "1", "GUARD_LOG": str(log)}
    out = subprocess.run([sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, timeout=180,
                         cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-4000:]
    seen = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return json.loads(out.stdout.strip().splitlines()[-1]), seen


def test_another_plugins_guard_sees_and_can_refuse_conduits_tool_calls(tmp_path: Path) -> None:
    result, seen = _run(tmp_path)
    # Call watches: the list ran, the create was refused, both through dispatch with the chat's id.
    assert result["listed"].get("success") is True, result["listed"]
    assert result["created"].get("success") is not True, result["created"]
    assert "no new cron jobs" in json.dumps(result["created"]), result["created"]
    # A job the guard allows goes through its whole life with call_watches' fields.
    for step, answer in result["life"].items():
        assert answer.get("success") is True, (step, answer)
    assert not [job for job in result["after"].get("jobs") or [] if "probe" in str(job.get("name"))], result["after"]
    crons = [(entry["action"], entry["session_id"]) for entry in seen
             if entry["tool"] == "cronjob_manage" and entry["session_id"] == "chat-1389"]
    assert crons == [("list", "chat-1389"), ("create", "chat-1389"), ("create", "chat-1389"),
                     ("update", "chat-1389"), ("pause", "chat-1389"), ("resume", "chat-1389"),
                     ("remove", "chat-1389"), ("list", "chat-1389"),
                     ("create", "chat-1389"), ("remove", "chat-1389")], seen
    # A watch the tool set: its cron calls name the turn, and its runs can check and report.
    assert result["watch"].get("result") == "created", result["watch"]
    turns = [(entry["action"], entry["turn_id"]) for entry in seen
             if entry["tool"] == "cronjob_manage" and entry["session_id"] == "chat-2083"]
    assert turns == [("list", "turn-2083"), ("create", "turn-2083")], seen
    assert {"conduit_watch_report", "conduit_call_user", "terminal"} <= set(result["run_tools"]), result["run_tools"]
    assert {"conduit", "terminal"} <= set(result["repaired"] or []), result["repaired"]
    # A call at a time: each one is a one-time job due at the time the tool worked out.
    for timed in result["timed"]:
        assert timed["answer"].get("ok") is True, timed
        assert (timed["kind"], timed["state"], (timed["repeat"] or {}).get("completed")) == ("once", "scheduled", 0), timed
        assert datetime.fromisoformat(timed["next"]) == datetime.fromisoformat(timed["at"]), timed
    ids = [timed["answer"]["watch"]["id"] for timed in result["timed"]]
    assert ids[0] == ids[1] != ids[2], "moved while it waits; a new job once it ran"
    assert not result["over"] or result["over"][0]["state"] == "completed", result["over"]
    assert "Call watch: homelab down" in result["due"], result["due"]
    assert sorted(result["names"]) == ["Call watch: bread", "Call watch: homelab down"], result["names"]
    # A written-out conduit_show: a real call the guard refused, its cards left as the reply's text.
    assert [entry["session_id"] for entry in seen if entry["tool"] == "conduit_show"] == ["chat-1388"], seen
    [reply] = result["outs"]
    assert reply.startswith("Here you go.") and "Ramen" in reply, reply
    assert "conduit-board" not in reply and "<tool_call>" not in reply, reply
