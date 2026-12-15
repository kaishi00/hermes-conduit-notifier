"""A bot's line said through its pet (Hermes' pets, petdex), for Conduit (pets stage 2, Eric 2026-12-14).

Hermes keeps a pet per profile (``display.pet``) and Conduit draws it: the
floating pet on the desktop, a small one beside the working line on the
phone. With ``conduit_pet_say`` (pet_say_tool.py) the bot puts a short line
in its pet's speech bubble there, a few seconds long: an aside while it works,
never its reply.

The tool runs in the gateway and Conduit reads the line from the dashboard
(GET /pet-said), so the line is kept per Hermes home in
``conduit-pet-said.json``: the newest one only, with when it stops showing. A
line past its time reads as none.

Standalone (no imports from the plugin package): the dashboard loads it from
its file, the plugin imports it.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

FILE_NAME = "conduit-pet-said.json"
# One sentence in a bubble.
TEXT_MAX = 140
TONES = ("info", "wait", "error", "success")
SECONDS_DEFAULT = 20
SECONDS_MIN = 5
SECONDS_MAX = 120


class PetSayError(ValueError):
    pass


def clean_text(value: Any) -> str:
    """The line as the bubble shows it: one line of plain text, TEXT_MAX characters at most."""
    if not isinstance(value, str):
        raise PetSayError("text is the line to say.")
    text = " ".join(value.split())
    if not text:
        raise PetSayError("text is the line to say.")
    if len(text) > TEXT_MAX:
        raise PetSayError(f"text is one short sentence, {TEXT_MAX} characters at most.")
    return text


def say(home: Any, text: Any, *, tone: Any = None, seconds: Any = None, now: float | None = None) -> dict[str, Any]:
    """Keeps the line as the pet's newest in ``home`` and answers it as read back."""
    line_text = clean_text(text)
    if tone is not None and tone not in TONES:
        raise PetSayError(f"tone is one of: {', '.join(TONES)}.")
    if seconds is None:
        seconds = SECONDS_DEFAULT
    number = _number(seconds)
    if number is None:
        raise PetSayError(f"seconds is {SECONDS_MIN} to {SECONDS_MAX}.")
    seconds = min(SECONDS_MAX, max(SECONDS_MIN, number))
    at = time.time() if now is None else now
    line: dict[str, Any] = {"id": uuid.uuid4().hex, "text": line_text, "at": at, "until": at + seconds}
    if tone:
        line["tone"] = tone
    _write(Path(home) / FILE_NAME, json.dumps(line, ensure_ascii=False, separators=(",", ":")))
    return line


def read(home: Any, *, now: float | None = None) -> dict[str, Any] | None:
    """The pet's line in ``home`` while it shows: ``id``, ``text``, ``tone`` (when it has one), ``at`` and ``until``
    (Unix seconds). Anything unreadable, or a line past its time, is none."""
    try:
        raw = json.loads((Path(home) / FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    text, line_id = raw.get("text"), raw.get("id")
    at, until = _number(raw.get("at")), _number(raw.get("until"))
    if not isinstance(text, str) or not text or not isinstance(line_id, str) or not line_id or at is None or until is None:
        return None
    current = time.time() if now is None else now
    if not at - 60 <= current < until or until - at > SECONDS_MAX + 1:
        return None
    line: dict[str, Any] = {"id": line_id, "text": text[:TEXT_MAX], "at": at, "until": until}
    if raw.get("tone") in TONES:
        line["tone"] = raw["tone"]
    return line


def _number(value: Any) -> float | None:
    # A finite number, else none: an int too big for a float raises OverflowError rather than reading as infinite.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _write(path: Path, body: str) -> None:
    # A fresh, private (0600) temp file of its own, never one already there.
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{FILE_NAME}.", suffix=".tmp")
    try:
        try:
            handle = os.fdopen(descriptor, "w", encoding="utf-8")
        except BaseException:
            os.close(descriptor)
            raise
        with handle:
            handle.write(body)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
