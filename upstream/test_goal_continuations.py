"""A standing goal waits in its chat's queue once (goal_continuations).

After every turn of a chat with a standing goal that isn't met, Hermes
queues the next "[Continuing toward your standing goal]" turn
(gateway/run_goals.py ``_post_turn_goal_continuation``): a desktop chat's
through the session authority (``admit_route_wake``, producer
``goal-continuation``), a messaging chat's through the adapter's FIFO
(``_enqueue_fifo``). It never looks at what already waits, so every turn that
ends while a continuation waits adds another copy (Abdullah's Webapp chat,
2026-12-10: four identical continuations in the queue).

Each test runs Hermes' own queue paths in a home and process of its own: a
desktop chat on a real session authority (its drain held, so rows stay
queued), and a messaging chat's FIFO. Without the plugin the second copy is a
known failure until Hermes looks first; with the guard one copy waits, and a
continuation with other words still queues.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import ROOT

PROBE = r"""
import asyncio, importlib.util, json, os, sys, tempfile
from pathlib import Path
home = Path(os.environ['HERMES_HOME'])
from gateway.session_authority import SessionAuthority, initialize_session_authority
SessionAuthority._schedule = lambda self, ref: None  # the drain is held: admitted rows stay queued
import gateway.session_bot as session_bot
session_bot._watch_reply = lambda *args: None
from gateway.run import GatewayRunner
from gateway.config import GatewayConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session_contract import SessionActor
from gateway.session_local import create_local_session
if len(sys.argv) > 1:
    spec = importlib.util.spec_from_file_location('conduit_goal_continuations', sys.argv[1])
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert guard.install()
from hermes_cli.goals import CONTINUATION_PROMPT_TEMPLATE

PROMPT = CONTINUATION_PROMPT_TEMPLATE.format(goal='ship the report')
OTHER = CONTINUATION_PROMPT_TEMPLATE.format(goal='ship the report and the slides')


async def main():
    runner = GatewayRunner(GatewayConfig(sessions_dir=home / 'sessions'))
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='goal-probe')
    actor = SessionActor('conduit', 'default', frozenset({'session:create', 'session:submit', 'session:read'}), 'probe')
    ref = create_local_session(authority, actor, dict(request_id='chat', source='gui', model='fixture', toolsets=[]))
    live = authority.sessions[ref.session_id]
    import gateway.session_automation as automation
    adapter = runner._delivery_adapter_for(live.source)
    for text in (PROMPT, PROMPT, PROMPT, OTHER):
        await automation.admit_route_wake(runner, adapter, live.source, text, 'goal-continuation')
    rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    queue = [('same' if row.payload.get('text') == PROMPT else 'other') for row in rows if row.status == 'queued']

    class Adapter:
        _pending_messages = {}
    fifo_adapter = Adapter()
    for text in (PROMPT, PROMPT, PROMPT):
        runner._enqueue_fifo('route', MessageEvent(text=text, message_type=MessageType.TEXT, source=live.source),
                             fifo_adapter)
    fifo = [fifo_adapter._pending_messages.get('route')] + list(runner._overflow_queue('route') or [])
    print('RESULT ' + json.dumps({'queue': queue, 'fifo': len([e for e in fifo if e is not None])}))
    runner.session_store.close_all_db_handles()

asyncio.run(main())
"""


def _queues(tmp_path: Path, *guard: str) -> dict:
    for module in ("gateway.session_automation", "gateway.session_authority", "gateway.run_goals"):
        if importlib.util.find_spec(module) is None:
            pytest.skip(f"this Hermes has no {module} (standing goals' queued continuations came later)")
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("{}\n")
    env = {"HERMES_HOME": str(home), "HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "NO_COLOR": "1"}
    done = subprocess.run([sys.executable, "-c", PROBE, *guard], env=env, capture_output=True, text=True,
                          timeout=180)
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, (done.stdout + done.stderr)[-3000:]
    return json.loads(lines[-1].split(" ", 1)[1])


def test_hermes_queues_a_standing_goals_continuation_once(tmp_path: Path, known_failure) -> None:
    queues = _queues(tmp_path)
    once = queues["queue"].count("same") == 1 and queues["fifo"] == 1
    known_failure(once, "goal continuation queued again", json.dumps(queues))


def test_the_guard_keeps_one_waiting_copy_and_queues_other_words(tmp_path: Path) -> None:
    queues = _queues(tmp_path, str(ROOT / "goal_continuations.py"))
    # The first copy waits where it was queued; the changed goal's continuation queues behind it.
    assert queues["queue"] == ["same", "other"], queues
    assert queues["fifo"] == 1, queues
