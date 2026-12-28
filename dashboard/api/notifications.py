"""Cron and reply notifications, the chat Conduit has on screen, muted chats,
the replies the plugin kept quiet, and confirm prompts.
"""

from __future__ import annotations

import importlib.util
import os
import threading
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException, Query, Request, Response

from . import core, self_update, session_usage

router = core.router


# --- Cron notifications ------------------------------------------------------
#
# The user turns one cron job's notifications off in Conduit's Cron tab. The
# muted job ids live in the profile's conduit-cron.json, shared with the
# plugin's turn-end hooks (agent process), which skip the push for that job's
# runs, through cron_store.py (loaded by path: this module can't import the
# plugin package). A run that answers [SILENT] never notifies either way. The
# same file keeps the jobs delivered to a Bot Chat that let the bot act on
# their report (cron_bot_chat); the rest just show it.

CRON_LIMIT = 60
CRON_WINDOW_S = 60.0
CRON_MAX_BODY_BYTES = 1024
_cron_limiter = core._MintLimiter(CRON_LIMIT, CRON_WINDOW_S, message="Too many cron requests; try again shortly")
_cron_store_module: Any = None
_cron_store_lock = threading.Lock()


def _cron_store() -> Any:
    """cron_store.py in the plugin's folder, loaded once."""
    global _cron_store_module
    with _cron_store_lock:
        if _cron_store_module is None:
            path = os.path.join(core._plugin_root(), "cron_store.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_cron_store", path)
            if spec is None or spec.loader is None or not os.path.isfile(path):
                raise core.TokenError(501, "This plugin install is missing cron_store.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _cron_store_module = module
        return _cron_store_module


def _cron_home() -> Any:
    from hermes_constants import get_hermes_home

    return get_hermes_home()


_shows_reports: Optional[bool] = None


def _cron_shows_reports() -> bool:
    """Whether this Hermes can write a cron report into a Bot Chat as a
    note, as the plugin's cron_bot_chat.supported() decides it (this module
    can't import the plugin package). Without it every job keeps Hermes'
    turn, and Conduit offers no choice."""
    global _shows_reports
    if _shows_reports is None:
        try:
            import importlib

            cron = importlib.import_module("gateway.session_cron")
            _shows_reports = (callable(getattr(cron, "deliver_to_local_chat", None))
                              and callable(getattr(cron, "owner_for_home", None))
                              and core._hermes_store().can("append_completion_note"))
        except Exception:  # noqa: BLE001 - an older Hermes, or none here (tests)
            _shows_reports = False
    return _shows_reports


def cron_notifications() -> Dict[str, Any]:
    store = _cron_store().CronStore(_cron_home())
    # "act": the jobs delivered to a Bot Chat whose report starts the bot's
    # turn; every other one just shows its report (cron_bot_chat), when this
    # Hermes can ("shows_reports").
    return {"muted": store.muted(), "act": store.acting(), "shows_reports": _cron_shows_reports()}


def update_cron_notifications(body: Any) -> Dict[str, Any]:
    """One job's choice: ``notify`` (its runs push) or ``act`` (its Bot
    Chat report starts the bot's turn), one per request."""
    if not isinstance(body, dict) or ("notify" in body) == ("act" in body):
        raise core.TokenError(400, "Expected a JSON object with job_id and one of notify or act")
    store = _cron_store().CronStore(_cron_home())
    try:
        if "notify" in body:
            store.set_notify(body.get("job_id"), body.get("notify"))
        else:
            store.set_act(body.get("job_id"), body.get("act"))
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    return {"muted": store.muted(), "act": store.acting(), "shows_reports": _cron_shows_reports()}


async def _cron_route(profile: Optional[str], response: Response, fn: Callable[[], Dict[str, Any]],
                      route: str, feature: str = "Cron notifications", limiter: Any = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(limiter or _cron_limiter, profile, fn)))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected(route, exc, feature=feature)


@router.get("/cron/notifications")
async def get_cron_notifications(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    return await _cron_route(profile, response, cron_notifications, "status")


@router.put("/cron/notifications")
async def put_cron_notifications(request: Request, response: Response,
                                 profile: Optional[str] = None) -> Dict[str, Any]:
    body = await core._read_json_body(request, CRON_MAX_BODY_BYTES)
    return await _cron_route(profile, response, lambda: update_cron_notifications(body), "settings")


# --- Scheduled runs' push outcomes (issue 1490) ------------------------------
#
# What each cron run's push came to (delivered, muted, failed, uncertain, or
# pending while a device's retries run), kept by the plugin's hooks in the
# profile's conduit-cron-push.json through cron_push_outcomes.py (loaded by
# path, as cron_store.py is). Conduit lays it over the job's Run history by
# each run's execution id, else its session id; a tool on the host can read it
# by the same ids. No message text or device names: only each outcome's
# reason word and how many devices came to each.

_push_outcomes_module: Any = None


def _push_outcomes() -> Any:
    global _push_outcomes_module
    with _cron_store_lock:
        if _push_outcomes_module is None:
            path = os.path.join(core._plugin_root(), "cron_push_outcomes.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_cron_push_outcomes", path)
            if spec is None or spec.loader is None or not os.path.isfile(path):
                raise core.TokenError(501, "This plugin install is missing cron_push_outcomes.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _push_outcomes_module = module
        return _push_outcomes_module


def cron_push_outcomes(job_id: Optional[str], limit: int) -> Dict[str, Any]:
    module = _push_outcomes()
    if job_id is not None and _cron_store().valid_job_id(job_id) is None:
        raise core.TokenError(400, "job_id must be a cron job id")
    return {"runs": module.OutcomeStore(_cron_home()).runs(job_id, limit),
            "keep_days": int(module.KEEP_S // 86400)}


@router.get("/cron/push-outcomes")
async def get_cron_push_outcomes(response: Response, profile: Optional[str] = None,
                                 job_id: Optional[str] = None,
                                 limit: int = Query(50, ge=1, le=500)) -> Dict[str, Any]:
    return await _cron_route(profile, response, lambda: cron_push_outcomes(job_id, limit), "push outcomes",
                             feature="Scheduled push outcomes")


# --- Reply notifications by source (#115) ------------------------------------
#
# The user picks in Conduit which sources' replies push "reply ready": Conduit,
# Hermes Desktop and the web dashboard, messaging apps, the terminal. The
# choice lives in the profile's conduit-notifications.json, read by the
# plugin's turn-end hook (agent process) through reply_sources.py (loaded by
# path: this module can't import the plugin package).

_reply_sources_module: Any = None
_reply_sources_lock = threading.Lock()


def _reply_sources() -> Any:
    """reply_sources.py in the plugin's folder, loaded once."""
    global _reply_sources_module
    with _reply_sources_lock:
        if _reply_sources_module is None:
            path = os.path.join(core._plugin_root(), "reply_sources.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_reply_sources", path)
            if spec is None or spec.loader is None or not os.path.isfile(path):
                raise core.TokenError(501, "This plugin install is missing reply_sources.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _reply_sources_module = module
        return _reply_sources_module


def reply_source_settings() -> Dict[str, Any]:
    return {"sources": _reply_sources().ReplySourcesStore(_cron_home()).settings()}


def update_reply_source_settings(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object with source and notify")
    try:
        sources = _reply_sources().ReplySourcesStore(_cron_home()).set_notify(body.get("source"), body.get("notify"))
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    return {"sources": sources}


@router.get("/notifications/reply-sources")
async def get_reply_sources(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    return await _cron_route(profile, response, reply_source_settings, "status", feature="Reply notifications")


@router.put("/notifications/reply-sources")
async def put_reply_sources(request: Request, response: Response,
                            profile: Optional[str] = None) -> Dict[str, Any]:
    body = await core._read_json_body(request, CRON_MAX_BODY_BYTES)
    return await _cron_route(profile, response, lambda: update_reply_source_settings(body), "settings",
                             feature="Reply notifications")


# --- A chat Conduit has on screen (chat_on_screen.py) ------------------------
#
# While a turn runs in a chat open in Conduit, Conduit holds it here as on
# screen, renewing the hold while the turn runs and dropping it (hold 0) when
# the user leaves the chat or the app. A reply that lands in it then sends no
# "reply ready" push: the user watched it arrive. The holds live in the
# profile's home, read by the plugin's turn-end hook (agent process).

ON_SCREEN_LIMIT = 60
ON_SCREEN_WINDOW_S = 60.0
ON_SCREEN_MAX_BODY_BYTES = 4096
_on_screen_limiter = core._MintLimiter(ON_SCREEN_LIMIT, ON_SCREEN_WINDOW_S,
                                  message="Too many on-screen reports; try again shortly")
# Conduit for desktop's in-use reports, in a bucket of their own so a
# throttled one is told about its own reports.
_in_use_limiter = core._MintLimiter(ON_SCREEN_LIMIT, ON_SCREEN_WINDOW_S,
                                    message="Too many computer-in-use reports; try again shortly")
_chat_on_screen_module: Any = None
_chat_on_screen_lock = threading.Lock()


def _chat_on_screen() -> Any:
    """chat_on_screen.py in the plugin's folder, loaded once."""
    global _chat_on_screen_module
    with _chat_on_screen_lock:
        if _chat_on_screen_module is None:
            path = os.path.join(core._plugin_root(), "chat_on_screen.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_chat_on_screen", path)
            if spec is None or spec.loader is None or not os.path.isfile(path):
                raise core.TokenError(501, "This plugin install is missing chat_on_screen.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _chat_on_screen_module = module
        return _chat_on_screen_module


def set_chat_on_screen(body: Any) -> Dict[str, Any]:
    module = _chat_on_screen()
    try:
        device, session_ids, hold_s = module.parse(body)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    return {"on_screen": module.hold(_cron_home(), device, session_ids, hold_s)}


def set_computer_in_use(body: Any) -> Dict[str, Any]:
    module = _chat_on_screen()
    try:
        device, hold_s = module.parse_in_use(body)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    return {"in_use": module.mark_in_use(_cron_home(), device, hold_s)}


@router.put("/notifications/computer-in-use")
async def put_computer_in_use(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """Conduit for desktop is in use on this computer: no reply push goes to
    the phone meanwhile, as the computer notifies (hermes-conduit#3607)."""
    response.headers["Cache-Control"] = "no-store"
    no_store = {"Cache-Control": "no-store"}
    try:
        body = await core._read_json_body(request, ON_SCREEN_MAX_BODY_BYTES)
        return {"ok": True, **(await core._run_scoped(
            profile, core._limited(_in_use_limiter, profile, lambda: set_computer_in_use(body))))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=no_store)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **no_store}
        raise
    except Exception as exc:
        raise core._unexpected("computer-in-use", exc, feature="Reply notifications")


@router.put("/notifications/on-screen")
async def put_chat_on_screen(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    no_store = {"Cache-Control": "no-store"}
    try:
        body = await core._read_json_body(request, ON_SCREEN_MAX_BODY_BYTES)
        return {"ok": True, **(await core._run_scoped(
            profile, core._limited(_on_screen_limiter, profile, lambda: set_chat_on_screen(body))))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=no_store)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **no_store}
        raise
    except Exception as exc:
        raise core._unexpected("on-screen", exc, feature="Reply notifications")


# --- Muted chats (chat_mute.py) ---------------------------------------------
#
# The user mutes one chat in Conduit (its menu, or a reply's notification) for
# 15 minutes, an hour, a day or until unmuted. The muted chats live in the
# profile's conduit-muted-chats.json, read by the plugin's turn-end hooks
# (agent process), which skip that chat's reply and failure pushes.

CHAT_MUTE_MAX_BODY_BYTES = 8 * 1024
_chat_mute_module: Any = None
_chat_mute_lock = threading.Lock()


def _chat_mute() -> Any:
    """chat_mute.py in the plugin's folder, loaded once."""
    global _chat_mute_module
    with _chat_mute_lock:
        if _chat_mute_module is None:
            path = os.path.join(core._plugin_root(), "chat_mute.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_chat_mute", path)
            if spec is None or spec.loader is None or not os.path.isfile(path):
                raise core.TokenError(501, "This plugin install is missing chat_mute.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _chat_mute_module = module
        return _chat_mute_module


def _same_chats(id_lists: list) -> list:
    """Each list of ``id_lists`` with every session of the chat it names
    through compression (session_usage._chain), over one read of state.db: a
    client names a chat by the ids it has, and a compaction since gives it new
    ones. The chat's first session comes first, so a mute and its unmute share
    an id however many compactions apart they are and however the plugin's
    bound on ids cuts them; then the ids asked about, then the rest newest
    first. A branch, a reset or a subagent's run is a chat of its own, so it
    never joins. The lists as they are when the store can't be read."""
    import sqlite3

    lists = [list(ids) for ids in id_lists]
    path = _cron_home() / "state.db"
    if not lists or not path.exists():
        return lists
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.row_factory = sqlite3.Row
            return [_same_chat(conn, ids) for ids in lists]
        finally:
            conn.close()
    except sqlite3.Error:
        return lists


def _same_chat(conn: Any, session_ids: list) -> list:
    firsts: list = []
    rest: list = []
    for session_id in session_ids:
        start = session_usage._row(conn, session_id)
        if start is None:
            continue
        chain = session_usage._chain(conn, start)
        if chain:
            firsts.append(chain[0]["id"])
            rest.extend(row["id"] for row in reversed(chain))
    found: list = []
    seen: set = set()
    for session_id in firsts + list(session_ids) + rest:
        if session_id not in seen:
            seen.add(session_id)
            found.append(session_id)
    return found


def muted_chats() -> Dict[str, Any]:
    chats = _chat_mute().ChatMuteStore(_cron_home()).chats()
    expanded = _same_chats([chat["session_ids"] for chat in chats])
    return {"chats": [{**chat, "session_ids": ids} for chat, ids in zip(chats, expanded)]}


def update_muted_chat(body: Any) -> Dict[str, Any]:
    module = _chat_mute()
    try:
        session_ids, seconds = module.parse(body)
        module.ChatMuteStore(_cron_home()).set_mute(_same_chats([session_ids])[0], seconds)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    return muted_chats()


# Muted chats have a bucket of their own, so a busy Cron tab can't refuse a
# mute (with words about cron).
_chat_mute_limiter = core._MintLimiter(CRON_LIMIT, CRON_WINDOW_S,
                                       message="Too many muted chat requests; try again shortly")


@router.get("/notifications/muted-chats")
async def get_muted_chats(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    return await _cron_route(profile, response, muted_chats, "status", feature="Muted chats",
                             limiter=_chat_mute_limiter)


@router.put("/notifications/muted-chats")
async def put_muted_chat(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    body = await core._read_json_body(request, CHAT_MUTE_MAX_BODY_BYTES)
    return await _cron_route(profile, response, lambda: update_muted_chat(body), "settings", feature="Muted chats",
                             limiter=_chat_mute_limiter)


# --- Replies the plugin kept quiet (quiet_turns.py) ---------------------------
#
# Conduit for desktop notifies from the gateway's message.complete. The
# plugin's turn-end hook keeps whether each chat's last reply sent a push in
# the profile's conduit-quiet-turns.json (agent process), and the desktop asks
# here before it notifies, so a reply the phone hears nothing about ([SILENT],
# a Bot Chat's answer to an update of only waits, a workstream's turn...)
# stays quiet on the computer too.

QUIET_TURNS_LIMIT = 240
_quiet_turns_limiter = core._MintLimiter(QUIET_TURNS_LIMIT, CRON_WINDOW_S,
                                         message="Too many quiet reply checks; try again shortly")
_quiet_turns_module: Any = None
_quiet_turns_lock = threading.Lock()


def _quiet_turns() -> Any:
    """quiet_turns.py in the plugin's folder, loaded once."""
    global _quiet_turns_module
    with _quiet_turns_lock:
        if _quiet_turns_module is None:
            path = os.path.join(core._plugin_root(), "quiet_turns.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_quiet_turns", path)
            if spec is None or spec.loader is None or not os.path.isfile(path):
                raise core.TokenError(501, "This plugin install is missing quiet_turns.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _quiet_turns_module = module
        return _quiet_turns_module


def quiet_turn(session_ids: list) -> Dict[str, Any]:
    """The newest reply decision for the chat ``session_ids`` names, through
    the sessions a compaction carried it through: ``{"turn": {"session_id",
    "quiet", "age_s", "place"?}}`` (``place``: the chat's job, work or
    project, push_place), or ``{"turn": None}`` when none was kept."""
    module = _quiet_turns()
    try:
        ids = module.parse_ids(session_ids)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    return {"turn": module.QuietTurnStore(_cron_home()).newest(_same_chats([ids])[0])}


@router.get("/notifications/quiet-turns")
async def get_quiet_turn(response: Response, profile: Optional[str] = None,
                         session_id: List[str] = Query(default=[])) -> Dict[str, Any]:
    return await _cron_route(profile, response, lambda: quiet_turn(session_id), "quiet-turns",
                             feature="Reply notifications", limiter=_quiet_turns_limiter)


# --- Notification clears (notifications_clear.py) -----------------------------
#
# A chat read or a wait answered on one device clears its notification on the
# others: the plugin hooks record each clear here and queue a content-free
# notifications.clear event through the relay, and clients report their own
# reads with POST /notifications/clear. Conduit for desktop polls the store
# with GET /notifications/clears?after=.

NOTIFICATIONS_CLEAR_LIMIT = 120
NOTIFICATIONS_CLEAR_WINDOW_S = 60.0
NOTIFICATIONS_CLEAR_MAX_BODY_BYTES = 16384
_notifications_clear_limiter = core._MintLimiter(
    NOTIFICATIONS_CLEAR_LIMIT, NOTIFICATIONS_CLEAR_WINDOW_S,
    message="Too many notification clear requests; try again shortly")
_notifications_clear_module: Any = None
_notifications_clear_lock = threading.Lock()


def _notifications_clear() -> Any:
    """notifications_clear.py in the plugin's folder, loaded once."""
    global _notifications_clear_module
    with _notifications_clear_lock:
        if _notifications_clear_module is None:
            path = os.path.join(core._plugin_root(), "notifications_clear.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_notifications_clear", path)
            if spec is None or spec.loader is None or not os.path.isfile(path):
                raise core.TokenError(501, "This plugin install is missing notifications_clear.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _notifications_clear_module = module
        return _notifications_clear_module


def _clear_profile(profile: Optional[str]) -> str:
    name = (profile or "").strip()
    if name and name.lower() != "current":
        return name[:80]
    try:
        return core._plugin_package_module("session_titles").current_profile("default")[:80]
    except Exception:  # noqa: BLE001 — a clear names the default profile when unknown
        return "default"


def _emit_clear_event(clear: Dict[str, Any], profile: Optional[str]) -> None:
    """Queues the content-free clear through every pairing; never fails a route."""
    try:
        client = self_update._plugin_client()
        events = core._plugin_package_module("events")
        event = events.clear_event(profile=_clear_profile(profile), **clear)
        if event:
            client.enqueue(event)
    except Exception:  # noqa: BLE001 — an older relay or install never breaks the clear
        core.logger.debug("conduit_push: couldn't queue a notification clear", exc_info=True)


def clear_notifications(body: Any, profile: Optional[str] = None) -> Dict[str, Any]:
    module = _notifications_clear()
    try:
        clear = module.validate(body)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    store = module.ClearStore(_cron_home())
    try:
        seq = store.record(clear)
    except Exception:  # noqa: BLE001 — a store fault (disk full, lock, permissions) still clears other devices
        core.logger.warning("conduit_push: couldn't record a notification clear; emitting it anyway", exc_info=True)
        try:
            # Best effort: report the newest seq still on disk so a polling client
            # keeps its cursor; if even that read fails, 0 names no recorded entry.
            seq = int(store.clears().get("seq", 0))
        except Exception:  # noqa: BLE001
            seq = 0
    _emit_clear_event(clear, profile)
    return {"seq": seq}


def notification_clears(after: Optional[str] = None) -> Dict[str, Any]:
    module = _notifications_clear()
    seq_after: Optional[int] = None
    if after is not None:
        try:
            seq_after = int(after)
        except (TypeError, ValueError):
            raise core.TokenError(400, "after must be a clear seq")
        if seq_after < 0:
            raise core.TokenError(400, "after must be a clear seq")
    return module.ClearStore(_cron_home()).clears(seq_after)


@router.post("/notifications/clear")
async def post_notifications_clear(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    body = await core._read_json_body(request, NOTIFICATIONS_CLEAR_MAX_BODY_BYTES)
    return await _cron_route(profile, response, lambda: clear_notifications(body, profile), "clear",
                             feature="Notifications", limiter=_notifications_clear_limiter)


@router.get("/notifications/clears")
async def get_notification_clears(response: Response, profile: Optional[str] = None,
                                  after: Optional[str] = None) -> Dict[str, Any]:
    return await _cron_route(profile, response, lambda: notification_clears(after), "clears",
                             feature="Notifications", limiter=_notifications_clear_limiter)


# --- Confirm prompts Hermes shows on the phone ---------------------------------
#
# Before an action the user should OK, conduit_present keeps a confirm prompt
# (present_store.py) and wakes the phone with phone.changes. Conduit reports
# what the user answered (tap or voice) and gets back the prompts still
# waiting, with the same identity fields as /conduit-settings.

PRESENT_EXCHANGE_LIMIT = 60
PRESENT_EXCHANGE_WINDOW_S = 60.0
PRESENT_MAX_BODY_BYTES = 512 * 1024  # room for 40 results with 2,000-character edits in any script, even \u-escaped
PRESENT_ANSWER_MAX_BODY_BYTES = 4096

_present_exchange_limiter = core._MintLimiter(PRESENT_EXCHANGE_LIMIT, PRESENT_EXCHANGE_WINDOW_S,
                                         message="Too many confirm prompt checks; try again shortly")
# Its own, so checks never use up what an Approve or a Reject needs.
_present_answer_limiter = core._MintLimiter(PRESENT_EXCHANGE_LIMIT, PRESENT_EXCHANGE_WINDOW_S,
                                            message="Too many confirm prompt answers; try again shortly")
_present_store_module: Any = None


def _present_store() -> Any:
    """present_store.py in the plugin's folder, loaded once."""
    global _present_store_module
    with core._calls_store_lock:
        if _present_store_module is None:
            path = os.path.join(core._plugin_root(), "present_store.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_present_store", path)
            if spec is None or spec.loader is None or not os.path.exists(path):
                raise core.TokenError(501, "This plugin install is missing present_store.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _present_store_module = module
        return _present_store_module


def exchange_present(body: Any) -> Dict[str, Any]:
    """The installation id names a device; it doesn't authenticate one. The
    dashboard's auth is the boundary, as on every route here. A profile no
    phone has paired with the relay exchanges too: Conduit for desktop can't
    pair, and its exchange is what tells the plugin a Conduit uses the profile
    (conduit_here.available, show_tool.available; notifier#1352, #1598)."""
    module = _present_store()
    try:
        return module.PresentStore(core._calls_home()).exchange(body)
    except module.PresentError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        # The store couldn't be read or written right now; the phone keeps
        # its answers and exchanges again.
        raise core.TokenError(503, "Confirm prompts are unavailable right now")


def answer_present(body: Any) -> Dict[str, Any]:
    module = _present_store()
    try:
        return {"status": module.PresentStore(core._calls_home()).answer_pushed(body)}
    except module.PresentError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "Confirm prompts are unavailable right now")


@router.post("/present/answer")
async def post_present_answer(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """Approve (``outcome`` confirmed) or Reject (declined) on a confirm
    prompt's notification, on the phone or its Watch, sent in the background
    (hermes-conduit issue 5409): ``answered``, or ``not_waiting``."""
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, PRESENT_ANSWER_MAX_BODY_BYTES)
    try:
        return {"ok": True, **(await core._run_scoped(
            profile, core._limited(_present_answer_limiter, profile, lambda: answer_present(body))))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("present answer", exc, feature="Confirm prompts")


@router.post("/present/exchange")
async def post_present_exchange(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, PRESENT_MAX_BODY_BYTES)
    try:
        return {"ok": True, **(await core._run_scoped(
            profile, core._limited(_present_exchange_limiter, profile, lambda: exchange_present(body))))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("present", exc, feature="Confirm prompts")
