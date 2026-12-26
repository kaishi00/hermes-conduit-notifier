"""A compaction the context engine keeps quiet about still shows as Compressing… (compacting_shown).

upstream/test_compacting_shown.py checks it on Hermes' own announcement.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINE = "Compacting context"


def _load():
    spec = importlib.util.spec_from_file_location("conduit_push_compacting_shown_test", ROOT / "compacting_shown.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Lifecycle:
    def __init__(self, status_emitted):
        self.status_emitted, self.ended = status_emitted, None

    def complete(self, *, force_terminal=False):
        self.ended = force_terminal


@pytest.fixture
def compression(monkeypatch):
    """A stand-in for Hermes' compression module, whose engine keeps the line back unless the agent says it."""
    module = types.ModuleType("agent.conversation_compression")
    module.COMPACTION_STATUS = LINE
    module.own = module._announce_compression_start = lambda agent, *, force: Lifecycle(agent.says)
    package = types.ModuleType("agent")
    package.conversation_compression = module
    monkeypatch.setitem(sys.modules, "agent", package)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delitem(sys.modules, "conduit_push_compacting_shown_guards", raising=False)
    return module


def _announce(compression, says=False, emit=None):
    """The lines that went out, and the lifecycle."""
    lines = []
    agent = types.SimpleNamespace(says=says, _emit_status=emit or lines.append)
    return lines, compression._announce_compression_start(agent, force=False)


def test_a_silent_engines_compaction_is_shown_and_its_end_always_told(compression):
    shown = _load()
    assert _announce(compression)[0] == []
    assert shown.install()
    lines, lifecycle = _announce(compression)
    assert lines == [LINE] and lifecycle.status_emitted
    lifecycle.complete()
    assert lifecycle.ended is True
    shown.uninstall()
    assert compression._announce_compression_start is compression.own


def test_an_engines_own_line_stands(compression):
    shown = _load()
    assert shown.install()
    lines, lifecycle = _announce(compression, says=True)
    lifecycle.complete()
    assert lines == [] and lifecycle.ended is False
    shown.uninstall()


def test_a_line_that_cant_go_out_leaves_the_compaction_alone(compression):
    def refuse(_):
        raise RuntimeError("closed")

    shown = _load()
    assert shown.install()
    _, lifecycle = _announce(compression, emit=refuse)
    lifecycle.complete()
    assert lifecycle.ended is False
    shown.uninstall()


def test_a_second_load_wraps_hermes_own_and_takes_over(compression):
    first, second = _load(), _load()
    assert first.install() and second.install()
    assert compression._announce_compression_start.__wrapped__ is compression.own
    first.uninstall()
    assert _announce(compression)[0] == [LINE]
    second.uninstall()
    assert compression._announce_compression_start is compression.own


def test_a_hermes_without_the_function_is_left_alone(compression):
    del compression._announce_compression_start
    assert _load().install() is False
