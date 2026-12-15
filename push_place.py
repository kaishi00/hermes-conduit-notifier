"""Where a push comes from, beyond its chat's title (Fabrice asked, 2026-11-29):
the scheduled job a run belongs to, the workstreams a Bot Chat's answer to a
work update reports on, else the project its chat's folder is in.

Conduit writes it into the notification's title with the chat's title
(NotificationCopy.chatTitle), with Chat names or Full previews, so a push
says at a glance "Daily digest", "W3 · Fix the export" or "Conduit · Fix the
login bug". It's content, sealed with the rest (e2e.INNER_FIELDS); a redacted
or content-free push drops it, and the relay's plain copy shows it with the
same levels as the chat's title. Conduit for desktop reads the same line with
the reply's quiet decision (quiet_turns.py).

Every lookup fails to "": a push never waits on, or fails for, its place.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Optional

from . import cron_runs, session_titles, work_tool

logger = logging.getLogger(__name__)

# A place is a name, kept short enough to share a title with the chat's.
MAX_CHARS = 60


def place(session_id: Any, *, task_id: Any = None, turn_id: Any = None, job: Optional[str] = None,
          work: Optional[str] = None) -> str:
    """The place of a push about ``session_id``'s turn: its scheduled job's
    name, else the work a Bot Chat's answer reports on (``turn_id``, noted by
    work_tool.note_update_turn, or ``work`` when it was read before the note
    was dropped), else its project's name; "" when none."""
    try:
        found = (job_name(job or cron_runs.job_id(session_id, task_id))
                 or (work if work is not None else work_tool.update_place(session_id, turn_id))
                 or project_name(session_id))
    except Exception:  # noqa: BLE001 — a push never fails on its place
        logger.debug("conduit_push: couldn't work out a push's place", exc_info=True)
        return ""
    return _clean(found)


def origin_session(session_id: Any, *, task_id: Any = None, job: Optional[str] = None) -> str:
    """Return a local origin chat for a continuable cron notification.

    The explicit cron task id is required: a later interactive turn in a historical
    ``cron_<job>_<timestamp>`` session must never be treated as a scheduled report.
    Messaging-platform origins are left on the run session until their platform-specific
    session route is available; guessing a DM/group key would open the wrong chat.
    """
    if not isinstance(task_id, str) or not task_id.startswith("cron:"):
        return ""
    cron_job = job or cron_runs.job_id(None, task_id)
    if not cron_job:
        return ""
    try:
        from cron.jobs import get_job

        record = get_job(cron_job)
    except Exception:  # noqa: BLE001 — notification routing must never fail a turn
        logger.debug("conduit_push: couldn't read cron origin for %s", cron_job, exc_info=True)
        return ""
    if not isinstance(record, dict) or record.get("attach_to_session") is not True:
        return ""
    deliver = record.get("deliver")
    parts = deliver if isinstance(deliver, (list, tuple)) else str(deliver or "").split(",")
    if not any(str(part).strip().lower() == "origin" for part in parts):
        return ""
    origin = record.get("origin")
    if not isinstance(origin, dict):
        return ""
    if _text(origin.get("platform")).lower() != "local":
        return ""
    # A local chat's id is a string; an int from a hand-edited jobs.json still names it.
    chat_id = origin.get("chat_id")
    return str(chat_id).strip() if isinstance(chat_id, (str, int)) and not isinstance(chat_id, bool) else ""


def job_name(job: Optional[str]) -> str:
    """A scheduled job's name as Hermes keeps it; "" for no job, a job with
    no name, or a Hermes without the job reader."""
    if not job:
        return ""
    try:
        from cron.jobs import get_job

        record = get_job(job)
    except Exception:  # noqa: BLE001 — an older Hermes, or a job deleted meanwhile
        logger.debug("conduit_push: couldn't read cron job %s", job, exc_info=True)
        return ""
    name = record.get("name") if isinstance(record, dict) else None
    return name if isinstance(name, str) else ""


def project_name(session_id: Any) -> str:
    """The project the chat's folder belongs to, as Hermes' project tree
    groups it: a project made in Hermes that holds its folder (the deepest
    wins), else the git repository it works in, by the folder's name as the
    tree's automatic project labels it. "" for a chat in no project (Home),
    or one Hermes can't say."""
    if not isinstance(session_id, str) or not session_id:
        return ""
    home = session_titles._home()
    if home is None:
        return ""
    row = _session_row(home, session_id)
    cwd = _text(row.get("cwd"))
    repo = _text(row.get("git_repo_root"))
    for folder in (cwd, repo):
        if folder:
            named = _made_project(Path(home), folder)
            if named:
                return named
    # The tree's automatic project for a git repository: its root's name.
    return os.path.basename(repo.rstrip("/\\")) if repo else ""


def _session_row(home: Any, session_id: str) -> dict:
    from . import hermes_store

    try:
        db = hermes_store.open_store(home, read_only=True)
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: no session store for a push's project", exc_info=True)
        return {}
    try:
        row = db.get_session(session_id)
        return row if isinstance(row, dict) else {}
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: couldn't read %s for its project", session_id, exc_info=True)
        return {}
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            logger.debug("conduit_push: couldn't close the session store", exc_info=True)


def _made_project(home: Path, folder: str) -> str:
    """The name of the project made in Hermes that holds ``folder``. Never
    creates the profile's projects.db: one that isn't there holds none."""
    path = home / "projects.db"
    if not path.is_file():
        return ""
    try:
        from hermes_cli import projects_db

        with projects_db.connect_closing(path) as conn:
            project = projects_db.project_for_path(conn, folder)
    except Exception:  # noqa: BLE001 — an older Hermes, or a store mid-migration
        logger.debug("conduit_push: couldn't read the projects for %s", folder, exc_info=True)
        return ""
    name = getattr(project, "name", "") if project is not None else ""
    return name if isinstance(name, str) else ""


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean(value: Any) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1].rstrip() + "…"
