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


def _announced(engine: Any) -> list[tuple[str, str]]:
    """The status edges a client gets for one automatic compaction that commits."""
    from agent import conversation_compression as compression

    if not hasattr(compression, "_announce_compression_start"):
        pytest.skip("a release that announces a compaction another way")
    edges: list[tuple[str, str]] = []

    def callback(kind: str, text: Any) -> None:
        edges.append((compression.compaction_status_kind(kind, text), str(text)))

    agent = SimpleNamespace(context_compressor=engine, session_id="chat", model="m", status_callback=callback,
                            _emit_status=lambda text: callback("lifecycle", text))
    lifecycle = compression._announce_compression_start(
        agent, message_count=3, approx_tokens=1000, focus_topic=None, force=False, deferred=False)
    lifecycle.commit_status = "committed"
    lifecycle.complete()
    return edges


def test_a_silent_engines_compaction_shows_and_ends() -> None:
    from agent import conversation_compression as compression

    silent = SimpleNamespace(emit_automatic_compaction_status=False)
    assert _announced(silent) == []
    module = _load()
    assert module.install()
    try:
        edges = _announced(silent)
    finally:
        module.uninstall()
    assert [kind for kind, _ in edges] == ["compacting", "compacted"]
    # Word for word Hermes' own line, which it keeps out of the messaging chats.
    assert edges[0][1] == str(compression.COMPACTION_STATUS)


def test_messaging_chats_never_get_the_line() -> None:
    from agent.conversation_compression import COMPACTION_STATUS
    from gateway import run

    assert run._TELEGRAM_NOISY_STATUS_RE.search(str(COMPACTION_STATUS))
