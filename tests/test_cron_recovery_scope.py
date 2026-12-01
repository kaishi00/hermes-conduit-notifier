"""A cron run Hermes recovers is delivered inside its profile's secrets (cron_recovery_scope)."""
import contextlib
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def scope(monkeypatch):
    """cron_recovery_scope, loaded fresh, beside stand-ins for Hermes' cron
    scheduler (its fire scope) and authority (its recovery); the
    upstream suite holds the real ones to it (upstream/test_cron_recovery_scope.py)."""
    events = []
    scheduler = types.ModuleType("cron.scheduler")

    @contextlib.contextmanager
    def fire_scope():
        events.append("scope on")
        try:
            yield
        finally:
            events.append("scope off")

    scheduler._fire_secret_scope = fire_scope
    authority = types.ModuleType("cron.scheduler_authority")

    def reconcile_pending(*, allow_connect=True):
        events.append(("reconcile", allow_connect))
        return "booked"

    authority.reconcile_pending = reconcile_pending
    cron = types.ModuleType("cron")
    cron.scheduler, cron.scheduler_authority = scheduler, authority
    monkeypatch.setitem(sys.modules, "cron", cron)
    monkeypatch.setitem(sys.modules, "cron.scheduler", scheduler)
    monkeypatch.setitem(sys.modules, "cron.scheduler_authority", authority)
    spec = importlib.util.spec_from_file_location("conduit_push_cron_recovery_scope_test", ROOT / "cron_recovery_scope.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.scheduler, module.authority, module.events = scheduler, authority, events
    yield module
    module.uninstall()


def test_the_recovery_runs_inside_the_fire_scope(scope):
    assert scope.install()
    assert scope.authority.reconcile_pending(allow_connect=False) == "booked"
    assert scope.events == ["scope on", ("reconcile", False), "scope off"]


def test_the_scope_comes_off_when_the_recovery_raises(scope):
    def fails(**_):
        scope.events.append("reconcile")
        raise RuntimeError("tick failed")

    scope.authority.reconcile_pending = fails
    assert scope.install()
    with pytest.raises(RuntimeError):
        scope.authority.reconcile_pending()
    assert scope.events == ["scope on", "reconcile", "scope off"]


def test_no_scope_to_install_leaves_hermes_own(scope):
    @contextlib.contextmanager
    def broken():
        raise OSError("no profile home")
        yield

    scope.scheduler._fire_secret_scope = broken
    assert scope.install()
    assert scope.authority.reconcile_pending() == "booked"
    assert scope.events == [("reconcile", True)]


def test_a_hermes_without_the_scope_is_left_alone(scope):
    del scope.scheduler._fire_secret_scope
    own = scope.authority.reconcile_pending
    assert not scope.install()
    assert scope.authority.reconcile_pending is own


def test_installed_once_and_put_back(scope):
    own = scope.authority.reconcile_pending
    assert scope.install() and scope.install()
    guard = scope.authority.reconcile_pending
    assert guard is not own and guard.__wrapped__ is own
    scope.uninstall()
    assert scope.authority.reconcile_pending is own


def test_a_guard_an_earlier_load_left_wraps_hermes_own(scope):
    own = scope.authority.reconcile_pending
    assert scope.install()
    scope._installed.clear()  # an earlier load that never unloaded
    assert scope.install()
    assert scope.authority.reconcile_pending.__wrapped__ is own


def test_a_scope_that_wont_go_on_warns_once_and_leaves_hermes_recovery(scope, caplog):
    def broken():
        raise OSError("home unreadable")

    scope.scheduler._fire_secret_scope = broken
    assert scope.install()
    with caplog.at_level("DEBUG", logger=scope.logger.name):
        assert scope.authority.reconcile_pending() == "booked"
        assert scope.authority.reconcile_pending() == "booked"
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "unscoped" in warnings[0].getMessage()
    assert scope.events == [("reconcile", True), ("reconcile", True)]


def test_a_reload_warns_again(scope, caplog):
    # notifier#1182: an unload and reload in the same process starts the warn-once over.
    def broken():
        raise OSError("home unreadable")

    scope.scheduler._fire_secret_scope = broken
    assert scope.install()
    with caplog.at_level("DEBUG", logger=scope.logger.name):
        scope.authority.reconcile_pending()
        scope.uninstall()
        assert scope.install()
        scope.authority.reconcile_pending()
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2


def _another_load():
    spec = importlib.util.spec_from_file_location("conduit_push_cron_recovery_scope_other", ROOT / "cron_recovery_scope.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_another_profiles_unload_leaves_this_loads_scope_on(scope):
    # notifier#1196: a gateway serving two profiles loads the plugin twice; the later load unloading put
    # Hermes' own back for both, and recovered runs went out unscoped until a restart.
    own = scope.authority.reconcile_pending
    assert scope.install()
    other = _another_load()
    assert other.install()
    other.uninstall()
    assert scope.authority.reconcile_pending is not own
    assert scope.authority.reconcile_pending() == "booked"
    assert scope.events == ["scope on", ("reconcile", True), "scope off"]
    scope.uninstall()
    assert scope.authority.reconcile_pending is own
