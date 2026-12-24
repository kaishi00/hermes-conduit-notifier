"""Hermes is waiting on you: every chat of this profile with an approval or
a question waiting on the user, for Conduit's "Needs you" list, the counts
on its profile strip and its in-app banner (hermes-conduit issue 1705).

The waits are the ones the hooks keep in the profile's conduit-calls.json
(calls_store.note_waiting), for every chat now, whether or not alert calls
are on, and the bot's workstreams that wait on the user, each once: the ones
its Work strip counts as "needs you" (Eric, 2026-12-04). The list only reads: an approval is answered on its chat's own card
(or from its notification, POST /waiting/approval below, hermes-conduit
issue 3548), and a question on the card Conduit draws from the row's ``decision`` when
Hermes drew none in the chat (hermes-conduit issue 2556), through the relay on
a phone, through ``/waiting/answer`` on a computer (hermes-conduit issue 3626).
``replies`` are the profile's recent finished turns that weren't kept quiet
(quiet_turns.py), oldest first: a phone on Direct Connection, which no relay
push reaches, polls them with ``?after=`` (the ``at`` of its last answer's
newest reply, as the rings feed's cursor) and notifies each new one once, so
a finished reply arrives over Direct as it does by relay. With a cursor above
zero, a phone that was off the network also gets the replies it would have
been pushed, back to REPLY_AGE_S. ``questions`` are
the ones that wait past their turn (work_propose, and a clarify question kept
after it ran out), answered through the Work panel's question route. The list names the
profile's relay gateway (``gateway_id``), so that card's answer is sealed for
the pairing like a notification's (hermes-conduit issue 2683).
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core, hermes_calls, notifications, watch_local_live

router = core.router

# A wait Hermes gave up on (it denies an approval, or answers a question
# empty, after its timeout) leaves the list this long after, so a late
# answer still finds it there.
WAITING_GRACE_S = 30.0
# Hermes' clarify timeout when it can't be read.
CLARIFY_TIMEOUT_S = 3600.0
# Its own bucket: Conduit reads the list every 20 s per profile while it's
# on screen, which must never crowd out a call's presence or watch renewals
# in the calls routes' bucket.
WAITING_LIMIT = 120
WAITING_WINDOW_S = 60.0
_waiting_limiter = core._MintLimiter(WAITING_LIMIT, WAITING_WINDOW_S,
                                     message="Too many waiting-list reads; try again shortly")


def _clarify_timeout() -> Optional[float]:
    """Hermes' clarify timeout, None when it has none (0). Call in the
    profile's scope."""
    try:
        try:
            from approval.clarify_gateway import get_clarify_timeout
        except ImportError:
            from tools.clarify_gateway import get_clarify_timeout

        value = float(get_clarify_timeout())
    except Exception:  # noqa: BLE001 — an older or different Hermes
        return CLARIFY_TIMEOUT_S
    return value if value > 0 else None


def _workstream_waits(home: Any) -> list:
    """The bot's workstreams that wait on the user (``work_tool.needs_you_rows``,
    what its Work strip counts as "needs you"); none when the registry can't
    be read."""
    try:
        return core._plugin_package_module("work_tool").needs_you_rows(Path(home))
    except Exception:  # noqa: BLE001 — an unreadable registry lists the chats' waits alone
        return []


def _with_workstreams(waiting: list, works: list) -> list:
    """The chats' waits with the workstreams' (Eric, 2026-12-04: the list and
    a bot's "needs you" count read one list). A wait in a workstream's chat
    names it (``work``), so its row opens the Work panel's card; a workstream
    that waits on the user with no wait listed for its chat (cut off by a
    restart, a screen ask, an approval the hooks didn't keep) is a row of its
    own, ``kind`` "workstream" with its ``reason``, which an older Conduit
    skips."""
    by_session = {session: work for work in works for session in work["session_ids"]}
    listed = set()
    for row in waiting:
        work = next((by_session[session] for session in row["session_ids"] if session in by_session), None)
        if work is not None:
            row["work"] = work["ref"]
            listed.add(work["ref"])
    rows = waiting + [{"id": f"work-{work['ref']}", "kind": "workstream", "reason": work["reason"],
                       "work": work["ref"], "session_ids": work["session_ids"], "title": work["title"],
                       "summary": work["summary"], "questions": 0, "at": work["at"]}
                      for work in works if work["ref"] not in listed]
    return sorted(rows, key=lambda entry: entry["at"], reverse=True)


def _open_questions(home: Any) -> list:
    """The questions the bot asked that wait on the user's answer past their
    turn (work_propose, and clarify questions kept after they ran out), each
    as its card: answered with a tap through ``/workstreams/<id>/...``. A
    ``chat`` of "" is the Bot Chat's. None when the registry can't be read."""
    try:
        work_store = core._plugin_package_module("work_store")
        if not work_store.exists(Path(home)):
            return []
        work_coord = core._plugin_package_module("work_coord")
        store = work_store.Store(Path(home))
        rows = work_coord.open_questions(store)
        # Each card names the work it's about, as the Work panel's do.
        titles = store.titles([ref for row in rows for ref in work_store.proposal_refs(row)])
        cards = [work_coord.question_card(row, titles) for row in rows]
    except Exception:  # noqa: BLE001 — the waits still list
        return []
    bot_chat = ""
    if any(not card["chat"] for card in cards):
        try:
            bot_chat = core._plugin_package_module("work_tool")._bot_chat_of(Path(home))
        except Exception:  # noqa: BLE001 — the row then names no chat to open
            bot_chat = ""
    try:
        titles = core._plugin_package_module("session_titles").title
    except Exception:  # noqa: BLE001 — rows without a title still list
        titles = None
    for card in cards:
        # The chat its row opens: the one that asked, or the Bot Chat.
        card["session_ids"] = [chat for chat in (card["chat"] or bot_chat,) if chat]
        try:
            card["chat_title"] = titles(card["session_ids"][0]) if titles and card["session_ids"] else ""
        except Exception:  # noqa: BLE001
            card["chat_title"] = ""
    return cards


def _muted_chats(home: Any, session_ids: list) -> set:
    """Which of ``session_ids`` the user muted in Conduit (chat_mute.py), a
    chat it continues through compaction included: the turn-end hooks skip a
    muted chat's push, and the quiet decision doesn't say so, so the feed
    leaves it out as the push and Conduit for desktop do. None when the mutes
    can't be read, as a push goes out then."""
    if not session_ids:
        return set()
    try:
        store = notifications._chat_mute().ChatMuteStore(home)
        if not store.chats():
            return set()
        chains = notifications._same_chats([[session_id] for session_id in session_ids])
        return {session_id for session_id, chain in zip(session_ids, chains) if store.muted(chain)}
    except Exception:  # noqa: BLE001 — can't tell, so the reply feeds
        return set()


def _newest_of_older(entries: list, older_than: float) -> list:
    """``entries`` (oldest first) without each one made before ``older_than``
    that a later one of the same chat (one it continues through compaction
    is the same) and place follows."""
    ids = list(dict.fromkeys(entry["id"] for entry in entries))
    chat = {}
    if len(ids) > 1 and any(entry["at"] < older_than for entry in entries):
        try:
            chains = notifications._same_chats([[session_id] for session_id in ids])
            chat = {session_id: (chain or [session_id])[0] for session_id, chain in zip(ids, chains)}
        except Exception:  # noqa: BLE001 — each session then counts as its own chat
            pass
    seen: set = set()
    kept = []
    for entry in reversed(entries):
        key = (chat.get(entry["id"], entry["id"]), entry.get("place") or "")
        if key not in seen or entry["at"] >= older_than:
            kept.append(entry)
        seen.add(key)
    return kept[::-1]


def _recent_replies(home: Any, after: Optional[float]) -> list:
    """The profile's recent finished replies that were not kept quiet
    (quiet_turns.QuietTurnStore.since), oldest first: each reply's chat,
    when it finished (``at``), where the chat lives (``place``) and its
    title when the session store names one, composed into
    ``session_title`` the way a push's chat title reads ("place · chat").
    Each row's ``id`` is its chat and finish time together, so the same
    turn never answers twice and a chat's next turn is a new row. Every
    reply after the cursor answers at once (the store keeps at most
    MAX_TURNS): Conduit for Android, catching up after a gap, also reads its
    chat list in the same sweep, and a reply held back for a later page
    would notify from both. Past MAX_AGE_S a chat answers with its newest
    reply alone, per ``place`` (each job's report in a Bot Chat has its own):
    the phone keeps one notification per chat and can preview only the newest
    message. Nothing when the decisions can't be read, as the
    waits still list. A scheduled report shown in a Bot Chat is one too,
    with the job as its ``place`` (cron_bot_chat)."""
    try:
        module = core._plugin_package_module("quiet_turns")
        entries = module.QuietTurnStore(home).since(after)
    except Exception:  # noqa: BLE001 — the waits still list, with no replies
        return []
    # A turn that ended failed or stopped sent its failure, or nothing, never the reply.
    entries = [entry for entry in entries if not entry["quiet"] and not entry.get("failed")]
    muted = _muted_chats(home, [entry["id"] for entry in entries])
    entries = [entry for entry in entries if entry["id"] not in muted]
    entries = _newest_of_older(entries, time.time() - module.MAX_AGE_S)
    try:
        titles = core._plugin_package_module("session_titles").title
    except Exception:  # noqa: BLE001 — rows without a title still list
        titles = None
    rows = []
    for entry in entries:
        session_id = entry["id"]
        place = entry.get("place") or ""
        title = ""
        if titles is not None:
            try:
                title = titles(session_id) or ""
            except Exception:  # noqa: BLE001 — an unreadable title lists untitled
                title = ""
        heading = " · ".join(part for part in (place, title) if part)
        row: Dict[str, Any] = {"id": f"{session_id}-{int(entry['at'] * 1000)}", "kind": "reply",
                               "session_id": session_id, "session_ids": [session_id],
                               "stored_session_id": session_id, "at": entry["at"]}
        if heading:
            row["session_title"] = heading
        if place:
            row["place"] = place
        rows.append(row)
    return rows


def waiting_list(after: Any = None) -> Dict[str, Any]:
    home = core._calls_home()
    ages = {"approval": watch_local_live._hermes_approval_timeout() + WAITING_GRACE_S}
    clarify = _clarify_timeout()
    if clarify is not None:
        ages["question"] = clarify + WAITING_GRACE_S
    store = hermes_calls._calls_store().CallStore(home)
    listed: Dict[str, Any] = {"waiting": _with_workstreams(store.waiting_list(max_age=ages), _workstream_waits(home)),
                              # A card drawn from a row's ``decision`` may answer through /waiting/answer.
                              "card_answers": True}
    # The replies feed, for a Direct Connection phone polling with a cursor
    # (``after``: the ``at`` of its last answer's newest reply): answered
    # whenever a cursor came in, so the poll can tell a feed-capable host
    # from one that never had replies, and without one only when there are
    # replies to show, so a plain waits read stays byte-for-byte what it was.
    cursor = after if isinstance(after, (int, float)) and not isinstance(after, bool) \
        and math.isfinite(after) and after >= 0 else None
    replies = _recent_replies(home, cursor)
    if replies or cursor is not None:
        listed["replies"] = replies
        listed["now"] = time.time()
    questions = _open_questions(home)
    if questions:
        listed["questions"] = questions
    # The relay gateway this profile pairs through: a question's card drawn
    # from its row answers through the relay, sealed for this gateway's key
    # on an end-to-end encrypted pairing, and the card came from no push
    # that would have named it (hermes-conduit#2683).
    main = core._load_pairing_state(core._pairing_state_path()) or {}
    gateway_id = main.get("gateway_id")
    if isinstance(gateway_id, str) and gateway_id.strip():
        listed["gateway_id"] = gateway_id.strip()
        # Each device the profile is paired with answers through its own
        # pairing's gateway (hermes-conduit#2758): the main one's above, every
        # device's here by installation id.
        gateways = {}
        for state in (main, *(other for _key, other in core._device_pairings(main))):
            key, gateway = core._installation_key(state.get("installation_id")), state.get("gateway_id")
            if key and isinstance(gateway, str) and gateway.strip():
                gateways[key] = gateway.strip()
        if gateways:
            listed["gateways"] = gateways
    return listed


@router.get("/waiting")
async def get_waiting(response: Response, profile: Optional[str] = None,
                      after: Optional[float] = None) -> Dict[str, Any]:
    """Every wait on the user, and — with ``after`` (epoch seconds, the
    ``at`` of the caller's last answer's newest reply) — the finished
    replies since it, for a Direct Connection phone to notify from."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(_waiting_limiter, profile, lambda: waiting_list(after))))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("waiting list", exc, feature="Calls")


# A tap on a card is small: its request, question and answer.
WAITING_ANSWER_MAX_BODY_BYTES = 16 * 1024
_answer_limiter = core._MintLimiter(WAITING_LIMIT, WAITING_WINDOW_S,
                                    message="Too many answers; try again shortly")


def answer_card(body: Any) -> Dict[str, Any]:
    """The answer to a question tapped on the card Conduit drew from its row's
    ``decision`` (Conduit for desktop, which no notification reaches): the
    clarify loop takes it as it takes a call's (hermes-conduit issue 3626)."""
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object")
    store = hermes_calls._calls_store().CallStore(core._calls_home())
    try:
        # Past Hermes' clarify timeout (and the list's grace) nobody takes the answer, as the list no longer shows it.
        clarify = _clarify_timeout()
        return store.answer_card(body.get("request_id"), body.get("question_id"), body.get("answer"),
                                 max_age=None if clarify is None else clarify + WAITING_GRACE_S)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))


@router.post("/waiting/answer")
async def post_waiting_answer(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, WAITING_ANSWER_MAX_BODY_BYTES)
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(_answer_limiter, profile, lambda: answer_card(body))))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("waiting answer", exc, feature="Calls")


# Approve or Deny on an approval's notification, sent from the phone in the
# background (hermes-conduit issue 3548): a small body, and the waiting
# list's bucket, which a tap now and then never strains.
APPROVAL_ANSWER_MAX_BODY_BYTES = 4096


def _answer_pushed_approval(store: Any, body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object")
    try:
        return store.answer_pushed_approval(body.get("session_id"), choice=body.get("choice"),
                                            command_sha=body.get("command_sha"))
    except ValueError as exc:
        raise core.TokenError(400, str(exc))


@router.post("/waiting/approval")
async def post_waiting_approval(request: Request, response: Response,
                                profile: Optional[str] = None) -> Dict[str, Any]:
    """Approve (``choice`` once) or Deny (deny) on an approval's
    notification: ``session_id`` is its chat, ``command_sha`` the command the
    notification showed (calls_store.answer_pushed_approval). Answered once
    Hermes took it ("answered"), or why not: ``not_waiting``, ``changed``
    (another command waits now), ``refused`` (one the notification couldn't
    show), ``too_late``, ``failed`` or ``unconfirmed``."""
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, APPROVAL_ANSWER_MAX_BODY_BYTES)
    stores: list = []

    def answer() -> Dict[str, Any]:
        stores.append(hermes_calls._calls_store().CallStore(core._calls_home()))
        return _answer_pushed_approval(stores[0], body)

    try:
        result = await core._run_scoped(profile, core._limited(_waiting_limiter, profile, answer))
        if "answer_id" not in result:
            return {"ok": True, **result}
        return {"ok": True, **(await hermes_calls._approval_delivered_async(stores[0], result))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("approval answer", exc, feature="Notifications")
