"""What a refused redirect leaves behind, by the agent that refused it (gateway_chats.refusal_kept_nothing).

Hermes answers a redirect its running agent refused without saying whether the words were delivered. The plugin sends
them again when the agent runs Hermes' own loop, which refuses before it keeps anything, and never when a Codex
app-server runs the turn (notifier issue 2112: a voice message sent as a reply finished was lost). The probe runs
Hermes' own redirect() and session.redirect handler on a turn between two requests.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from conftest import ROOT, _hermes_bin

PROBE = r"""
import asyncio, importlib.util, json, sys, threading, types
from agent.interrupt_control import InterruptControlMixin
from gateway.session_busy_controls import correct
from gateway.session_contract import SessionRef

spec = importlib.util.spec_from_file_location("gateway_chats", sys.argv[1])
chats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chats)

class Agent(InterruptControlMixin):
    def __init__(self, api_mode):
        self.api_mode, self._interrupt_requested, self._executing_tools = api_mode, False, False
        self._pending_steer = self._pending_redirect = None
        self._pending_steer_lock, self._pending_redirect_lock = threading.RLock(), threading.RLock()
        self._model_request_active = threading.Event()
        # A Codex app-server whose answer came too late, as its session reports it.
        self._codex_session = types.SimpleNamespace(request_steer=lambda text: False)

class Authority:
    profile_id, epoch = "/home", 1
    def __init__(self, agent):
        self.agent, self.adopted, self._managed_workers = agent, {"s": (4, agent)}, {}
        self.sessions = {"s": types.SimpleNamespace(source=None, route="r")}
    def authorize(self, *args): pass
    def steer_agent(self, ref, generation, text, voice=None, **kwargs): return self.agent, False
    async def with_running_generation_async(self, session_id, generation, apply): return apply()

def refused(api_mode):
    agent = Agent(api_mode)
    authority = Authority(agent)
    runner = types.SimpleNamespace(session_authority=authority)
    sys.modules["gateway.run_api"] = types.SimpleNamespace(_ACTIVE_RUNNER=runner)
    sys.modules["gateway.session_authorities"] = types.SimpleNamespace()
    reply = asyncio.run(correct(types.SimpleNamespace(authority=authority, actor=None), SessionRef("/home", "s"),
                                {"session_id": "s", "text": "words", "execution_generation": 4}, verb="redirect"))
    kept = [agent._drain_pending_redirect(), agent._drain_pending_steer()]
    return [reply["status"], reply.get("delivered"), kept, chats.refusal_kept_nothing("s")]

print(json.dumps({mode: refused(mode) for mode in ("chat_completions", "codex_app_server")}))
"""


def test_a_redirect_hermes_own_loop_refuses_leaves_nothing_behind(tmp_path: Path) -> None:
    python = Path(_hermes_bin()).resolve().parent / "python"
    out = subprocess.run([str(python), "-c", PROBE, str(ROOT / "gateway_chats.py")], capture_output=True, text=True,
                         env={**os.environ, "HERMES_HOME": str(tmp_path), "NO_COLOR": "1"}, timeout=180, cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-4000:]
    answers = json.loads(out.stdout.strip().splitlines()[-1])
    status, delivered, kept, clear = answers["chat_completions"]
    assert status == "rejected" and kept == [None, None], answers
    # A Hermes that says so itself (delivered: false) needs no reading of its agent.
    assert clear or delivered is False, answers
    assert answers["codex_app_server"][3] is False, answers
