"""Hermes never parses this plugin's code to ask whether it is a memory provider.

Hermes lists the memory providers it can offer by looking at every plugin
folder (``plugins.memory._iter_provider_dirs``), and since 2026-10-09
("detect providers past the first 8 KB of __init__.py") a folder whose
``__init__.py`` doesn't name the contract in its first 8 KB has every
top-level module parsed with ``ast`` (``_defines_memory_provider``), on
every look, with nothing kept between looks. The dashboard looks each time
it builds its plugins hub (``_merged_plugins_hub``, kept for 5 s), and this
plugin is over a hundred modules, about 3.5 MB of Python: parsing them made
each build about 5 s of CPU on a server and minutes on a phone, enough to
stall the dashboard's event loop and drop its sockets (hermes-conduit#1931,
Hermes under Termux). This plugin is never a memory provider, so the plugin
answers that for its own folder and leaves every other folder to Hermes.

Each load of the plugin counts its folder in one shared tally for the whole
process, kept outside this module, and puts its guard on duty through
``on_duty``. A second copy (another profile's, a reload, a symlinked profile
copy that resolves to the same folder) is answered too; when one load unloads,
``on_duty.hand_back`` hands Hermes' function to another still-loaded copy's
guard instead of leaving the unloaded guard pinned, and Hermes' own function
goes back only when the last loaded copy unloads.
"""

from __future__ import annotations

import functools
import importlib
import logging
import sys
import threading
import types
from pathlib import Path
from typing import Any, Callable, Optional

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

MODULE = "plugins.memory"
FUNCTION = "_defines_memory_provider"
_GUARD_FLAG = "__conduit_not_a_memory_provider__"
_SHARED = "conduit_push_memory_scan"
ON_DUTY = "conduit_push_memory_scan_guards"
HERE = Path(__file__).resolve().parent

# Hermes' memory module, its own function, and this load's guard; and the folder counted in the tally.
_installed: Optional[tuple[Any, Callable[..., Any], Callable[..., Any]]] = None
_counted_folder: Optional[str] = None


def _shared_state() -> tuple[Any, dict[str, int]]:
    """``(lock, tally)`` for loaded copies' folders, one pair for the process."""
    fresh = types.ModuleType(_SHARED)
    fresh.lock, fresh.tally = threading.Lock(), {}
    holder = sys.modules.setdefault(_SHARED, fresh)
    if holder is fresh or (isinstance(getattr(holder, "tally", None), dict)
                           and getattr(holder, "lock", None) is not None):
        return holder.lock, holder.tally
    with on_duty._arming_lock():
        if not isinstance(getattr(holder, "tally", None), dict):
            holder.tally = fresh.tally
        if getattr(holder, "lock", None) is None:
            holder.lock = fresh.lock
        return holder.lock, holder.tally


def _own_folders() -> dict[str, int]:
    """Each loaded copy's folder, with how many loaded copies resolve to it."""
    return _shared_state()[1]


def _is_own(path: Any) -> bool:
    try:
        resolved = str(Path(path).resolve())
        lock, folders = _shared_state()
        with lock:
            return folders.get(resolved, 0) > 0
    except (OSError, TypeError, ValueError, RuntimeError):
        return False


def _guard(original: Callable[..., Any]) -> Callable[..., Any]:
    # Hands on whatever Hermes passes, so a change to the signature upstream
    # still reaches Hermes' own function; the folder is its first argument.
    def defines_memory_provider(*args: Any, **kwargs: Any) -> Any:
        if args and _is_own(args[0]):
            return False
        return original(*args, **kwargs)

    functools.update_wrapper(defines_memory_provider, original)
    setattr(defines_memory_provider, _GUARD_FLAG, True)
    return defines_memory_provider


def install() -> bool:
    """Adds this plugin's folder to those Hermes doesn't parse, and puts this
    load's guard on duty via ``on_duty``. False when this Hermes has no such
    parse (an older one only reads the first 8 KB, which is cheap)."""
    global _installed, _counted_folder
    lock, folders = _shared_state()
    with lock:
        if _installed is not None:
            return True
        try:
            memory = importlib.import_module(MODULE)
        except Exception:  # noqa: BLE001 - no Hermes memory plugins here (tests)
            logger.debug("conduit_push: no Hermes memory provider discovery to guard", exc_info=True)
            return False
        own = getattr(memory, FUNCTION, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            # Hermes before 0.21.7 has none and doesn't parse; a later one that
            # parses under another name would parse the plugin again.
            logger.info("conduit_push: Hermes' memory provider discovery has no %s to answer for the plugin; a "
                        "Hermes that parses plugins under another name parses this one on each listing", FUNCTION)
            return False
        folder = str(HERE)
        guard = _guard(own)
        folders[folder] = folders.get(folder, 0) + 1
        _counted_folder = folder
        try:
            on_duty.put_on(ON_DUTY, memory, FUNCTION, guard)
        except BaseException:
            left = folders.get(folder, 0) - 1
            if left > 0:
                folders[folder] = left
            else:
                folders.pop(folder, None)
            _counted_folder = None
            raise
        _installed = (memory, own, guard)
        return True


def uninstall() -> None:
    """Takes this plugin's folder off (the plugin unloads) and takes this
    load's guard off duty: another still-loaded copy's guard takes over, else
    Hermes' own function goes back (on_duty)."""
    global _installed, _counted_folder
    lock, folders = _shared_state()
    with lock:
        if _counted_folder is not None:
            left = folders.get(_counted_folder, 0) - 1
            if left > 0:
                folders[_counted_folder] = left
            else:
                folders.pop(_counted_folder, None)
            _counted_folder = None
        installed, _installed = _installed, None
        if installed is not None:
            memory, own, guard = installed
            on_duty.hand_back(ON_DUTY, memory, FUNCTION, own, guard)
