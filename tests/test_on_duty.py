"""Every wrapper the plugin puts on Hermes stays on duty while any load of the plugin does (on_duty,
notifier#1175, notifier#1196)."""
import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NAME = "conduit_push_on_duty_test_wrappers"


def _load():
    spec = importlib.util.spec_from_file_location("conduit_push_on_duty_under_test", ROOT / "on_duty.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


on_duty = _load()


@pytest.fixture(autouse=True)
def fresh_list(monkeypatch):
    monkeypatch.delitem(sys.modules, NAME, raising=False)


def own(*args):
    return "hermes"


def _guard(around):
    def guard(*args):
        return "guarded"
    guard.__wrapped__ = around
    return guard


def _hermes():
    module = types.ModuleType("hermes_stand_in")
    module.function = own
    return module


def test_the_load_that_goes_hands_hermes_to_the_one_before_it():
    hermes = _hermes()
    first, second, third = _guard(own), _guard(own), _guard(own)
    for guard in (first, second, third):
        on_duty.put_on(NAME, hermes, "function", guard)
    assert hermes.function is third
    on_duty.hand_back(NAME, hermes, "function", own, second)  # one not on duty goes quietly
    assert hermes.function is third
    on_duty.hand_back(NAME, hermes, "function", own, third)
    assert hermes.function is first
    on_duty.hand_back(NAME, hermes, "function", own, first)
    assert hermes.function is own


def test_a_wrapper_around_a_function_hermes_replaced_is_never_handed_back():
    hermes = _hermes()
    stale = _guard(own)
    on_duty.put_on(NAME, hermes, "function", stale)

    def replaced(*args):
        return "new hermes"

    hermes.function = replaced
    newer = _guard(replaced)
    on_duty.put_on(NAME, hermes, "function", newer)
    on_duty.hand_back(NAME, hermes, "function", replaced, newer)
    assert hermes.function is replaced


def test_a_wrapper_another_load_put_on_since_is_left_to_it():
    hermes = _hermes()
    mine = _guard(own)
    on_duty.put_on(NAME, hermes, "function", mine)
    theirs = _guard(own)
    hermes.function = theirs  # an older plugin that keeps no list
    on_duty.hand_back(NAME, hermes, "function", own, mine)
    assert hermes.function is theirs


def test_a_class_attribute_is_handed_back_too():
    class Runtime:
        method = own

    first, second = _guard(own), _guard(own)
    on_duty.put_on(NAME, Runtime, "method", first)
    on_duty.put_on(NAME, Runtime, "method", second)
    on_duty.hand_back(NAME, Runtime, "method", own, second)
    assert vars(Runtime)["method"] is first


def test_two_loads_on_first_use_share_one_list():
    # The holder goes up with its lock and list already on it.
    first = on_duty.holder(NAME)
    assert _load().holder(NAME)[1] is first[1] and on_duty.holder(NAME)[0] is first[0]


def test_a_holder_without_its_lock_keeps_the_wrappers_on_duty():
    hermes = _hermes()
    on_duty.put_on(NAME, hermes, "function", _guard(own))
    held = list(sys.modules[NAME].wrappers)
    del sys.modules[NAME].lock
    lock, wrappers = on_duty.holder(NAME)
    assert wrappers == held and lock is not None



def test_loads_arming_an_older_holder_at_once_share_its_lock_and_list():
    import threading

    held = types.ModuleType(NAME)  # an older load's holder, with neither
    sys.modules[NAME] = held
    start, got = threading.Barrier(8), []

    def arm():
        start.wait()
        got.append(on_duty.holder(NAME))

    threads = [threading.Thread(target=arm) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({id(lock) for lock, _ in got}) == 1 and len({id(wrappers) for _, wrappers in got}) == 1

# memory_scan keeps a count of loaded copies instead, and restores Hermes' own only when the last one goes.
COUNTED = {"memory_scan.py"}


@pytest.mark.parametrize("path", sorted(path.name for path in ROOT.glob("*.py")
                                        if "_GUARD_FLAG" in path.read_text(encoding="utf-8")))
def test_every_wrapper_the_plugin_puts_on_hermes_goes_through_the_list(path):
    if path in COUNTED:
        pytest.skip("counts its loads")
    text = (ROOT / path).read_text(encoding="utf-8")
    assert "on_duty.put_on(" in text and "on_duty.hand_back(" in text, (
        f"{path} wraps Hermes: put the wrapper on with on_duty.put_on and take it off with on_duty.hand_back, "
        "so one profile's unload leaves the others guarded (notifier#1196)")
    uninstall = text[text.index("\ndef uninstall"):]
    after = re.search(r"\n\S", uninstall[1:])
    uninstall = uninstall[:after.start() + 1] if after else uninstall
    assert not re.search(r"setattr\([^)]*\bown\)|= own$", uninstall, re.M), f"{path}'s uninstall puts Hermes' own back itself; use on_duty.hand_back"
