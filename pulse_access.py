"""What Pulse lost sight of.

Pulse reads the phone's calendar and reminders, and with Where you are on,
where the user is. When the phone stops syncing them, Pulse keeps working
from what it had, and nothing said so: a moved meeting or a new reminder
never reached it (Eric, 2026-12-17, from Ruby for Hermes: "if she stops
checking because she lost access, I want to know").

``lost`` lists each source still shared that hasn't synced in STALE_S, for
the Pulse screen's banner (the feed's ``lost_access``), which the apps word
themselves. A source the user turned off, or paused, is their choice and
never listed; nor is anything while Pulse is off.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import pulse_places as places

logger = logging.getLogger(__name__)

# How long a shared source may go without syncing before the screen says so:
# two days, so a phone left a day without Conduit opening doesn't warn.
STALE_S = 48 * 3600.0
PHONE, LOCATION = "phone", "location"
# What the phone shares, as the feed names it.
PHONE_NEEDS = (("events", "calendar"), ("reminders", "reminders"))


def _seen(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def phone(home: Path, now: float) -> dict[str, Any] | None:
    """The phone's calendar and reminders, when the device sharing them
    last synced over STALE_S ago: {"source": PHONE, "device", "since",
    "what": ["calendar", "reminders"]}; None otherwise."""
    try:
        from .phone_store import store_for

        found = store_for(home)[0]
        if not found.exists():
            return None
        stale: dict[str, Any] = {}
        for need, word in PHONE_NEEDS:
            with found.reader(need) as opened:
                if opened is None:
                    continue
                _, device = opened
                seen = _seen(device.get("last_seen"))
                if seen is None or now - seen < STALE_S:
                    continue
                entry = stale.setdefault(device["id"], {"source": PHONE, "device": device.get("name") or "",
                                                        "since": seen, "what": []})
                entry["what"].append(word)
    except Exception:  # noqa: BLE001 — nothing said when it can't tell
        logger.debug("conduit_push: Pulse couldn't read the phone sync's age", exc_info=True)
        return None
    # The device that shares the most; the newest of them when two share alike.
    return max(stale.values(), key=lambda entry: (len(entry["what"]), entry["since"]), default=None)


def location(pulse_store: Any, home: Path, now: float) -> dict[str, Any] | None:
    """Where the user is, with Where you are on and the phone sharing it in
    the background (not paused), when that phone last synced over STALE_S
    ago: {"source": LOCATION, "device", "since"}; None otherwise."""
    if not places.on(pulse_store):
        return None
    found = places.view(Path(home))
    if not places.background(found, now):
        return None
    seen = _seen((found or {}).get("last_sync"))
    if seen is None or now - seen < STALE_S:
        return None
    return {"source": LOCATION, "device": (found or {}).get("device_name") or "", "since": seen}


def lost(pulse_store: Any, home: Path | None, now: float) -> list[dict[str, Any]]:
    """Every source Pulse lost sight of, the phone's first; none while
    Pulse is off or with no home to read."""
    if home is None or not pulse_store.get("enabled"):
        return []
    return [entry for entry in (phone(Path(home), now), location(pulse_store, Path(home), now)) if entry]
