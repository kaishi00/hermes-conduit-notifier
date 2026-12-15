"""The bot says a short line through its pet in Conduit: the ``conduit_pet_say`` tool (pet_say.py).

Shown to the model only while a Conduit uses this profile (conduit_here) and
the bot has a pet (``display.pet.enabled`` in its profile's config), as
there's nothing to say it through otherwise.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

from hermes_constants import get_hermes_home

from . import pet_say

logger = logging.getLogger("hermes.plugins.conduit_push")

TOOL_NAME = "conduit_pet_say"
TOOLSET = "conduit"

DESCRIPTION = (
    "Say a short line through your pet, the little mascot Conduit shows for you. It shows in the pet's speech "
    "bubble in Conduit for desktop and beside your pet in Conduit on the user's phone, for a few seconds. Use it "
    "for a brief aside while you work (a heads-up, a status, a cheer), never instead of your reply: the user may "
    "not be looking. One sentence, at most once or twice a turn."
)

SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": f"The line, one sentence, {pet_say.TEXT_MAX} characters at most."},
            "tone": {"type": "string", "enum": list(pet_say.TONES),
                     "description": "info (default), wait (working on something), error or success."},
            "seconds": {"type": "number", "minimum": pet_say.SECONDS_MIN, "maximum": pet_say.SECONDS_MAX,
                        "description": f"How long it shows (default {pet_say.SECONDS_DEFAULT})."},
        },
        "required": ["text"],
    },
}


def register(ctx: Any, *, is_child: Callable[[Any], bool]) -> None:
    """Registers the tool, if this Hermes supports plugin tools."""
    if not hasattr(ctx, "register_tool"):
        return

    def handler(args: Any, session_id: Any = None, **_: Any) -> str:
        return handle(args, session_id=session_id, is_child=is_child)

    tool = {"name": TOOL_NAME, "toolset": TOOLSET, "schema": SCHEMA, "handler": handler, "check_fn": available}
    try:
        try:
            ctx.register_tool(**tool, description=SCHEMA["description"], emoji="🐾")
        except TypeError:
            ctx.register_tool(**tool)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: could not register %s", TOOL_NAME, exc_info=True)


def available(load: Callable[[], Any] | None = None) -> bool:
    """While a Conduit uses this profile and it has a pet turned on (Hermes' ``display.pet.enabled``)."""
    try:
        from . import conduit_here

        if not conduit_here.available():
            return False
        if load is None:
            from hermes_cli.config import load_config as load
        config = load() or {}
        display = config.get("display") if isinstance(config, dict) else None
        pet = display.get("pet") if isinstance(display, dict) else None
        return isinstance(pet, dict) and pet.get("enabled") is True
    except Exception:  # noqa: BLE001
        return False


def _answer(**fields: Any) -> str:
    return json.dumps(fields, ensure_ascii=False)


def handle(args: Any, *, session_id: Any = None, is_child: Callable[[Any], bool] = lambda _: False,
           home: Any = None, now: float | None = None) -> str:
    try:
        args = args if isinstance(args, dict) else {}
        session = session_id.strip() if isinstance(session_id, str) else ""
        # A subagent's words go to its parent, not to the user's screen. Asked with no session too: a fork's
        # execute_code call carries none, and is_child knows a fork by its context.
        if is_child(session):
            return _answer(ok=False, error="subagent",
                           note="Only the main conversation speaks through the pet. Report back instead.")
        line = pet_say.say(home if home is not None else get_hermes_home(), args.get("text"),
                           tone=args.get("tone"), seconds=args.get("seconds"), now=now)
        return _answer(ok=True, shown_for=round(line["until"] - line["at"]),
                       note="Your pet says it in Conduit. Don't repeat it in your reply.")
    except pet_say.PetSayError as error:
        return _answer(ok=False, error="invalid", note=str(error))
    except Exception:  # noqa: BLE001 — a tool must never raise
        logger.warning("conduit_pet_say failed", exc_info=True)
        return _answer(ok=False, error="unavailable", note="Your pet couldn't say it. Carry on without it.")
