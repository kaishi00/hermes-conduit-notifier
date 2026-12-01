"""A cron run Hermes recovers is delivered inside its profile's secrets.

When a cron run's process ends before it records the run finished, Hermes
picks the run up again on every scheduler tick (cron/scheduler_authority.py,
``reconcile_pending``) and delivers its result there. The ordinary run
installs the profile's secret scope for the run and its delivery
(cron/scheduler.py, ``_fire_secret_scope``); the recovery doesn't. On a
gateway that serves profiles (multiplexing), the delivery's first secret
read, a home channel's ``MATRIX_HOME_ROOM`` say, raises UnscopedSecretError.
The recovery logs "Cron receipt recovery deferred" and keeps the run for the
next tick, so it fails again every minute, for good (a manual run of a job on
Eric's server, 2026-11-26, about 3,500 times in three days).

So the recovery runs inside the same scope an ordinary run has, for the same
home, and the run it picks up is delivered and booked once, as Hermes meant.
"""

from __future__ import annotations

import functools
import importlib
import logging
import threading
from typing import Any, Callable

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

AUTHORITY = "cron.scheduler_authority"
SCHEDULER = "cron.scheduler"
RECONCILE = "reconcile_pending"
SCOPE = "_fire_secret_scope"
_GUARD_FLAG = "__conduit_cron_recovery_scope__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_cron_recovery_scope_guards"

_lock = threading.Lock()
# (module, Hermes' own, the guard) once installed.
_installed: list[tuple[Any, Callable[..., Any], Callable[..., Any]]] = []
# The first time the scope can't be put on is a warning: the fix is off then.
_scope_warned = False


def _guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def reconcile(*args: Any, **kwargs: Any) -> Any:
        global _scope_warned
        try:
            scope = getattr(importlib.import_module(SCHEDULER), SCOPE)()
            scope.__enter__()
        except Exception:  # noqa: BLE001 - no scope to install: Hermes' own, as it is
            if not _scope_warned:
                _scope_warned = True
                logger.warning("conduit_push: couldn't put the cron secret scope on a recovered run; "
                               "Hermes recovers it unscoped", exc_info=True)
            else:
                logger.debug("conduit_push: couldn't install the cron secret scope for recovery", exc_info=True)
            return own(*args, **kwargs)
        try:
            return own(*args, **kwargs)
        finally:
            scope.__exit__(None, None, None)

    functools.update_wrapper(reconcile, own)
    setattr(reconcile, _GUARD_FLAG, True)
    return reconcile


def install() -> bool:
    """Puts the guard on, once per process. False when this Hermes has no
    such recovery or scope (or isn't here: the relay, tests, the CLI)."""
    global _scope_warned
    with _lock:
        if _installed:
            return True
        # A reload warns again the first time the scope can't go on (notifier#1182).
        _scope_warned = False
        try:
            authority = importlib.import_module(AUTHORITY)
            scheduler = importlib.import_module(SCHEDULER)
        except Exception:  # noqa: BLE001 - not in Hermes' process
            logger.debug("conduit_push: no Hermes cron scheduler to guard", exc_info=True)
            return False
        own = getattr(authority, RECONCILE, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own) or not callable(getattr(scheduler, SCOPE, None)):
            logger.info("conduit_push: this Hermes has no %s.%s or %s.%s; left as Hermes has it",
                        AUTHORITY, RECONCILE, SCHEDULER, SCOPE)
            return False
        guard = _guard(own)
        on_duty.put_on(ON_DUTY, authority, RECONCILE, guard)
        _installed.append((authority, own, guard))
        return True


def uninstall() -> None:
    """Takes this load's guard off duty (the plugin unloads): another load's
    takes over, else Hermes' own goes back (on_duty)."""
    with _lock:
        while _installed:
            module, own, guard = _installed.pop()
            on_duty.hand_back(ON_DUTY, module, RECONCILE, own, guard)
