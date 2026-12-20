"""Voice recall priority coordination across the dashboard and gateway (issue 5032)."""

import importlib.util
import os
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("conduit_voice_recall_coord_test", ROOT / "voice_recall_coord.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_begin_and_end_mark_a_profile_voice_recall(tmp_path):
    coord = _load()
    assert not coord.active(tmp_path)
    marker = coord.begin(tmp_path)
    assert marker is not None and coord.active(tmp_path)
    assert coord.wait_for_voice(tmp_path, timeout_s=.1) is False
    coord.end(marker)
    assert not coord.active(tmp_path)
    assert coord.wait_for_voice(tmp_path, timeout_s=.1) is True


def test_a_stale_marker_from_a_crashed_voice_call_is_ignored(tmp_path):
    coord = _load()
    marker = coord.begin(tmp_path)
    old = time.time() - coord.LEASE_S - 1
    os.utime(marker, (old, old))
    assert not coord.active(tmp_path)
    assert coord.wait_for_voice(tmp_path, timeout_s=.05) is True


def test_no_usable_home_disables_coordination():
    coord = _load()
    assert coord.begin("not-a-path") is None
    assert coord.active("not-a-path") is False
    assert coord.wait_for_voice(None, timeout_s=.05) is True


def test_a_turn_prefetch_waits_for_the_running_voice_recall(tmp_path):
    coord = _load()
    calls = []
    entered = threading.Event()
    release = threading.Event()

    def original(self, query, session_id=""):
        calls.append(query)
        return "turn recall"

    wrapped = coord._prefetch_all(original)

    class Manager:
        _home_key = str(tmp_path)

    marker = coord.begin(tmp_path)
    result = {}
    turn = threading.Thread(target=lambda: result.update(
        value=wrapped(Manager(), "what did I say?", session_id="chat")))
    turn.start()
    assert entered.wait(.05) is False
    time.sleep(.08)
    assert calls == [], "Hermes' own recall waits while the voice recall runs"
    coord.end(marker)
    turn.join(2)
    assert not turn.is_alive() and result["value"] == "turn recall"
    assert calls == ["what did I say?"], "the turn recall then runs once, uncontended"


def test_the_wrapper_never_breaks_a_turn_when_coordination_fails(tmp_path, monkeypatch):
    coord = _load()
    calls = []

    def original(self, query, session_id=""):
        calls.append(query)
        return "ok"

    wrapped = coord._prefetch_all(original)

    class Manager:
        _home_key = str(tmp_path)

    monkeypatch.setattr(coord, "wait_for_voice", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert wrapped(Manager(), "q") == "ok" and calls == ["q"]


def test_install_wraps_memory_manager_prefetch_and_uninstall_restores_it(tmp_path, monkeypatch):
    import sys
    import types

    coord = _load()
    calls = []

    class MemoryManager:
        def prefetch_all(self, query, *, session_id=""):
            calls.append(query)
            return "turn recall"

    module = types.ModuleType("agent.memory_manager")
    module.MemoryManager = MemoryManager
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.memory_manager", module)
    monkeypatch.delitem(sys.modules, coord.ON_DUTY, raising=False)

    own = MemoryManager.prefetch_all
    assert coord.install() is True
    assert coord.install() is True
    assert MemoryManager.prefetch_all is not own

    marker = coord.begin(tmp_path)
    manager = MemoryManager()
    manager._home_key = str(tmp_path)
    result = {}
    turn = threading.Thread(target=lambda: result.update(value=manager.prefetch_all("q", session_id="chat")))
    turn.start()
    time.sleep(.08)
    assert calls == [], "the installed hook waits while the voice recall runs"
    coord.end(marker)
    turn.join(2)
    assert result["value"] == "turn recall" and calls == ["q"]

    coord.uninstall()
    assert MemoryManager.prefetch_all is own


def test_voice_and_room_guards_install_and_uninstall_together(monkeypatch):
    import sys
    import types

    coord = _load()
    room = importlib.util.spec_from_file_location("conduit_room_memory_for_voice_test", ROOT / "room_memory.py")
    room_module = importlib.util.module_from_spec(room)
    room.loader.exec_module(room_module)

    calls = []

    class MemoryManager:
        def prefetch_all(self, query, *, session_id=""):
            calls.append(query)
            return "turn recall"

    module = types.ModuleType("agent.memory_manager")
    module.MemoryManager = MemoryManager
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.memory_manager", module)
    monkeypatch.delitem(sys.modules, coord.ON_DUTY, raising=False)
    monkeypatch.delitem(sys.modules, room_module.ON_DUTY, raising=False)

    own = MemoryManager.prefetch_all
    assert coord.install() and room_module.install()
    assert MemoryManager.prefetch_all is not own
    room_module.uninstall()
    assert MemoryManager.prefetch_all is not own, "the voice wrapper stays until it uninstalls"
    coord.uninstall()
    assert MemoryManager.prefetch_all is own


def test_two_loads_keep_the_earlier_room_guard_when_the_newer_unloads(monkeypatch):
    import sys
    import types

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    calls = []

    class MemoryManager:
        def prefetch_all(self, query, *, session_id=""):
            calls.append(query)
            return "turn recall"

    module = types.ModuleType("agent.memory_manager")
    module.MemoryManager = MemoryManager
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.memory_manager", module)

    voice1 = load("conduit_voice_coord_load1", ROOT / "voice_recall_coord.py")
    room1 = load("conduit_room_memory_load1", ROOT / "room_memory.py")
    voice2 = load("conduit_voice_coord_load2", ROOT / "voice_recall_coord.py")
    room2 = load("conduit_room_memory_load2", ROOT / "room_memory.py")
    monkeypatch.delitem(sys.modules, voice1.ON_DUTY, raising=False)
    monkeypatch.delitem(sys.modules, room1.ON_DUTY, raising=False)

    own = MemoryManager.prefetch_all
    assert voice1.install() and room1.install()
    first_room_guard = MemoryManager.prefetch_all
    assert first_room_guard is not own
    assert voice2.install() and room2.install()
    assert MemoryManager.prefetch_all is not first_room_guard

    # Newer profile unloads first, in _unload's order: room then voice.
    room2.uninstall()
    voice2.uninstall()
    assert MemoryManager.prefetch_all is first_room_guard, \
        "the earlier load's room-memory guard must stay on prefetch_all"

    room1.uninstall()
    voice1.uninstall()
    assert MemoryManager.prefetch_all is own
