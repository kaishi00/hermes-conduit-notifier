"""A summary that runs into compaction's deadline doesn't put the helper
models on hold (helper_holds).

Hermes summarises a long chat on the compaction helper within a deadline of
its own. When a summary call runs into it, Hermes still walks its fallback
providers, each fails at once (its caller had stopped waiting), and Hermes
holds each for ten minutes as if it had timed out (agent/auxiliary_client.py,
``_quarantine_fallback_candidate``). With the chat's own provider among them,
every compaction for those ten minutes says "No auxiliary LLM provider
configured" (Furina's Bot Chat on Eric's server, 2026-11-27).

``test_hermes_leaves_a_fallback_the_deadline_stopped_off_hold`` asks Hermes'
own quarantine, without the plugin: a known failure until Hermes tells the
two apart, when the guard gets another look. The other test puts the guards
on and checks both: no hold for a spent deadline, Hermes' hold for a real
timeout, and the warning naming the helper on hold.
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import socket
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import ROOT

DEADLINE_ERR = ("Auxiliary streamed call timed out at the host compression deadline after 0s (the caller "
                "already stopped waiting; streaming on would only pin its session lease)")
PROVIDER = "stepfun"
MODEL = "step-3.5-flash"


@pytest.fixture
def holds() -> Any:
    from agent import auxiliary_client

    saved = dict(auxiliary_client._aux_unhealthy_until)
    auxiliary_client._aux_unhealthy_until.clear()
    yield auxiliary_client
    auxiliary_client._aux_unhealthy_until.clear()
    auxiliary_client._aux_unhealthy_until.update(saved)


def _quarantine(client: Any, err: str) -> None:
    client._quarantine_fallback_candidate("compression", PROVIDER, PROVIDER, TimeoutError(err),
                                          reason="request timed out")


def test_hermes_leaves_a_fallback_the_deadline_stopped_off_hold(holds: Any, known_failure: Any) -> None:
    _quarantine(holds, DEADLINE_ERR)
    held = holds._is_provider_unhealthy(PROVIDER)
    known_failure(held is False, "spent deadline held", f"{PROVIDER} on hold after {DEADLINE_ERR!r}")


@pytest.fixture
def own_home(holds: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """A profile whose chats run on PROVIDER, with a made-up key and no other helper, and no network."""
    for name in list(os.environ):
        if name.endswith(("_API_KEY", "_TOKEN", "_BASE_URL")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("STEPFUN_API_KEY", "made-up")
    (tmp_path / ".hermes").mkdir()
    (tmp_path / ".hermes" / "config.yaml").write_text(f"model:\n  provider: {PROVIDER}\n  default: {MODEL}\n")

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise OSError("no network in this test")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


class _Completions:
    """A provider that streams a few words, *pause* seconds before each, or times out by itself."""

    def __init__(self, error: Any = None, pause: float = 0) -> None:
        self.error = error
        self.pause = pause
        self.asked = 0
        self.asked_at: Any = None

    def create(self, **kwargs: Any) -> Any:
        self.asked += 1
        self.asked_at = time.monotonic()
        if self.error is not None:
            raise self.error
        return self._words()

    def _words(self) -> Any:
        delta = SimpleNamespace(content="x", tool_calls=None, role="assistant")
        for _ in range(5):
            time.sleep(self.pause)
            yield SimpleNamespace(choices=[SimpleNamespace(index=0, delta=delta, finish_reason=None)],
                                  model=MODEL, usage=None, id="1")


def _fall_back(client: Any, completions: _Completions, seconds_left: float) -> Any:
    """Hermes' own call of one fallback for a summary whose caller waits *seconds_left* more once it is asked:
    what Hermes sets up first takes as long as it takes."""
    provider = SimpleNamespace(chat=SimpleNamespace(completions=completions), api_key="made-up",
                               base_url="https://api.stepfun.ai/v1")

    def deadline() -> float:
        return (completions.asked_at or time.monotonic()) + seconds_left

    with client.aux_stream_deadline(deadline), client.aux_progress_hook(lambda *_: None):
        answer = client._call_fallback_candidate_sync(
            provider, MODEL, PROVIDER, task="compression", messages=[{"role": "user", "content": "Summarise."}],
            temperature=None, max_tokens=None, tools=None, effective_timeout=300.0, effective_extra_body={},
            reasoning_config=None)
    assert completions.asked, "Hermes never asked the fallback"
    return answer


def _warnings() -> list:
    """What a chat on PROVIDER is told by Hermes' own check of its compaction helper, asked as a chat asks it."""
    from run_agent import AIAgent

    said: list = []
    agent = AIAgent.__new__(AIAgent)
    agent.provider, agent.model, agent.base_url, agent.api_key = PROVIDER, MODEL, "", ""
    agent.api_mode = "chat_completions"
    agent.compression_enabled = True
    agent.context_compressor = SimpleNamespace(context_length=256_000, threshold_tokens=1)
    agent._aux_compression_context_length_config = agent._custom_providers = None
    agent._emit_warning = said.append
    agent._check_compression_model_feasibility()
    return said


def test_the_guards_are_on_hermes(holds: Any, own_home: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both guards, through the calls a compaction makes. Neither function is called by the test itself: a guard
    on a name Hermes no longer calls (the 2026-12-26 canary moved the check, notifier#2042) fails here."""
    from agent import conversation_compression

    spec = importlib.util.spec_from_file_location("conduit_helper_holds", ROOT / "helper_holds.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    own_quarantine = holds._quarantine_fallback_candidate
    calls_notice = inspect.unwrap(conversation_compression.check_compression_model_feasibility).__globals__
    own_notice = calls_notice["_emit_feasibility_notice"]
    try:
        assert module.install()
        # The caller's deadline passes while the fallback answers: it isn't held, and compaction finds it. (Since the
        # 2026-12-30 canary Hermes asks no fallback at all once the deadline has passed, notifier#2164.)
        assert _fall_back(holds, _Completions(pause=0.2), 0.3) is None
        assert not holds._is_provider_unhealthy(PROVIDER)
        assert _warnings() == []
        # A fallback that timed out on its own is still held, as Hermes holds it, and the warning names it.
        assert _fall_back(holds, _Completions(TimeoutError("Request timed out.")), 600) is None
        assert holds._is_provider_unhealthy(PROVIDER)
        said = _warnings()
        assert len(said) == 1 and PROVIDER in said[0] and "paused" in said[0] and "hermes setup" not in said[0], said
        # A second load of the plugin words it once, and the first load's unload leaves the guard on.
        again = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(again)
        try:
            assert again.install()
            assert calls_notice["_emit_feasibility_notice"].__wrapped__ is own_notice
            module.uninstall()
            assert _warnings() == said
        finally:
            again.uninstall()
        assert holds._quarantine_fallback_candidate is own_quarantine
        assert calls_notice["_emit_feasibility_notice"] is own_notice
        # Hermes' own warning for the same hold, which the guard rewords.
        assert len(_warnings()) == 1 and _warnings()[0].startswith(module.NO_PROVIDER)
        # No helper at all, nothing on hold: Hermes' own words stand.
        assert module.install()
        holds._aux_unhealthy_until.clear()
        monkeypatch.delenv("STEPFUN_API_KEY")
        said = _warnings()
        assert len(said) == 1 and said[0].startswith(module.NO_PROVIDER) and "hermes setup" in said[0], said
    finally:
        module.uninstall()
    assert holds._quarantine_fallback_candidate is own_quarantine
    assert calls_notice["_emit_feasibility_notice"] is own_notice
