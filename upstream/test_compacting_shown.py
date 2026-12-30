"""A compaction a context engine keeps quiet about reaches the apps as ``compacting`` (compacting_shown, Eric
2026-12-26).

Runs Hermes' own announcement with an engine that says nothing, as LCM-X does, and reads what a client gets.
"""

from __future__ import annotations

import importlib.util
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import ROOT


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("conduit_compacting_shown", ROOT / "compacting_shown.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _announced(commit_status: str) -> list[tuple[str, str]]:
    """The status edges a client gets for one automatic compaction of an engine that keeps the line back."""
    from agent import conversation_compression as compression
    from run_agent import AIAgent

    if not hasattr(compression, "_announce_compression_start"):
        pytest.skip("a release that announces a compaction another way")
    edges: list[tuple[str, str]] = []

    def callback(kind: str, text: Any) -> None:
        edges.append((compression.compaction_status_kind(kind, text), str(text)))

    # Hermes' own agent: it asks what an agent can do before it tells the end (the 2026-12-30 canary, notifier#2160).
    agent = AIAgent.__new__(AIAgent)
    agent.context_compressor = SimpleNamespace(emit_automatic_compaction_status=False)
    agent.session_id, agent.model = "chat", "m"
    agent.status_callback, agent.event_callback = callback, None
    agent._emit_status = lambda text: callback("lifecycle", text)
    module = _load()
    assert module.install()
    try:
        lifecycle = compression._announce_compression_start(
            agent, message_count=3, approx_tokens=1000, focus_topic=None, force=False, deferred=False)
        lifecycle.commit_status = commit_status
        lifecycle.complete()
        lifecycle.complete()
    finally:
        module.uninstall()
    return edges


# "aborted" is also how a pass ends that left the chat as it was, as LCM-X's catching up on old messages does.
@pytest.mark.parametrize("commit_status", ["committed", "aborted"])
def test_a_silent_engines_compaction_shows_and_ends(commit_status: str) -> None:
    from agent import conversation_compression as compression

    edges = _announced(commit_status)
    assert [kind for kind, _ in edges] == ["compacting", "compacted"]
    assert edges[0][1] == str(compression.COMPACTION_STATUS)


def test_messaging_chats_dont_get_the_lines() -> None:
    from agent.conversation_compression import COMPACTION_DONE_STATUS, COMPACTION_STATUS
    from gateway.run import _prepare_gateway_status_message

    for line in (COMPACTION_STATUS, COMPACTION_DONE_STATUS):
        assert _prepare_gateway_status_message("telegram", "lifecycle", line) is None
