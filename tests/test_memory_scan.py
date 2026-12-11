"""Hermes never parses the plugin's code to ask whether it is a memory
provider (memory_scan, hermes-conduit#1931)."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def scan(monkeypatch):
    """memory_scan, loaded fresh, beside a stand-in for Hermes' plugins.memory
    whose parse records the folders it was asked about
    (upstream/test_memory_scan.py holds the real one to it)."""
    memory = types.ModuleType("plugins.memory")
    asked = []

    def defines(path):
        asked.append(Path(path))
        return Path(path).name == "provider"

    memory._defines_memory_provider = defines
    plugins = types.ModuleType("plugins")
    plugins.memory = memory
    monkeypatch.setitem(sys.modules, "plugins", plugins)
    monkeypatch.setitem(sys.modules, "plugins.memory", memory)
    monkeypatch.delitem(sys.modules, "conduit_push_memory_scan", raising=False)
    monkeypatch.delitem(sys.modules, "conduit_push_memory_scan_guards", raising=False)
    loaded = []

    def load_copy(name="conduit_push_memory_scan_test"):
        spec = importlib.util.spec_from_file_location(name, ROOT / "memory_scan.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.memory, module.own, module.asked = memory, defines, asked
        loaded.append(module)
        return module

    module = load_copy()
    module.load_copy = load_copy
    yield module
    for copy in reversed(loaded):
        copy.uninstall()


def test_the_plugins_own_folder_is_not_parsed(scan, tmp_path):
    assert scan.install()
    check = scan.memory._defines_memory_provider
    assert check(ROOT) is False
    assert check(Path(str(ROOT) + "/.")) is False  # Hermes passes the folder as it lists it
    assert scan.asked == []
    # Every other folder is still Hermes' to judge.
    assert check(tmp_path / "provider") is True
    assert check(tmp_path / "other") is False
    assert scan.asked == [tmp_path / "provider", tmp_path / "other"]


def test_a_second_copy_adds_its_folder_to_the_one_guard(scan, tmp_path):
    assert scan.install()
    guard = scan.memory._defines_memory_provider
    copy_dir = tmp_path / "conduit_push"
    copy_dir.mkdir()
    second = scan.load_copy("conduit_push_memory_scan_test_2")
    second.HERE = copy_dir.resolve()
    assert second.install()
    # The second load wraps Hermes' own function, not the first load's guard.
    assert scan.memory._defines_memory_provider.__wrapped__ is scan.own
    assert scan.memory._defines_memory_provider is not guard
    assert scan.memory._defines_memory_provider(copy_dir) is False
    assert scan.memory._defines_memory_provider(ROOT) is False
    assert scan.asked == []


def test_the_later_copy_unloading_first_hands_back_to_earlier_guard(scan, tmp_path):
    assert scan.install()
    first_guard = scan.memory._defines_memory_provider
    copy_dir = tmp_path / "conduit_push"
    copy_dir.mkdir()
    second = scan.load_copy("conduit_push_memory_scan_test_2")
    second.HERE = copy_dir.resolve()
    assert second.install()
    second_guard = scan.memory._defines_memory_provider
    assert second_guard is not first_guard

    second.uninstall()  # the later copy unloads: earlier copy's guard takes over (no leaked second guard)
    assert scan.memory._defines_memory_provider is first_guard
    assert scan.memory._defines_memory_provider(ROOT) is False
    assert scan.asked == []
    # The unloaded copy's folder is Hermes' to judge again.
    scan.memory._defines_memory_provider(copy_dir)
    assert scan.asked == [copy_dir]

    scan.uninstall()  # the earlier copy unloads last: Hermes' own is back
    assert scan.memory._defines_memory_provider is scan.own


def test_a_copy_that_resolves_to_the_same_folder_unloading_first_leaves_the_other_guarded(scan):
    # A profile's symlinked copy resolves to the main install's folder.
    assert scan.install()
    first_guard = scan.memory._defines_memory_provider
    second = scan.load_copy("conduit_push_memory_scan_test_symlink")
    assert second.install()
    assert scan.memory._defines_memory_provider is not first_guard

    second.uninstall()
    assert scan.memory._defines_memory_provider is first_guard
    assert scan.memory._defines_memory_provider(ROOT) is False
    assert scan.asked == []

    scan.uninstall()
    assert scan.memory._defines_memory_provider is scan.own


def test_two_loads_share_the_same_tally_lock(scan):
    second = scan.load_copy("conduit_push_memory_scan_test_lock")
    assert scan._shared_state()[0] is second._shared_state()[0]
    assert scan._shared_state()[1] is second._shared_state()[1]


def test_unload_puts_hermes_own_back(scan):
    assert scan.install()
    scan.uninstall()
    assert scan.memory._defines_memory_provider is scan.own


def test_a_hermes_without_the_parse_is_left_alone(scan):
    del scan.memory._defines_memory_provider
    assert scan.install() is False
    assert not hasattr(scan.memory, "_defines_memory_provider")
