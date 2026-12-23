"""A cron job delivered to a Bot Chat just shows its report there (hermes-conduit FEATURE_MAP "Cron jobs delivered to a bot").

Hermes delivers ``deliver: bot-chat[:<profile>]`` as a real inbound turn
(cron/scheduler_delivery.py ``_deliver_to_bot_chat``): the bot reads the
report, acts on anything that needs action and summarizes it, a model call
for every run. Many people only want the report in the chat they read. So
each job has a choice, kept in the job's profile (cron_store ``act``):

- Just show it (the default): the report is written into the bot's Bot Chat
  as a note, the way Hermes writes a cron result into a local chat
  (gateway/session_cron.py ``deliver_to_local_chat``): no turn, no model
  call, and the bot sees it as context on its next turn.
- Let the bot act on it: Hermes' own delivery, a turn, as before.

The plugin replaces Hermes' ``_deliver_to_bot_chat`` in the process that runs
the jobs, and a job that lets the bot act goes to Hermes' own. A Hermes
without the local-chat note keeps its own delivery for every job.
"""

from __future__ import annotations

import functools
import importlib
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import on_duty
from .cron_store import CronStore
from .events import _FENCE, _MEDIA_DIRECTIVE, _MEDIA_TAG, _TRAILING

logger = logging.getLogger(__name__)

DELIVERY = "cron.scheduler_delivery"
# Where Hermes writes a cron result into a local chat as a note: newer than
# v0.22.5, so reached by name and checked by supported().
LOCAL_NOTE = "gateway.session_cron"
METHOD = "_deliver_to_bot_chat"
_GUARD_FLAG = "__conduit_cron_bot_chat__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_cron_bot_chat_guards"
# The note's first line. Conduit reads the job's name from it and shows the
# rest as the report; the bot, on its next turn, reads that nobody asked it
# to act.
HEADER = '[Cron job "{name}" report: shown in the chat, no reply asked for]'
# A turn running in the Bot Chat holds its transcript: a note written from
# another process waits for it, as long as Hermes waits on its own owner.
NOTE_WAIT_S = 60.0
NOTE_RETRY_S = 5.0

# The report in place of one Hermes couldn't redact.
WITHHELD = "(The report was withheld: it couldn't be checked for secrets. It's in the job's own run history.)"

_lock = threading.Lock()
_installed: Optional[tuple[Any, Callable[..., Any], Callable[..., Any]]] = None


# The note is a user row of the transcript, and the chat's viewers read user
# rows by their reference vocabulary: a whole-line `@image:` directive lifts
# into the bubble's attachments row and a `@file:` one renders as a chip
# (Hermes Desktop's chat-messages hydration and user-message; Conduit's
# CronReportCard). A raw MEDIA tag is neither: there it reads as the host's
# path, so a report's picture shows as words where Hermes' own turn delivery
# sent the file itself (issue 581). Its whole-line tags therefore become
# references. The image extensions are artifacts_index's, kept equal by
# tests/test_cron_bot_chat.py.
_IMAGE_REFERENCE = frozenset("png jpg jpeg gif webp heic heif bmp svg tif tiff".split())


def _quoted(path: str) -> str:
    """A path as Hermes' format_reference_value quotes one: with the first
    quote mark it lacks when it holds a space, a bracket or a quote mark."""
    if not re.search(r"[\s\[\](){}<>'\"`]", path):
        return path
    quote = next(mark for mark in "`\"'" if mark not in path)
    return quote + path + quote


# What may stand before a whole-line tag: indentation and a list item's
# marker. They go, so the reference is a line of its own, the one a user row
# lifts into its attachments. A quoted line (`>`) is an example and stays.
_LINE_LEAD = re.compile(r"^\s*(?:(?:[-*+]|\d{1,9}[.)])\s+)?")


def reference_tags(text: str) -> str:
    """A report's whole-line MEDIA tags as the references its viewers
    render: an image as an `@image:` attachment, any other file as a
    `@file:` chip, on a line of its own without a list marker. A line with
    more than one tag, or a path holding all three quote marks, stays as
    written; a tag inside prose stays prose, and one in fenced code stays
    code, as events reads them. Hermes' delivery directives
    (`[[as_document]]`) go, as media_free drops them."""
    if "MEDIA:" not in text:
        return text
    lines, fenced = [], False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        body = _MEDIA_DIRECTIVE.sub("", line[_LINE_LEAD.match(line).end():]).strip()
        match = (_MEDIA_TAG.fullmatch(body)
                 if not fenced and not _FENCE.match(line) and body.count("MEDIA:") == 1 else None)
        if match is None:
            lines.append(line)
            continue
        path = match.group("path").strip().strip("`\"'").rstrip(_TRAILING + "~")
        if not path or all(mark in path for mark in "`\"'"):
            lines.append(line)
            continue
        name = re.split(r"[/\\]", path.rstrip("/\\"))[-1]
        image = "." in name and name.rsplit(".", 1)[1].lower() in _IMAGE_REFERENCE
        # Quoted as Hermes quotes a reference (format_reference_value), so a
        # bracket, quote mark or space doesn't end it early.
        lines.append(f"{'@image' if image else '@file'}:{_quoted(path)}")
    return "\n".join(lines)


def _note_parts(job: Any, content: Any) -> tuple[str, str]:
    """(name, redacted report): the note's header words and the body the
    note and its push share. Redacted as Hermes' own delivery redacts it,
    or withheld rather than shown unredacted: the bot reads the note on its
    next turn, and a report can hold a key."""
    job = job if isinstance(job, dict) else {}
    name = str(job.get("name") or job.get("id") or "?")
    text = content if isinstance(content, str) else str(content or "")
    redact = getattr(_delivery_module(), "_redact_cron_payload", None)
    try:
        if not callable(redact):
            raise LookupError("no _redact_cron_payload")
        name, text = redact(name, "job name"), redact(text, "bot-chat payload")
    except Exception:  # noqa: BLE001 - withheld rather than shown unredacted
        logger.warning("conduit_push: cron report not redactable, withheld from the Bot Chat", exc_info=True)
        name = str(job.get("id") or "?")
        text = WITHHELD
    name = " ".join(name.replace('"', "'").split()) or "?"
    return name, text


def note_text(job: Any, content: Any) -> str:
    name, text = _note_parts(job, content)
    return HEADER.format(name=name) + "\n\n" + reference_tags(text)


def lets_act(job: Any) -> bool:
    """Whether the user picked "Let the bot act on it" for this job. The
    setting is the job's own profile's (this process's home while it runs)."""
    job_id = job.get("id") if isinstance(job, dict) else None
    try:
        from hermes_constants import get_hermes_home

        return CronStore(get_hermes_home()).lets_act(job_id)
    except Exception:  # noqa: BLE001 - unreadable: the report just shows, the default
        logger.debug("conduit_push: cron Bot Chat setting unreadable", exc_info=True)
        return False


def _delivery_module() -> Any:
    try:
        return importlib.import_module(DELIVERY)
    except Exception:  # noqa: BLE001
        return None


def _target_home(profile: str) -> Path:
    from hermes_constants import get_hermes_home

    if not profile:
        return Path(get_hermes_home()).resolve()
    from hermes_cli.profiles import get_profile_dir

    return Path(get_profile_dir(profile)).resolve()


def _bot_chat(home: Path) -> Optional[str]:
    from tools.bot_live_delivery import _bot_chat_tip

    return _bot_chat_tip(home)


def _suppressed(home: Path, for_failure: bool) -> bool:
    """A failure notice for a profile that hides warning notifications, as
    Hermes' own delivery decides it."""
    if not for_failure:
        return False
    from gateway.warning_notifications import warning_notifications_enabled
    from hermes_cli.config_effective import load_user_config_effective

    platform = getattr(_delivery_module(), "BOT_CHAT_POLICY_PLATFORM", "tui")
    return not warning_notifications_enabled(platform, load_user_config_effective(home / "config.yaml"))


def _note_from_here(home: Path, chat: str, text: str, for_failure: bool) -> Optional[str]:
    """The note through the chat's owner in this process, in its queue
    order, as Hermes writes a cron result into a local chat. None once
    admitted, else Hermes' error."""
    # By module, as install() checked it: Hermes v0.22.5 has none, and its
    # canary's test (upstream/test_cron_bot_chat.py) holds it.
    cron = importlib.import_module(LOCAL_NOTE)
    return cron.deliver_to_local_chat(home, chat, text, diagnostic=for_failure)


def _note_from_elsewhere(home: Path, chat: str, text: str, key: str, for_failure: bool,
                         sleep: Optional[Callable[[float], None]] = None,
                         clock: Optional[Callable[[], float]] = None,
                         marks: Optional[dict] = None, wait_s: Optional[float] = None) -> Optional[str]:
    """The note written straight into the profile's history when its owner
    runs in another process: once per run (keyed by it), and never while
    a turn holds the chat, so it waits for that turn, up to *wait_s*
    (NOTE_WAIT_S when not given).
    *marks* say whose note it is (a cron report's by default)."""
    from . import hermes_store

    metadata = {"completion_note": [key], **(marks if marks is not None else {"conduit_cron_report": True})}
    if for_failure:
        metadata["notification_category"] = "diagnostic"
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    deadline = clock() + (NOTE_WAIT_S if wait_s is None else wait_s)
    while True:
        db = None
        try:
            db = hermes_store.open_store(home)
            db.append_completion_note(chat, key, text, "internal_notification", metadata)
            _mark_active(db, chat)
            return None
        except Exception as exc:  # noqa: BLE001 - a running turn refuses it, a locked database too; anything else once the wait is up
            if clock() + NOTE_RETRY_S > deadline:
                return f"bot-chat report not written: {exc!r}"
        finally:
            if db is not None:
                db.close()
        sleep(NOTE_RETRY_S)


def _own_target(profile: str) -> bool:
    """Whether the delivery targets this profile (``deliver: bot-chat:``
    with no profile, or one naming this profile's home): this load holds
    the pairing a push seals with, so it can send the note's push. Another
    profile's Bot Chat is served by that profile's loads — a delivery there
    keeps the run chat's push (cron_runs.quiet reads the same condition)."""
    try:
        from hermes_constants import get_hermes_home

        return _target_home(profile) == Path(get_hermes_home()).resolve()
    except Exception:  # noqa: BLE001 — unsayable: keep the run chat's push
        return not profile


def _load_profile() -> str:
    """The profile this delivery runs in, as the plugin's entry module
    reads it for a run chat's push and its slot (`_current_profile`), so
    the note's push and the run chat's spell the job's slot the same way
    (issue 1052) and carry the bot whose name they show. A copy loaded
    without the entry module reads it from the home."""
    from . import session_titles

    try:
        from . import _current_profile

        return _current_profile()
    except Exception:  # noqa: BLE001 — loaded without the entry module
        pass
    return session_titles.current_profile()


def _run_chat(job: dict) -> Optional[str]:
    """The chat of this run, when its turn ended in this process (the entry
    module's record, which a run's own turn fills): by the run's execution,
    as its task id names it (``cron:<job>:<execution>``), so a report whose
    delivery waited while a newer run ended still opens its own run's chat.
    A delivery that names no execution takes the job's newest run."""
    job_id = str(job.get("id") or "")
    try:
        from . import _job_runs, _run_chats

        execution = job.get("execution_id")
        chat = _run_chats.get(f"cron:{job_id}:{execution}") if execution else _job_runs.get(job_id)
        return chat if isinstance(chat, str) and chat else None
    except Exception:  # noqa: BLE001 — loaded without the entry module
        return None


def _push_note(job: dict, chat: str, name: str, report: str, key: str, for_failure: bool) -> None:
    """The one push for a run delivered to this profile's Bot Chat (issue
    1047): the phone routes it by its session, so the tap opens `chat` —
    the Bot Chat once the note is written there, or the run's own chat for
    a report that didn't land (_push_unlanded); the body carries the
    report's opening, and the slot is the job's — the same seed a run
    chat's push takes, so flipping the job's delivery doesn't strand the
    last notification — and the next run's replaces it. A failure notice
    announces itself as a failure. The job's notification toggle in
    Conduit's Cron tab holds it (as it held the run chat's push before
    this push existed), and so does a chat the user muted, the chat's own
    mute or a pre-compaction session's, as any reply's push."""
    try:
        from .client import enqueue
        from .chat_mute import ChatMuteStore
        from .cron_runs import _job_deliver, muted as job_muted, stood_down
        from .events import event_id, plain_text, push_event
        from . import session_titles
        from hermes_constants import get_hermes_home

        if job_muted(str(job.get("id") or "")):
            _run_outcome(job, outcome="muted", reason="job_muted")
            return
        # The push rides the same delivery read the quiet rule makes: on a
        # Hermes without the job reader (or a job it can't find) it can't
        # know, so the run chat's push stays the one notification, as before.
        # Unless that push already stood down for this run, while the job
        # could still be read (deleted since): then this one is the run's.
        if (_job_deliver(str(job.get("id") or ""), for_failure) is None
                and not stood_down(str(job.get("id") or ""), job.get("execution_id"))):
            return
        store = ChatMuteStore(get_hermes_home())
        if store.chats():
            # The mute follows the chat through compaction, as any reply's
            # push does (_chat_muted). The walk lives in the plugin's entry
            # module; a copy loaded without it keeps the chat's own id.
            try:
                from . import _compaction_ancestors

                ancestors = _compaction_ancestors(chat)
            except Exception:  # noqa: BLE001 — the walk needs the entry module
                ancestors = []
            if store.muted([chat]) or store.muted(ancestors):
                _run_outcome(job, outcome="muted", reason="chat_muted")
                return
        load = _load_profile()
        note = push_event(
            "turn.failed" if for_failure else "response.ready",
            identifier=event_id("cron-note", key, chat),
            session_id=chat,
            profile=load,
            profile_name=session_titles.bot_name(),
            session_title=session_titles.title(chat),
            title=f'Cron job "{name}" failed' if for_failure else f'Cron job "{name}"',
            title_label="turn.failed" if for_failure else "response.ready",
            body=plain_text(report),
            slot=f"cron:{load}:{job.get('id', '?')}",
            # The job it comes from, over the Bot Chat's title (push_place).
            place=name,
        )
        _feed_note(chat, name, f"cron-note:{key}", " failed" if for_failure else "")
        # The run's one push: what it comes to is the run's outcome (issue 1490).
        _run_outcome(job, event=note)
        enqueue(note)
    except Exception:  # noqa: BLE001 — a push must never break the delivery
        logger.debug("conduit_push: cron note push failed", exc_info=True)


def _feed_note(chat: str, name: str, run: str, outcome: str) -> None:
    """The note in the /waiting replies feed, for an app that polls it
    instead of taking pushes (Conduit for Android's Direct Connection): a
    note runs no turn, so no hook put it there (notifier issue 1798). A long
    name is cut short of its ``outcome``."""
    try:
        from .quiet_turns import MAX_PLACE_CHARS, QuietTurnStore
        from hermes_constants import get_hermes_home

        room = MAX_PLACE_CHARS - len(outcome)
        where = (name if len(name) <= room else name[: room - 1].rstrip() + "…") + outcome
        QuietTurnStore(get_hermes_home()).note(chat, False, where, run, no_turn=True)
    except Exception:  # noqa: BLE001 — the push still goes
        logger.debug("conduit_push: couldn't put a cron note in the replies feed", exc_info=True)


def _run_outcome(job: dict, *, event: Optional[dict] = None, outcome: str = "", reason: str = "") -> None:
    """The run's push outcome from its Bot Chat delivery (cron_push_outcomes):
    this note's push, or why none goes. Filed under the run's execution, as
    its own turn filed it."""
    try:
        from . import cron_push_outcomes
        from hermes_constants import get_hermes_home

        run = {"job": job.get("id"), "execution": job.get("execution_id"), "session_id": _run_chat(job)}
        if event is not None:
            cron_push_outcomes.watch(get_hermes_home(), event, **run)
        else:
            cron_push_outcomes.note(get_hermes_home(), outcome, reason, **run)
    except Exception:  # noqa: BLE001 — the record never costs the delivery
        logger.debug("conduit_push: couldn't record a cron note push's outcome", exc_info=True)


def _push_unlanded(job: dict, bot_chat: Optional[str], name: str, report: str, key: str,
                   for_failure: bool) -> None:
    """The push for a report that didn't reach the Bot Chat (no Bot Chat
    yet, an owner that kept refusing past the wait, Hermes' own turn not
    admitted): the run chat's push stood down for it (cron_runs.quiet
    decides when the run's turn ends, before the delivery), so without
    this one the run would notify no one (issue 1052). It opens the run's
    own chat, where the report is, when this process saw the run's turn
    end; else the Bot Chat, with the report's opening as its body. With
    neither there is nothing to open, and Hermes' delivery error and the
    job's run history hold the report."""
    chat = _run_chat(job) or bot_chat
    if not chat:
        if _job_muted(job):
            _run_outcome(job, outcome="muted", reason="job_muted")
            return
        logger.info("conduit_push: job '%s': report not delivered and no chat to open, so no push",
                    job.get("id", "?"))
        _run_outcome(job, outcome="failed", reason="no_chat_to_open")
        return
    _push_note(job, chat, name, report, key, for_failure)


def show(job: dict, content: str, profile: str, *, for_failure: bool = False,
         in_process: Optional[Callable[[Path], bool]] = None) -> Optional[str]:
    """Just show it: the run's report as a note in the Bot Chat, no turn.
    None once it's written (or a hidden failure notice is dropped), else
    why it isn't, as Hermes' own delivery reports it. A note that lands
    sends the one push for the run (issue 1047) when it went to this
    profile's Bot Chat; cron_runs.quiet holds the run chat's push back on
    the same condition, so a note that doesn't land there sends that push
    itself (_push_unlanded)."""
    target = f"bot-chat:{profile or '(own)'}"
    try:
        home = _target_home(profile)
        if _suppressed(home, for_failure):
            job.setdefault("_bot_chat_delivery_receipts", {})[target] = {"status": "suppressed"}
            job["_notification_all_targets_suppressed"] = True
            if _own_target(profile):
                _run_outcome(job, outcome="muted", reason="warnings_off")
            return None
        chat = _bot_chat(home)
        name, report = _note_parts(job, content)
        key = f"conduit-cron:{job.get('id', '?')}:{_run_id(job)}"
        if not chat:
            if _own_target(profile):
                _push_unlanded(job, None, name, report, key, for_failure)
            return f"{target}: no Bot Chat yet, so the report has nowhere to show"
        text = HEADER.format(name=name) + "\n\n" + reference_tags(report)
        error = write_note(home, chat, text, key, for_failure=for_failure, in_process=in_process)
        if error is None:
            job.setdefault("_bot_chat_delivery_receipts", {})[target] = {"status": "shown", "delivery_id": key}
            logger.info("Job '%s': report shown in the %s Bot Chat (no turn)", job.get("id", "?"), profile or "own")
            if _own_target(profile):
                _push_note(job, chat, name, report, key, for_failure)
        elif _own_target(profile):
            _push_unlanded(job, chat, name, report, key, for_failure)
        return error
    except Exception as exc:  # noqa: BLE001 - reported to Hermes as its own delivery reports a failure
        logger.warning("conduit_push: cron report to %s failed", target, exc_info=True)
        return f"{target} report not shown: {exc!r}"


def write_note(home: Path, chat: str, text: str, key: str, *, for_failure: bool = False,
               in_process: Optional[Callable[[Path], bool]] = None, marks: Optional[dict] = None,
               wait_s: Optional[float] = None) -> Optional[str]:
    """A note in the chat, no turn: through its owner when it runs in this
    process, else straight into the history, once for *key*. None once it's
    written, else why not."""
    here = in_process(home) if in_process is not None else _owned_here(home)
    error = "its owner runs elsewhere"
    if here:
        try:
            error = _note_from_here(home, chat, text, for_failure)
        except Exception as exc:  # noqa: BLE001 — Hermes' own write can raise (its store): the history is next
            error = f"local chat {chat}: {exc!r}"
        if error is None:
            _mark_active_in(home, chat)
    if error is not None:
        # The owner here doesn't hold the chat as a local one (a Bot
        # Chat Hermes' own door hasn't adopted yet refuses), or it runs
        # in another process: the note goes straight into the history.
        if here:
            logger.info("conduit_push: the chat's owner refused the note (%s); writing it into the history", error)
        error = _note_from_elsewhere(home, chat, text, key, for_failure, marks=marks, wait_s=wait_s)
    return error


def _mark_active(db: Any, chat: str) -> None:
    """The chat's activity moved to now, in the open store *db*, once a note
    landed in it. Hermes' Bots roster dates a Bot Chat by its activity clock
    alone, where its chat listing takes the newest message too, and a note
    between turns doesn't move that clock: a bot whose only news was its
    daily reports read days stale in Conduit's Bots list, phone and desktop,
    and its line was never read again (issue 4809). A Hermes without the
    write keeps the old date."""
    if not callable(getattr(db, "touch_activity", None)):
        return
    try:
        db.touch_activity(chat)
    except Exception:  # noqa: BLE001 - the note landed; a date that stays behind is no failure
        logger.info("conduit_push: Bot Chat %s's activity not moved after its note", chat, exc_info=True)


def _mark_active_in(home: Path, chat: str) -> None:
    """_mark_active for a note the chat's owner here wrote."""
    from . import hermes_store

    if not hermes_store.can("touch_activity"):
        return
    db = None
    try:
        db = hermes_store.open_store(home)
        _mark_active(db, chat)
    except Exception:  # noqa: BLE001 - as _mark_active
        logger.info("conduit_push: Bot Chat %s's store didn't open to move its activity", chat, exc_info=True)
    finally:
        if db is not None:
            db.close()


# A note asked for over HTTP waits less for a running turn: its caller tries
# again later, and the wait holds a worker thread.
BOT_CHAT_NOTE_WAIT_S = 10.0


def bot_chat_note(home: Path, text: str, key: str, marks: dict) -> Optional[str]:
    """A note in the profile's Bot Chat (wherever compaction moved it), no
    turn: what another feature tells the person and the bot there (Conduit
    Studio's milestones). Always written into the history, never through the
    owner's local note, which takes no key or marks: a retry of the same key
    then lands once wherever the owner runs. The caller owns the text's
    form (it isn't rewritten as a cron report's references are). Waits at
    most BOT_CHAT_NOTE_WAIT_S for a running turn; errors come back short and
    safe (the details stay in the log). None once written, else why not."""
    try:
        chat = _bot_chat(home)
    except Exception as exc:  # noqa: BLE001 - a tip lookup that fails is a note not written, never a 500
        logger.warning("Bot Chat note %s: no Bot Chat tip: %s", key, exc)
        return "the Bot Chat is busy or its history can't be written now"
    if not chat:
        return "no Bot Chat yet"
    error = write_note(home, chat, text, key, in_process=lambda _home: False, marks=marks,
                       wait_s=BOT_CHAT_NOTE_WAIT_S)
    if error is None:
        return None
    # The store's error stays in the log: the caller hears only that it can try again.
    logger.warning("Bot Chat note %s not written: %s", key, error)
    return "the Bot Chat is busy or its history can't be written now"


def bot_chat_note_supported() -> bool:
    """Whether this Hermes can take bot_chat_note: the keyed history write and
    the profile's Bot Chat tip, which is all that path uses."""
    from . import hermes_store

    try:
        tip = importlib.import_module("tools.bot_live_delivery")._bot_chat_tip
    except Exception:  # noqa: BLE001 - a Hermes without it, or with it moved
        return False
    return callable(tip) and hermes_store.can("append_completion_note")


def _run_id(job: dict) -> Any:
    return job.get("execution_id") or job.setdefault("_bot_chat_run_id", time.time_ns())


def _owned_here(home: Path) -> bool:
    return importlib.import_module(LOCAL_NOTE).owner_for_home(home) is not None


CRON_TOOL = "cronjob_manage"
SHOWS = ("With Conduit, each run's report just shows in the Bot Chat as it is, as a note: no turn, and you "
         "see it as context on your next turn. You can't change that; the user picks \"Let the bot act on it\" "
         "for this job in Conduit's job editor if you should act on each report. Tell the user which it is.")
ACTS = ("With Conduit, this job is set to \"Let the bot act on it\": each report comes in as a turn for you to "
        "act on and summarize. The user can switch it to \"Just show it\" in Conduit's job editor.")


def _delivers_to_bot_chat(deliver: Any) -> bool:
    parts = deliver if isinstance(deliver, (list, tuple)) else str(deliver or "").split(",")
    return any(str(p).strip().lower() == "bot-chat" or str(p).strip().lower().startswith("bot-chat:") for p in parts)


def annotate(tool_name: Any, result: Any) -> Optional[str]:
    """A cron tool result for a job delivered to a Bot Chat, with what
    Conduit does with its reports (Hermes' own text says each is a turn).
    None leaves any other result as it is."""
    if tool_name != CRON_TOOL or _installed is None or not isinstance(result, str):
        return None
    try:
        import json

        parsed = json.loads(result)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or parsed.get("success") is not True or not parsed.get("job_id"):
        return None
    if not _delivers_to_bot_chat(parsed.get("deliver")):
        return None
    parsed["conduit_bot_chat"] = ACTS if lets_act({"id": parsed["job_id"]}) else SHOWS
    return json.dumps(parsed, ensure_ascii=False)


def _acted(job: Any, content: Any, profile: str, result: Any, for_failure: bool) -> None:
    """After Hermes' own delivery of a job the bot acts on: its turn's
    reply is the run's one push (cron_runs.quiet stands the run chat's down
    for any target), so a delivery Hermes neither admitted nor queued for
    a later tick sends the push for the unlanded report instead."""
    try:
        if result is None or not isinstance(job, dict):
            return
        receipt = (job.get("_bot_chat_delivery_receipts") or {}).get(f"bot-chat:{profile or '(own)'}")
        if isinstance(receipt, dict) and receipt.get("status") in ("queued", "claimed", "ambiguous", "suppressed", "settled"):
            return  # it may still arrive (Hermes counts these as reached): its turn's reply notifies then
        name, report = _note_parts(job, content)
        _push_unlanded(job, None, name, report, f"conduit-cron:{job.get('id', '?')}:{_run_id(job)}", for_failure)
    except Exception:  # noqa: BLE001 — a push must never break the delivery
        logger.debug("conduit_push: cron delivery check failed", exc_info=True)


def _replacement(original: Callable[..., Any]) -> Callable[..., Any]:
    def _deliver_to_bot_chat(job: dict, content: str, profile: str, *args: Any, **kwargs: Any) -> Any:
        # Hermes passes it by keyword; positionally, it's the next one.
        for_failure = bool(kwargs.get("for_failure", args[0] if args else False))
        if lets_act(job):
            result = original(job, content, profile, *args, **kwargs)
            _acted(job, content, profile, result, for_failure)
            return result
        return show(job, content, profile, for_failure=for_failure)

    functools.update_wrapper(_deliver_to_bot_chat, original)
    setattr(_deliver_to_bot_chat, _GUARD_FLAG, True)
    return _deliver_to_bot_chat


def supported() -> bool:
    """Whether this Hermes can write a cron result into a chat as a note."""
    from . import hermes_store

    try:
        cron = importlib.import_module(LOCAL_NOTE)
    except Exception:  # noqa: BLE001
        return False
    return (callable(getattr(cron, "deliver_to_local_chat", None))
            and callable(getattr(cron, "owner_for_home", None))
            and hermes_store.can("append_completion_note"))


def install() -> bool:
    """Puts the report-only delivery in front of Hermes' own, once per
    process. False when this Hermes has no Bot Chat delivery or can't write
    a note, and every job then keeps Hermes' turn."""
    global _installed
    with _lock:
        if _installed is not None:
            return True
        module = _delivery_module()
        own = getattr(module, METHOD, None) if module is not None else None
        # A replacement an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own) or not supported():
            logger.info("conduit_push: this Hermes can't show a cron report in a Bot Chat without a turn; "
                        "jobs delivered to a Bot Chat start the bot's turn")
            return False
        replacement = _replacement(own)
        on_duty.put_on(ON_DUTY, module, METHOD, replacement)
        _installed = (module, own, replacement)
        return True


def uninstall() -> None:
    """Takes this load's replacement off duty (the plugin unloads): another
    load's takes over, else Hermes' own delivery goes back (on_duty)."""
    global _installed
    with _lock:
        installed, _installed = _installed, None
        if installed is not None:
            module, own, replacement = installed
            on_duty.hand_back(ON_DUTY, module, METHOD, own, replacement)


def _job_muted(job: dict) -> bool:
    """The job's own notification toggle is off (cron_runs.muted)."""
    try:
        from .cron_runs import muted
        return bool(muted(str(job.get("id") or "")))
    except Exception:  # noqa: BLE001 — unreadable reads as not muted, as the push path does
        return False
