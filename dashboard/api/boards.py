"""Boards: the ticks on conduit_show's checklist cards, interactive cards'
state, the cards a reply writes as markup, the taps on its cards'
buttons, the boards agents showed in group rooms, the boards Hermes Desktop draws, the diffs too long
for a card to carry, and the rounds of review cards, kept on the host."""

from __future__ import annotations

import importlib.util
import os
import threading
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Query, Request, Response

from . import core, self_update

router = core.router


# --- Checklist ticks ------------------------------------------------------------
#
# A checklist card (conduit_show) keeps its ticks here, so every one of the
# user's Conduits shows the same ones and Hermes hears what changed at the
# chat's next turn (checklist_store.note, from the pre_llm_call hook). Conduit
# reads a chat's ticks when it draws a checklist and sends a checklist's whole
# state on every tick.

CHECKLIST_MAX_BODY_BYTES = 32 * 1024
NO_STORE = {"Cache-Control": "no-store"}

_checklist_limiter = core._MintLimiter(240, 60.0, message="Too many checklist changes; try again shortly")
_checklist_store_module: Any = None
_checklist_store_lock = threading.Lock()


def _checklist_store() -> Any:
    """checklist_store.py in the plugin's folder, loaded once."""
    global _checklist_store_module
    with _checklist_store_lock:
        if _checklist_store_module is None:
            path = os.path.join(core._plugin_root(), "checklist_store.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_checklist_store", path)
            if spec is None or spec.loader is None or not os.path.exists(path):
                raise core.TokenError(501, "This plugin install is missing checklist_store.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _checklist_store_module = module
        return _checklist_store_module


def read_checklists(sessions: List[str]) -> Dict[str, Any]:
    module = _checklist_store()
    try:
        return {"ticks": module.ChecklistStore(core._calls_home()).ticks(sessions)}
    except module.ChecklistError as exc:
        raise core.TokenError(400, str(exc))


def save_checklist(body: Any) -> Dict[str, Any]:
    module = _checklist_store()
    try:
        return {"ticks": module.ChecklistStore(core._calls_home()).save(body)}
    except module.ChecklistError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "Checklist ticks can't be saved right now")


@router.get("/boards/checklists")
async def get_board_checklists(request: Request, response: Response, profile: Optional[str] = None,
                               session: List[str] = Query(default=[])) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return await core._run_scoped(profile, core._limited(_checklist_limiter, profile,
                                                             lambda: read_checklists(session)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("board-checklists", exc, feature="Checklist ticks")


@router.post("/boards/checklists")
async def post_board_checklists(request: Request, response: Response,
                                profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    body = await core._read_json_body(request, CHECKLIST_MAX_BODY_BYTES)
    try:
        return await core._run_scoped(profile, core._limited(_checklist_limiter, profile,
                                                             lambda: save_checklist(body)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("board-checklists", exc, feature="Checklist ticks")


# --- Interactive cards' state ---------------------------------------------------
#
# An interactive card (a composed card with state and code) runs on the
# device; Conduit saves its state here once the user stops changing it, so
# every one of their Conduits draws it the same, and Hermes hears what
# changed at the chat's next turn (card_state_store.note, from the
# pre_llm_call hook).

# The largest state a card holds (24 lists of 100 texts of 200 characters,
# each up to 4 bytes) with its JSON, and the chat's ids around it.
CARD_STATE_MAX_BODY_BYTES = 3 * 1024 * 1024

_card_state_limiter = core._MintLimiter(240, 60.0, message="Too many card changes; try again shortly")


def read_card_states(sessions: List[str]) -> Dict[str, Any]:
    module = core._plugin_package_module("card_state_store")
    try:
        return {"states": module.CardStateStore(core._calls_home()).states(sessions)}
    except module.CardStateError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "Cards can't be read right now")


def save_card_state(body: Any) -> Dict[str, Any]:
    module = core._plugin_package_module("card_state_store")
    try:
        return {"states": module.CardStateStore(core._calls_home()).save(body)}
    except module.CardStateError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "The card can't be saved right now")


@router.get("/boards/card-state")
async def get_board_card_state(request: Request, response: Response, profile: Optional[str] = None,
                               session: List[str] = Query(default=[])) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return await core._run_scoped(profile, core._limited(_card_state_limiter, profile,
                                                             lambda: read_card_states(session)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("card-state", exc, feature="Interactive cards")


@router.post("/boards/card-state")
async def post_board_card_state(request: Request, response: Response,
                                profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    body = await core._read_json_body(request, CARD_STATE_MAX_BODY_BYTES)
    try:
        return await core._run_scoped(profile, core._limited(_card_state_limiter, profile,
                                                             lambda: save_card_state(body)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("card-state", exc, feature="Interactive cards")


# --- Cards written in a reply ---------------------------------------------------
#
# A reply's ``ui`` block is a card written as markup (card_markup). Conduit
# sends what it has of each block, again and again while the reply streams,
# and draws the cards that come back; a whole one it can keep. Nothing is
# kept here.

REPLY_CARDS_MAX_BODY_BYTES = 1024 * 1024

# A reply being written asks a few times a second, on each of the user's Conduits.
_reply_card_limiter = core._MintLimiter(1200, 60.0, message="Too many cards at once; try again shortly")


def compile_reply_cards(body: Any) -> Dict[str, Any]:
    module = core._plugin_package_module("card_markup")
    # A picture a card names by its query is found as the card is drawn.
    pictures = core._plugin_package_module("card_pictures")
    asked = body.get("blocks") if isinstance(body, dict) else None
    if not isinstance(asked, list) or not asked or len(asked) > module.MAX_BLOCKS:
        raise core.TokenError(400, f"blocks is a list of 1 to {module.MAX_BLOCKS} blocks")
    cards: List[Optional[Dict[str, Any]]] = []
    for block in asked:
        if not isinstance(block, dict) or not isinstance(block.get("markup"), str):
            raise core.TokenError(400, "A block needs its markup")
        # The values a tool's answer gives it: the state saved for the card never sets one back.
        filled: List[str] = []
        card = module.compile_card(block["markup"], final=block.get("final") is True, pictures=pictures.wanted, filled=filled)
        cards.append(None if card is None else {
            "card": card, "markdown": module.markdown(card), **({"filled": filled} if filled else {})})
    return {"cards": cards}


@router.post("/boards/ui")
async def post_reply_cards(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    body = await core._read_json_body(request, REPLY_CARDS_MAX_BODY_BYTES)
    try:
        return await core._run_scoped(profile, core._limited(_reply_card_limiter, profile,
                                                             lambda: compile_reply_cards(body)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("ui-cards", exc, feature="Cards in a reply")


# --- A card taken out of Conduit --------------------------------------------------
#
# Copying a card's text and saving its tables: Conduit sends the card as it's
# drawn, with what the user set on it, and nothing is kept (card_export).

# A card full of tables is about 2.5 MB.
EXPORT_MAX_BODY_BYTES = 4 * 1024 * 1024
_export_limiter = core._MintLimiter(60, 60.0, message="Too many exports; try again shortly")


def export_card(body: Any) -> Dict[str, Any]:
    exported = core._plugin_package_module("card_export").export(body.get("card") if isinstance(body, dict) else None)
    if exported is None:
        raise core.TokenError(400, "Expected a JSON object with a card Conduit draws")
    return exported


@router.post("/boards/export")
async def post_board_export(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    body = await core._read_json_body(request, EXPORT_MAX_BODY_BYTES)
    try:
        return await core._run_scoped(profile, core._limited(_export_limiter, profile, lambda: export_card(body)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("card-export", exc, feature="Cards")


# --- Taps on a card's buttons ---------------------------------------------------
#
# A card's tap button (conduit_show, issue 1946): Conduit posts the tap here,
# then sends the user's message about it, and that message's turn hears the
# tap with the card the user saw (card_actions.note, from the pre_llm_call
# hook).

# A tap carries the card as the chat holds it, and a diff card keeps a whole
# diff of up to 150 lines of 1,000 characters each, up to 4 bytes apiece in
# UTF-8 (about 600 KB), so the cap leaves it room.
TAP_MAX_BODY_BYTES = 1024 * 1024
_tap_limiter = core._MintLimiter(60, 60.0, message="Too many taps; try again shortly")
# Drops count on their own, so taps that used up the minute never keep their
# own cancellations from landing.
_drop_limiter = core._MintLimiter(60, 60.0, message="Too many drops; try again shortly")


def save_tap(body: Any) -> Dict[str, Any]:
    module = core._plugin_package_module("card_actions")
    try:
        return module.TapStore(core._calls_home()).save(body)
    except module.TapError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "The tap can't be saved right now")


@router.post("/boards/taps")
async def post_board_tap(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    body = await core._read_json_body(request, TAP_MAX_BODY_BYTES)
    try:
        return await core._run_scoped(profile, core._limited(_tap_limiter, profile, lambda: save_tap(body)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("card-taps", exc, feature="Card buttons")


def drop_tap(tap_id: Optional[str]) -> Dict[str, Any]:
    module = core._plugin_package_module("card_actions")
    try:
        return module.TapStore(core._calls_home()).drop(tap_id)
    except module.TapError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "The tap can't be dropped right now")


@router.delete("/boards/taps")
async def delete_board_tap(request: Request, response: Response, profile: Optional[str] = None,
                           id: Optional[str] = None) -> Dict[str, Any]:  # noqa: A002 — the query's name
    """Forgets a tap whose message Conduit didn't send."""
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return await core._run_scoped(profile, core._limited(_drop_limiter, profile, lambda: drop_tap(id)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("card-taps", exc, feature="Card buttons")


# --- Boards in group rooms -------------------------------------------------------
#
# A board an agent showed in a room this host runs (room_boards, kept in the
# root home for every profile's agents): Conduit reads a room's boards and
# draws each under the next message its agent posts there.

_room_boards_limiter = core._MintLimiter(240, 60.0, message="Too many room board reads; try again shortly")


def read_room_boards(room_id: Optional[str]) -> Dict[str, Any]:
    module = core._plugin_package_module("room_boards")
    root = core._plugin_package_module("room_identity").root_home(core._calls_home())
    try:
        return {"boards": module.RoomBoards(root).room(room_id)}
    except ValueError as exc:
        raise core.TokenError(400, str(exc))


@router.get("/boards/rooms")
async def get_room_boards(request: Request, response: Response, profile: Optional[str] = None,
                          room_id: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    self_update._owner_only(request, "Reading a room's boards")
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return await core._run_scoped(profile, core._limited(_room_boards_limiter, profile,
                                                             lambda: read_room_boards(room_id)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("room-boards", exc, feature="Boards in rooms")


# --- Boards in Hermes Desktop ----------------------------------------------------
#
# A board shown in a Desktop chat (room_boards.DesktopBoards, in the root home,
# since Desktop's half is one for every profile): the half draws it where the
# agent's reply writes ::conduit-board{id="cb-…"}, and says it's loaded, so the
# agent is asked for that line only where it will be drawn.

_desktop_boards_limiter = core._MintLimiter(240, 60.0, message="Too many board reads; try again shortly")


def _desktop_boards() -> Any:
    module = core._plugin_package_module("room_boards")
    root = core._plugin_package_module("room_identity").root_home(core._calls_home())
    return module.DesktopBoards(root)


def read_desktop_board(board_id: Optional[str]) -> Dict[str, Any]:
    try:
        board = _desktop_boards().get(board_id)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    if board is None:
        raise core.TokenError(404, "That board is gone")
    return {"board": board}


def note_desktop_half(body: Any = None) -> Dict[str, Any]:
    gone = isinstance(body, dict) and body.get("gone") is True
    try:
        _desktop_boards().saw_half(gone=gone)
    except OSError:
        raise core.TokenError(503, "The plugin couldn't note Desktop's half right now")
    return {"ok": True}


@router.get("/boards/desktop")
async def get_desktop_board(request: Request, response: Response, profile: Optional[str] = None,
                            id: Optional[str] = None) -> Dict[str, Any]:  # noqa: A002 — the query's name
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return await core._run_scoped(profile, core._limited(_desktop_boards_limiter, profile,
                                                             lambda: read_desktop_board(id)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("desktop-boards", exc, feature="Boards in Hermes Desktop")


@router.post("/boards/desktop/seen")
async def post_desktop_half_seen(request: Request, response: Response,
                                 profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    body = await core._read_json_body(request, 1024)
    try:
        return await core._run_scoped(profile, core._limited(_desktop_boards_limiter, profile,
                                                             lambda: note_desktop_half(body)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("desktop-boards", exc, feature="Boards in Hermes Desktop")


# --- Diffs kept for their cards ------------------------------------------------
#
# A diff card too long for conduit_show's answer to carry whole lists its
# files and names an id (room_boards.KeptDiffs, in the root home); Conduit and
# the Desktop half read the whole diff here when the user opens a file. The half
# asks with Hermes Desktop's ticket for one profile, so this isn't the owner's
# alone: the id is all a reader needs.

_kept_diffs_limiter = core._MintLimiter(240, 60.0, message="Too many diff reads; try again shortly")


def read_kept_diff(diff_id: Optional[str]) -> Dict[str, Any]:
    module = core._plugin_package_module("room_boards")
    root = core._plugin_package_module("room_identity").root_home(core._calls_home())
    try:
        diff = module.KeptDiffs(root).get(diff_id)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    if diff is None:
        raise core.TokenError(404, "That diff is gone")
    return {"diff": diff}


@router.get("/boards/diffs")
async def get_kept_diff(request: Request, response: Response, profile: Optional[str] = None,
                        id: Optional[str] = None) -> Dict[str, Any]:  # noqa: A002 — the query's name
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return await core._run_scoped(profile, core._limited(_kept_diffs_limiter, profile,
                                                             lambda: read_kept_diff(id)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("diff-cards", exc, feature="Diff cards")


# --- Reviews kept for their cards ----------------------------------------------
#
# A review card (conduit_show) carries its options' labels and ids; the pages
# they open are kept round by round on the host (review_store.KeptReviews, in
# the root home), and Conduit reads a round here when the user opens the
# review, with the marks sent on it.

_kept_reviews_limiter = core._MintLimiter(240, 60.0, message="Too many review reads; try again shortly")


def read_kept_review(review_id: Optional[str], number: Optional[str]) -> Dict[str, Any]:
    module = core._plugin_package_module("review_store")
    root = core._plugin_package_module("room_identity").root_home(core._calls_home())
    try:
        review = module.KeptReviews(root).read(review_id, number)
    except ValueError as exc:
        raise core.TokenError(400, str(exc))
    if review is None:
        raise core.TokenError(404, "That review is gone")
    return {"review": review}


@router.get("/boards/reviews")
async def get_kept_review(request: Request, response: Response, profile: Optional[str] = None,
                          id: Optional[str] = None,  # noqa: A002 — the query's name
                          round: Optional[str] = None) -> Dict[str, Any]:  # noqa: A002 — the query's name
    response.headers["Cache-Control"] = "no-store"
    self_update._owner_only(request, "Reading a kept review")
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return await core._run_scoped(profile, core._limited(_kept_reviews_limiter, profile,
                                                             lambda: read_kept_review(id, round)))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("review-cards", exc, feature="Review cards")
