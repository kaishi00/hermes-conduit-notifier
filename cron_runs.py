"""Which turns are cron runs, and whether a run's push should go out.

Hermes runs every cron job as an agent turn with ``task_id``
``cron:<job id>:<execution>`` (cron/scheduler.py ``_CronRunScope``) and, on
the classic path, session id ``cron_<job id>_<YYYYmmdd_HHMMSS>``. A gateway-
owned run keeps the task id but has a ``local-…`` session id, so the task id
comes first.

A run stays quiet when:
- the user turned the job's notifications off in Conduit (cron_store), or
- its output is Hermes' silence marker by the cron rule: ``[SILENT]`` (or
  SILENT / NO_REPLY) as the whole reply, on its own first or last line, or
  opening the reply (``[SILENT] No changes``). Hermes doesn't deliver such a
  run anywhere else either. Chats keep Hermes' interactive rule, the marker
  as the whole reply (events.is_silent_response, the exact ``[SILENT]`` on
  a Hermes without it).
- on a delivered leg (the reply or the failure push of the run's own turn,
  not a background task's), the job delivers to a Bot Chat: the report or
  failure notice reaches the user through the Bot Chat (the note's push
  from cron_bot_chat.show, or the Bot Chat's own turn's reply when the bot
  acts on the report), so the run chat's push would be the second one
  (Eric, 2026-11-23, issue 1047: one notification per run, wherever the
  job delivers). Only the run's own turn, told by its task id: a follow-up
  the user asks in the run's chat later is a chat reply like any other,
  and nothing is delivered for it (issue 1053). The first two rules hold
  for the whole chat.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from hermes_constants import get_hermes_home

from .cron_store import CronStore, valid_job_id
from .events import is_silent_response

logger = logging.getLogger(__name__)

_TASK = re.compile(r"^cron:([^:]+):")
_SESSION = re.compile(r"^cron_(.+)_\d{8}_\d{6}\Z")
_FALLBACK_MARKERS = ("[silent]", "silent", "no_reply", "no reply")


def job_id(session_id: Any = None, task_id: Any = None) -> str | None:
    """The cron job a turn runs, or None for any other turn."""
    for pattern, value in ((_TASK, task_id), (_SESSION, session_id)):
        match = pattern.match(value) if isinstance(value, str) else None
        if match and valid_job_id(match.group(1)):
            return match.group(1)
    return None


def execution_id(task_id: Any) -> str | None:
    """Return the durable execution id from ``cron:<job>:<execution>``."""
    if not isinstance(task_id, str):
        return None
    match = _TASK.match(task_id)
    if not match:
        return None
    execution = task_id.rsplit(":", 1)[-1]
    return execution or None


def delivery_confirmed(task_id: Any) -> bool | None:
    """Return whether the cron report was delivered, or None while it is unsettled.

    The lifecycle hook runs before the scheduler performs the report delivery, so a
    continuable notification must wait for the execution ledger rather than opening
    an origin chat that may not contain the report yet.
    """
    execution = execution_id(task_id)
    if not execution:
        return False
    try:
        from cron.executions import FIRER_FINISHED_STATES, get_execution

        record = get_execution(execution)
    except Exception:  # noqa: BLE001 — notification fallback must never break a turn
        logger.debug("conduit_push: cron delivery state unavailable", exc_info=True)
        return False
    if not isinstance(record, dict) or record.get("status") not in FIRER_FINISHED_STATES:
        return None
    return record.get("delivery_outcome") == "delivered"


def is_silent(response: Any) -> bool:
    """Hermes' cron silence rule, from Hermes itself when it has one."""
    try:
        from gateway.response_filters import is_autonomous_silence_response
    except Exception:  # noqa: BLE001 — an older Hermes (the same rule, kept here), or a broken one
        return _fallback_silent(response)
    try:
        return bool(is_autonomous_silence_response(response))
    except Exception:  # noqa: BLE001 — a Hermes change must not cost the push
        logger.warning("conduit_push: Hermes silence check failed; using the plugin's copy", exc_info=True)
        return _fallback_silent(response)


def _fallback_silent(response: Any) -> bool:
    if is_silent_response(response):
        return True
    stripped = response.strip() if isinstance(response, str) else ""
    if not stripped:
        return False
    if stripped.casefold().startswith("[silent]"):
        return True
    lines = [line for line in stripped.splitlines() if line.strip()]
    return any(" ".join(line.split()).casefold() in _FALLBACK_MARKERS for line in (lines[0], lines[-1]))


def muted(job: str) -> bool:
    try:
        return CronStore(get_hermes_home()).is_muted(job)
    except Exception:  # noqa: BLE001 — unreadable: the push goes out
        logger.debug("conduit_push: cron notification setting unreadable", exc_info=True)
        return False


def _bot_chat_targets(deliver: Any) -> list[str]:
    """Every profile the delivery names for a Bot Chat ('' for the job's
    own), in its order; empty when the job doesn't deliver to a Bot Chat.
    All of them: Hermes' delivery loop reaches each, and the quiet rule
    asks whether any lands in this load's home."""
    parts = deliver if isinstance(deliver, (list, tuple)) else str(deliver or "").split(",")
    found = []
    for part in parts:
        text = str(part).strip()
        low = text.lower()
        if low == "bot-chat":
            found.append("")
        elif low.startswith("bot-chat:"):
            found.append(text[len("bot-chat:"):].strip())
    return found


def _job_deliver(job: str, failure: bool) -> Any:
    """The delivery targets Hermes holds for the job: its failure_deliver
    when one is set and the failure notice is on its way, else deliver.
    None when Hermes' job reader can't say (an older Hermes, a deleted
    job)."""
    try:
        from cron.jobs import get_job

        record = get_job(job)
    except Exception:  # noqa: BLE001 — a Hermes without the reader: pushes as before
        return None
    if not isinstance(record, dict):
        return None
    deliver = record.get("deliver")
    if failure:
        return record.get("failure_deliver") or deliver
    return deliver


# The runs whose own chat push quiet held back for their Bot Chat delivery, by task id
# (``cron:<job>:<execution>``) and by job for a delivery that names no execution; newest last.
_stood_down: dict[str, None] = {}
_STOOD_DOWN_KEPT = 512


def _note_stood_down(job: str, task_id: Any) -> None:
    for key in (str(task_id), job):
        _stood_down.pop(key, None)
        _stood_down[key] = None
    while len(_stood_down) > _STOOD_DOWN_KEPT:
        _stood_down.pop(next(iter(_stood_down), None), None)


def stood_down(job: str, execution: Any) -> bool:
    """Whether quiet held this run's chat push back for its Bot Chat delivery, in this
    process. The delivery's push then goes out even when the job can no longer be read
    (deleted while the run's note waited, notifier issue 1059): it is the run's only one."""
    return (f"cron:{job}:{execution}" if execution else job) in _stood_down


# Why a run's push stayed quiet (quiet_reason), as its outcome says it
# (cron_push_outcomes): off on purpose, nothing to report, or handed to the
# Bot Chat, whose push or turn is the run's notification.
JOB_MUTED = "job_muted"
NOTHING_TO_REPORT = "nothing_to_report"
BOT_CHAT = "bot_chat"
BOT_CHAT_TURN = "bot_chat_turn"


def quiet(session_id: Any, task_id: Any, response: Any = None, *,
          delivered: bool = False, failure: bool = False) -> bool:
    """Whether this turn is a cron run whose push should not go out
    (quiet_reason says why)."""
    return quiet_reason(session_id, task_id, response, delivered=delivered, failure=failure) is not None


def quiet_reason(session_id: Any, task_id: Any, response: Any = None, *,
                 delivered: bool = False, failure: bool = False) -> str | None:
    """Why this turn is a cron run whose push should not go out, else None.

    A run stays quiet when the user turned its job's notifications off
    (cron_store), or its output is Hermes' silence marker by the cron rule
    (``[SILENT]``, SILENT / NO_REPLY, "…[SILENT] No changes").

    On a delivered leg (`delivered`, the reply or the failure push of the
    run's own turn — never a background task's, which reports on its own,
    nor a later turn in the run's chat, which carries no ``cron:`` task id
    and for which Hermes delivers nothing, issue 1053), a run delivered to
    a Bot Chat is quiet too (Eric, 2026-11-23, issue 1047: one notification
    per run, wherever the job delivers): the report or failure notice
    reaches the user through the Bot Chat, so the run chat's push would be
    the second one — the Bot Chat's own turn's reply push when the bot acts
    on the report (Let the bot act on it, any target profile), else the
    note's own push from cron_bot_chat.show, sent by the load whose home is
    the delivery's (cron_bot_chat._own_target — the same predicate the note
    push fires on, so the two can't disagree). A delivery to another
    profile's Bot Chat keeps the run chat's push: a push that opens that
    chat seals with that profile's pairing, which the run's load doesn't
    hold.
    """
    job = job_id(session_id, task_id)
    if job is None:
        return None
    if muted(job):
        return JOB_MUTED
    if response is not None and is_silent(response):
        return NOTHING_TO_REPORT
    if not delivered or job_id(None, task_id) is None:
        return None
    for key in (str(task_id), job):  # this leg decides anew
        _stood_down.pop(key, None)
    targets = _bot_chat_targets(_job_deliver(job, failure))
    if not targets:
        return None
    try:
        acting = CronStore(get_hermes_home()).lets_act(job)
    except Exception:  # noqa: BLE001 — unreadable: the report just shows, the default
        acting = False
    if acting:
        # The Bot Chat's own turn is the delivery; its reply push opens it.
        _note_stood_down(job, task_id)
        return BOT_CHAT_TURN
    # Just show it: the note's push opens the Bot Chat, from the load that
    # holds its pairing — any listed target this home serves.
    from .cron_bot_chat import _own_target

    if any(_own_target(target) for target in targets):
        _note_stood_down(job, task_id)
        return BOT_CHAT
    return None
