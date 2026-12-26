"""A chat that waits on a compaction says so, whichever context engine runs it.

Hermes tells its clients when an automatic compaction starts, and both Conduit
apps then show "Compressing…" by the message box until it's over. A context
engine plugin can keep that line back (``emit_automatic_compaction_status``),
and LCM-X does, counting its compactions as silent upkeep. But the reply waits
for them: Herta's Bot Chat sat for up to three minutes at a time with nothing
on screen, and looked stuck (Eric, 2026-12-26).

``install`` wraps the function that asks the engine for the line, reached by
name in ``agent.conversation_compression``, where a compaction that runs is
announced. When the engine has nothing to say, Hermes' own line goes out, word
for word: Hermes keeps that wording out of the messaging chats it answers
(``_TELEGRAM_NOISY_STATUS_RE``). A line of the engine's own stands.
"""

from __future__ import annotations

import functools
import importlib
import logging
import threading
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

COMPRESSION = "agent.conversation_compression"
FUNCTION = "automatic_compaction_status_message"
_GUARD_FLAG = "__conduit_compacting_shown__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_compacting_shown_guards"

_lock = threading.Lock()
# Hermes' compression module, its own function, and this load's guard.
_installed: Optional[tuple[Any, Callable[..., Any], Callable[..., Any]]] = None


def _guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def status(*args: Any, **context: Any) -> Any:
        # The default is Hermes' own object: its type marks it as progress (CompactionProgressText).
        return own(*args, **context) or context.get("default_message")

    functools.update_wrapper(status, own)
    setattr(status, _GUARD_FLAG, True)
    return status


def install() -> bool:
    """Puts the guard on Hermes' function, once per process. False when this
    Hermes has none, where a silent engine's compactions stay unseen."""
    global _installed
    with _lock:
        if _installed is not None:
            return True
        try:
            compression = importlib.import_module(COMPRESSION)
        except Exception:  # noqa: BLE001 - not in Hermes' process (tests, the relay), or an older Hermes
            logger.debug("conduit_push: no Hermes compaction status to guard", exc_info=True)
            return False
        own = getattr(compression, FUNCTION, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.info("conduit_push: this Hermes has no %s, so a silent engine's compactions don't show", FUNCTION)
            return False
        guard = _guard(own)
        on_duty.put_on(ON_DUTY, compression, FUNCTION, guard)
        _installed = (compression, own, guard)
        return True


def uninstall() -> None:
    """Takes this load's guard off duty (the plugin unloads): another load's
    takes over, else Hermes' own function goes back (on_duty)."""
    global _installed
    with _lock:
        installed, _installed = _installed, None
        if installed is not None:
            compression, own, guard = installed
            on_duty.hand_back(ON_DUTY, compression, FUNCTION, own, guard)
