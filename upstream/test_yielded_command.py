"""A message that arrives while a foreground command runs moves the command to the background, and Hermes' result for it is
one the plugin takes for a launch it can wait on (issue 2069): work_runtime.launched. The real terminal tool and the real
registry, in a scratch home."""
import json
import os
import subprocess
from pathlib import Path

from test_bot_work import ROOT, _hermes_bin

PROBE = r"""
import importlib.util, json, sys, threading, time
from pathlib import Path
root, out = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py", submodule_search_locations=[str(root)])
module = importlib.util.module_from_spec(spec); sys.modules["conduit_push"] = module; spec.loader.exec_module(module)
from conduit_push import work_runtime
from terminal_backends.process_registry import process_registry as reg
from tools import context
from tools.terminal_tool import terminal_tool

got = {}
worker = threading.Thread(target=lambda: got.update(json.loads(terminal_tool("echo started; sleep 30", task_id="t", timeout=60))))
worker.start()
until = time.monotonic() + 20
while worker.is_alive() and time.monotonic() < until:
    context.request_yield(worker.ident)
    worker.join(0.5)
job = reg.get(got.get("session_id"))
seen = dict(result=got, launched=work_runtime.launched(got), job=job and dict(
    pid=job.pid, notify=job.notify_on_complete, detached=job.detached, exited=job.exited, owner=job.owner_task_id))
if job:
    reg.kill_process(job.id)
out.write_text(json.dumps(seen))
"""


def test_a_command_moved_to_the_background_is_a_launch(tmp_path) -> None:
    home, out = tmp_path / "home", tmp_path / "seen.json"
    (home / "logs").mkdir(parents=True)
    (home / "config.yaml").write_text("{}")
    done = subprocess.run([str(Path(_hermes_bin()).with_name("python")), "-c", PROBE, str(ROOT), str(out)],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "HERMES_HOME": str(home)},
                          cwd=str(tmp_path))
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    seen = json.loads(out.read_text())
    assert seen["launched"], seen
    assert seen["job"]["pid"] == seen["result"]["pid"], seen
    assert seen["job"]["notify"] is True and seen["job"]["detached"] is False and seen["job"]["exited"] is False, seen
    assert seen["job"]["owner"], seen
