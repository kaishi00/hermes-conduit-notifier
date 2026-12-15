"""Whether a Conduit uses this profile: the check behind tools that only
Conduit can act on (notifier#1476).

A tool Hermes offers costs its schema on every request (or a catalog line
under Tool Search), so a tool that does nothing without Conduit is offered
only once a Conduit is here: paired with the relay (client.load_state), or a
Conduit, the desktop app included, that can't pair has exchanged prompts and
cards with this profile in the last 30 days (present_store). Never raises: Hermes calls a tool's
check on every turn.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("hermes.plugins.conduit_push")


def available() -> bool:
    try:
        from . import client

        if client.load_state() is not None:
            return True
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: couldn't read the pairing", exc_info=True)
    try:
        from hermes_constants import get_hermes_home

        from .present_store import PresentStore

        return PresentStore(get_hermes_home()).used_recently()
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: couldn't read Conduit's devices", exc_info=True)
        return False
