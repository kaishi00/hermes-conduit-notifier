"""A background job's notice either comes or the plugin knows it won't (W100, 2026-12-26). Hermes forgets a finished job that
ran over half an hour as soon as any chat starts another, and the watcher that would have told of it, looking every five
seconds, then finds nothing and ends without a word (NousResearch/hermes-agent#156310). work_runtime.dropped reads that off
the registry's _running, _finished and pending_watchers and the gateway's _live_process_watchers. The real registry and the
real watcher, in a scratch home: this holds with Hermes' own fix too, when every notice comes."""
import json
import os
import subprocess
from pathlib import Path

import pytest
from test_bot_work import ROOT, _hermes_bin

PROBE = r"""
import asyncio, contextvars, importlib.util, json, sys, time
from pathlib import Path
from types import SimpleNamespace
root, out = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py", submodule_search_locations=[str(root)])
module = importlib.util.module_from_spec(spec); sys.modules["conduit_push"] = module; spec.loader.exec_module(module)
from conduit_push import work_runtime, work_store
from gateway import run_api
from gateway.run import GatewayRunner
try:
    from terminal_backends import process_registry as pr
except ImportError:
    from tools import process_registry as pr
reg = pr.process_registry
seen = {}
if not hasattr(GatewayRunner, "_watch_process"):  # before v0.23.6 nothing says who still watches a job
    out.write_text("{}")
    sys.exit(0)


def case(name, ran, another):
    job = reg.spawn_local("echo finished", cwd=str(out.parent), task_id="t", session_key="agent:x:local:dm:s1")
    job.notify_on_complete, job.parent_session_id, job.owner_task_id = True, "s1", "s1"
    entry = {"host": work_store.host_stamp(), "started": job.started_at}
    runner = object.__new__(GatewayRunner)
    runner._load_background_notifications_mode = lambda: "off"
    told = []

    async def no(*_a, **_k):
        return False

    async def tell(_text, evt):
        told.append(evt["session_id"])
        return True

    runner._launching_turn_active, runner._enqueue_process_completion_notification = no, tell
    run_api._ACTIVE_RUNNER = runner
    watcher = dict(session_id=job.id, check_interval=1, platform="local", chat_id="s1", notify_on_complete=True)

    async def watch():
        live = runner.__dict__.setdefault("_live_process_watchers", set())
        live.add(job.id)
        going = asyncio.ensure_future(runner._watch_process(watcher))
        while not (job.exited and job._completion_event.is_set()):
            await asyncio.sleep(0.02)
        job.started_at -= ran
        if another:
            reg.spawn_local("true", cwd=str(out.parent), task_id="other", session_key="agent:y:local:dm:s2")
        early = work_runtime.dropped(job.id, entry)
        await going
        live.discard(job.id)
        return early

    early = contextvars.Context().run(asyncio.run, asyncio.wait_for(watch(), 20))
    seen[name] = dict(told=bool(told), early=early, dropped=work_runtime.dropped(job.id, entry))


case("short", 600, True)
case("long", 2653, False)
case("long, another started", 2653, True)
out.write_text(json.dumps(seen))
"""


@pytest.fixture(scope="module")
def seen(tmp_path_factory) -> dict:
    tmp_path = tmp_path_factory.mktemp("lost")
    home = tmp_path / "home"
    (home / "logs").mkdir(parents=True)
    (home / "config.yaml").write_text("{}")
    out = tmp_path / "seen.json"
    done = subprocess.run([str(Path(_hermes_bin()).with_name("python")), "-c", PROBE, str(ROOT), str(out)],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "HERMES_HOME": str(home)},
                          cwd=str(tmp_path))
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    seen = json.loads(out.read_text())
    if not seen:
        pytest.skip("this Hermes doesn't say which jobs it still watches, so none is taken for lost")
    return seen


def test_a_notice_comes_or_the_plugin_knows_it_was_lost(seen: dict) -> None:
    for name, case in seen.items():
        assert not case["early"], f"{name}: taken for lost while its watcher could still tell of it"
        assert case["told"] != case["dropped"], f"{name}: {case}"
    assert seen["short"]["told"] and seen["long"]["told"]


def test_hermes_tells_of_a_long_job_when_another_starts(seen: dict, known_failure) -> None:
    known_failure(seen["long, another started"]["told"], "a finished job forgotten before its notice")
