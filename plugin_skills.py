"""Registers the plugin's skills with the line Hermes' skill index shows.

Hermes lists a plugin's skill in the system prompt by the ``description`` its
registration gives, not the one in its SKILL.md, so without one the model saw
a bare name and couldn't tell when to load it (issue 1868). The index cuts a
line at 60 characters (``skills.index_desc_limit``), so each says when to use
the skill within that; SKILL.md keeps its longer one.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

INDEX_LIMIT = 60


def register(ctx: Any, name: str, path: Any, description: str) -> None:
    """Registers the skill at ``path``, when this Hermes takes plugin skills;
    a failure is logged and leaves the rest of the plugin as it is."""
    if not hasattr(ctx, "register_skill"):
        return
    try:
        try:
            ctx.register_skill(name, path, description=description)
        except TypeError:
            # A Hermes whose skills took no description.
            ctx.register_skill(name, path)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: could not register the %s skill", name, exc_info=True)
