"""Every wrapper the plugin puts on Hermes stays on duty as long as any load of the plugin does.

A gateway that serves several profiles loads the plugin once for each (``hermes_plugins.conduit_push``, then
``hermes_plugins.conduit_push__home_<digest>``), all in one process, and they wrap the same Hermes functions.
Each load's ``install()`` finds Hermes' own function under whatever an earlier load put on and wraps it, so the
newest load's wrapper is the one on Hermes. When one profile's load unloads (a disable, an update, its home
moved) and its wrapper is the one on duty, the newest wrapper another load still has around the same Hermes
function takes its place; Hermes' own goes back only when no load is left. Before, that load put Hermes' own
back for the whole process, and every other profile ran unguarded until the gateway restarted (notifier#1175,
notifier#1196).

Each feature keeps its list outside the plugin's modules, in ``sys.modules`` under a name of its own, so every
load of the plugin, and of the module on its own, shares it. A list holds ``(owner, wrapper)``: the module or
class the wrapper was put on, and the wrapper, whose ``__wrapped__`` is Hermes' own function.
"""

from __future__ import annotations

import sys
import threading
import types
from typing import Any, Callable


def holder(name: str) -> tuple[Any, list]:
    """``(lock, wrappers)`` for the feature called *name*, one pair for the process. The holder goes up with
    both already on it, so two loads on the process's first use share one list."""
    fresh = types.ModuleType(name)
    fresh.lock, fresh.wrappers = threading.Lock(), []
    held = sys.modules.setdefault(name, fresh)
    if held is fresh or (isinstance(getattr(held, "wrappers", None), list) and getattr(held, "lock", None) is not None):
        return held.lock, held.wrappers
    # An older load's holder may lack one of the pair: add what's missing, keeping wrappers already on duty, under
    # one lock for the process, so two loads arming it at once get the same lock and list.
    with _arming_lock():
        if not isinstance(getattr(held, "wrappers", None), list):
            held.wrappers = fresh.wrappers
        if getattr(held, "lock", None) is None:
            held.lock = fresh.lock
        return held.lock, held.wrappers


_ARMING = "conduit_push_on_duty_arming"


def _arming_lock() -> Any:
    """The process's one lock for arming an older load's holder, put up in one step like a holder."""
    fresh = types.ModuleType(_ARMING)
    fresh.lock = threading.Lock()
    return sys.modules.setdefault(_ARMING, fresh).lock


def put_on(name: str, owner: Any, attribute: str, wrapper: Callable[..., Any]) -> None:
    """Puts *wrapper* on ``owner.attribute`` and on the feature's list of wrappers on duty."""
    lock, wrappers = holder(name)
    with lock:
        wrappers.append((owner, wrapper))
        setattr(owner, attribute, wrapper)


def hand_back(name: str, owner: Any, attribute: str, own: Callable[..., Any], wrapper: Callable[..., Any]) -> None:
    """Takes *wrapper* off duty. When it is the one on ``owner.attribute``, the newest wrapper another load still
    has on duty there, around the same Hermes function *own*, takes its place, else *own* goes back. One left
    from a module Hermes has since replaced, or around another function, never does: it would call the old one.
    A wrapper another load has put on since is left to that load."""
    lock, wrappers = holder(name)
    with lock:
        wrappers[:] = [entry for entry in wrappers
                       if not (isinstance(entry, tuple) and len(entry) == 2 and entry[1] is wrapper)]
        if vars(owner).get(attribute) is wrapper:
            heirs = [held for entry in wrappers if isinstance(entry, tuple) and len(entry) == 2
                     for put_on_owner, held in [entry]
                     if put_on_owner is owner and getattr(held, "__wrapped__", None) is own]
            setattr(owner, attribute, heirs[-1] if heirs else own)
