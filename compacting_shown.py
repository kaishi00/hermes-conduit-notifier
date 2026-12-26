"""A chat that waits on a compaction says so, whichever context engine runs it.

Hermes tells its clients when an automatic compaction starts, and both Conduit
apps then show "Compressing…" by the message box until it's over. A context
engine plugin can keep that line back (``emit_automatic_compaction_status``),
and LCM-X does, counting its compactions as silent upkeep. But the reply waits
for them: Herta's Bot Chat sat for up to three minutes at a time with nothing
on screen, and looked stuck (Eric, 2026-12-26).

``install`` wraps the function that announces a compaction, reached by name in
``agent.conversation_compression``; every automatic one goes through it. When
the engine kept the line back, Hermes' own goes out, word for word: Hermes
leaves that wording out of the messaging chats it answers, unless the owner
asked for it (``compression.progress_notices``). A line of the engine's own
stands. The end is then always told too: Hermes says nothing when a pass left
the chat as it was, which is how LCM-X's catching up on old messages ends, and
"Compressing…" would stay until the model's first word.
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
FUNCTION = "_announce_compression_start"
_GUARD_FLAG = "__conduit_compacting_shown__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_compacting_shown_guards"

_lock = threading.Lock()
# Hermes' compression module, its own function, and this load's guard.
_installed: Optional[tuple[Any, Callable[..., Any], Callable[..., Any]]] = None


def _guard(own: Callable[..., Any], compression: Any) -> Callable[..., Any]:
    def announce(agent: Any, *args: Any, **options: Any) -> Any:
        lifecycle = own(agent, *args, **options)
        try:
            if not lifecycle.status_emitted:
                # Hermes' own object: its type marks it as progress (CompactionProgressText).
                agent._emit_status(compression.COMPACTION_STATUS)
                lifecycle.status_emitted = True
                lifecycle.complete = functools.partial(lifecycle.complete, force_terminal=True)
        except Exception:  # noqa: BLE001 - the compaction goes on, unseen as before
            logger.warning("conduit_push: couldn't show that a chat compacts", exc_info=True)
        return lifecycle

    functools.update_wrapper(announce, own)
    setattr(announce, _GUARD_FLAG, True)
    return announce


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
            logger.debug("conduit_push: no Hermes compaction to announce", exc_info=True)
            return False
        own = getattr(compression, FUNCTION, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.info("conduit_push: this Hermes has no %s, so a silent engine's compactions don't show", FUNCTION)
            return False
        guard = _guard(own, compression)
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
