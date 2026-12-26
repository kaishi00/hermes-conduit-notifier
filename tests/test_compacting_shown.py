"""A compaction the context engine keeps quiet about still shows as Compressing… (compacting_shown).

upstream/test_compacting_shown.py checks it on Hermes' own announcement.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = "Compacting context"


def _load():
    spec = importlib.util.spec_from_file_location("conduit_push_compacting_shown_test", ROOT / "compacting_shown.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def compression(monkeypatch):
    """A stand-in for Hermes' compression module: the engine is the line it answers with."""
    module = types.ModuleType("agent.conversation_compression")
    module.own = module.automatic_compaction_status_message = lambda engine, *, phase, default_message, **context: engine
    package = types.ModuleType("agent")
    package.conversation_compression = module
    monkeypatch.setitem(sys.modules, "agent", package)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delitem(sys.modules, "conduit_push_compacting_shown_guards", raising=False)
    return module


def _ask(compression, engine):
    return compression.automatic_compaction_status_message(engine, phase="compress", default_message=DEFAULT, model="m")


def test_a_silent_engine_gets_hermes_line(compression):
    shown = _load()
    assert _ask(compression, None) is None
    assert shown.install()
    assert _ask(compression, None) is DEFAULT
    shown.uninstall()
    assert compression.automatic_compaction_status_message is compression.own


def test_an_engines_own_line_stands(compression):
    shown = _load()
    assert shown.install()
    assert _ask(compression, "Tidying up") == "Tidying up"
    shown.uninstall()


def test_a_second_load_wraps_hermes_own_and_takes_over(compression):
    first, second = _load(), _load()
    assert first.install() and second.install()
    assert compression.automatic_compaction_status_message.__wrapped__ is compression.own
    first.uninstall()
    assert _ask(compression, None) is DEFAULT
    second.uninstall()
    assert compression.automatic_compaction_status_message is compression.own


def test_a_hermes_without_the_function_is_left_alone(compression):
    del compression.automatic_compaction_status_message
    assert _load().install() is False
