"""Work a restart cut off is carried on by the plugin once Hermes takes messages.

The gateway object and its session authority are there before its loop runs, and
the loop runs before the last process's jobs and turns are taken back. A message
sent before the loop is refused ("The gateway's loop isn't running"); on a busy
host that gap was ten seconds and more, so no workstream was carried on
(2026-12-25 and 26). work_broker.takes_messages reads the gateway's
``_gateway_loop`` and ``_running`` for it. This kills a real gateway and starts
it again with that gap held open.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from conftest import COPY_IGNORE, PLUGIN, ROOT, _free_port
from test_gateway_listener import DRIVER, ConduitSocket, _create, _FakeModel, _submit
from test_gateway_queue import Gateway, _quiet, _until, _user_rows

# Longer than the plugin's look for the session host (RECOVERY_POLL_S), so one falls into each gap.
GAP_S = 7
SLOW = "slow_start"
SLOW_START = f"""
import asyncio, json, os, time
from pathlib import Path

NOTES = Path(os.environ["HERMES_HOME"]) / "starts.jsonl"

def note(what):
    with NOTES.open("a") as f:
        f.write(json.dumps([what, time.time()]) + "\\n")

def register(ctx):
    from gateway.run import GatewayRunner as Runner
    if getattr(Runner, "_conduit_slow", False):
        return
    Runner._conduit_slow = True
    start, recover = Runner.start, Runner._start_recover_previous_run

    async def slow_start(self):
        note("no loop yet" if self._gateway_loop is None and self.session_authority is not None else "no gap")
        await asyncio.sleep({GAP_S})
        return await start(self)

    async def slow_recover(self):
        note("loop, not running" if self._gateway_loop is not None and not self._running else "no gap")
        await asyncio.sleep({GAP_S})
        await recover(self)
        note("taken back")

    Runner.start, Runner._start_recover_previous_run = slow_start, slow_recover
"""


def _store(home: Path) -> Any:
    sys.path.insert(0, str(ROOT))
    try:
        return importlib.import_module("work_store").Store(home)
    finally:
        sys.path.remove(str(ROOT))


@pytest.fixture(scope="module")
def gateway(tmp_path_factory: pytest.TempPathFactory):
    if importlib.util.find_spec("gateway.webapp_listener") is None:
        pytest.skip("this Hermes has no Webapp listener (before 2026-10-25)")
    home = tmp_path_factory.mktemp("hermes-carry-on-home")
    model = ThreadingHTTPServer(("127.0.0.1", 0), _FakeModel)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    port = _free_port()
    shutil.copytree(ROOT, home / "plugins" / PLUGIN, ignore=COPY_IGNORE)
    shutil.copytree(Path(__file__).parent / "listener_driver", home / "plugins" / DRIVER,
                    ignore=shutil.ignore_patterns("__pycache__"))
    (home / "plugins" / SLOW).mkdir()
    (home / "plugins" / SLOW / "plugin.yaml").write_text(
        f"name: {SLOW}\nmanifest_version: 1\nversion: 1.0.0\ndescription: a slow start\nkind: standalone\n")
    (home / "plugins" / SLOW / "__init__.py").write_text(SLOW_START)
    (home / "config.yaml").write_text(yaml.safe_dump({
        "plugins": {"enabled": [PLUGIN, DRIVER, SLOW]},
        "webapp": {"enabled": True, "port": port},
        "model": {"default": "fake-model", "provider": "custom",
                  "base_url": f"http://127.0.0.1:{model.server_address[1]}/v1", "api_key": "fake"},
    }))
    log = (home / "gateway.log").open("a")
    gw = Gateway(port, home, {**os.environ, "HERMES_HOME": str(home), "NO_COLOR": "1"}, log)
    try:
        gw.start()
        yield gw
    finally:
        gw.stop()
        log.close()
        model.shutdown()
        model.server_close()
        if os.environ.get("UPSTREAM_CONTRACT_LOG"):
            print((home / "gateway.log").read_text()[-8000:])


def test_work_is_carried_on_only_once_hermes_takes_messages(gateway) -> None:
    out: Dict[str, Any] = {}

    async def before(sock: ConduitSocket) -> None:
        for name in ("bot chat", "work"):
            sid = out[name] = (await sock.result("session.create", _create()))["session_id"]
            await sock.result("prompt.submit", _submit(sid, "hello"))
            await _until(lambda: _quiet(sock, sid), "the first turn's end")

    gateway.run(before)
    gateway.kill()
    store = _store(gateway.home)
    store.set_policy("strict")
    work = store.add("workstream", title="Map the coast", goal="Map it.", coordinator=out["bot chat"],
                     executor={"bot": "default"}, session_id=out["work"], status="running")
    store.update(work.ref, host="1:5.000", turn_at=time.time())  # a process that's gone
    (gateway.home / "starts.jsonl").unlink(missing_ok=True)
    gateway.start()

    async def after(sock: ConduitSocket) -> None:
        async def carried() -> Any:
            return next((row for row in store.outbox_rows(work.ref, "continue") if row["outcome"]), None)

        row = await _until(carried, "carrying the work on", 90)
        assert row["outcome"] in ("accepted", "queued"), (row["outcome"], [
            line for line in (gateway.home / "gateway.log").read_text().splitlines() if "conduit_push" in line][-8:])
        noted = [json.loads(line) for line in (gateway.home / "starts.jsonl").read_text().splitlines()]
        assert [what for what, _ in noted] == ["no loop yet", "loop, not running", "taken back"], noted
        assert row["created_at"] > noted[-1][1], "it waited for Hermes to take back what the last process left"
        await _until(lambda: _quiet(sock, out["work"]), "the carried on turn's end")
        said = [text for text in await _user_rows(sock, out["work"]) if "Hermes restarted while" in (text or "")]
        assert len(said) == 1 and len(store.outbox_rows(work.ref, "continue")) == 1, said

    gateway.run(after)
