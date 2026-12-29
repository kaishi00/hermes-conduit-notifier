"""The chats a guest may see, and the chat lists and pages they read (guest access, stage 2).

``can_see`` is the one rule. A chat the guest lane started is in the turn
ledger; one it doesn't know is the owner's own, visible to a Shared guest only
if it is a plain chat:

* Private guest: only the chats they started (``started_by`` is their id). The
  ledger alone decides: Hermes is never consulted, so the id of someone else's
  chat reads nothing.
* Shared guest: a chat on one of their bots that isn't Private (a Private chat
  is its starter's alone), whoever started it. A guest also sees their own
  Private chats from before their mode changed to Shared: a mode applies to new
  chats only.
* Never visible to a guest: a group room's session (``room_rules.in_a_room``,
  a ``bot_room`` source or a room's session id), a workstream (``work_store``'s
  registry), a Bot Chat (``session_titles.BOT_CHAT_TITLE``), a cron run, a
  subagent's or tool's session, a child or hidden or archived session: what
  the app's chat list leaves out.

A revoked guest sees nothing, and what can't be checked (a ledger or room read
that raises) isn't visible: a refusal, with no Hermes read.

``list_for`` and ``page_for`` read Hermes' API server through ``guest_turns``.
Both take ``home`` as ``room_rules`` does: the Hermes root or any profile's home.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Mapping, Optional

from . import guest_ledger, guest_records, guest_turns, room_rules, session_titles

logger = logging.getLogger(__name__)

UNKNOWN_GUEST_NAME = "Guest"
# Hermes sources that are never a person's chat.
# The guest lane's own source is one too: a session of it the ledger doesn't know
# (no turns.db, or the ledger write after create_chat failed) isn't the owner's
# chat, and may be a Private guest's.
_NOT_CHAT_SOURCES = frozenset({"cron", "subagent", "tool", room_rules.ROOM_SOURCE, guest_turns.SOURCE})
# The most rows a list reads from Hermes to fill one page of the guest's list.
LIST_LIMIT = 50
_READ_ROWS = 200
_READ_PAGES = 5


class GuestRefused(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def can_see(guest: guest_records.Guest, chat: Optional[guest_ledger.Chat], session: Optional[dict],
            ledger: guest_ledger.Ledger, *, home: Any = None,
            workstreams: Optional[frozenset] = None, private_ids: Optional[frozenset] = None) -> bool:
    """Whether ``guest`` may see this chat. ``chat`` is the ledger's row for it
    (None when the ledger doesn't know it) and ``session`` Hermes' metadata (None
    when not read; a Private guest's answer never needs it). ``home`` and
    ``workstreams`` (the workstream session ids) and ``private_ids`` (the Private
    chats' ids), both read when None, are for the owner's own chats."""
    if not guest.active:
        return False
    if chat is not None:
        if chat.profile_identity is not None and dict(getattr(guest, "identities", ())).get(chat.profile) != chat.profile_identity:
            return False
        if chat.profile not in getattr(guest, "live_bots", guest.bots):
            return False
        if guest.mode == "private" or chat.mode == "private":
            return chat.started_by == guest.id
        return True
    if guest.mode == "private" or not isinstance(session, dict):
        return False
    session_id = session.get("id")
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        if session_id in (ledger.private_chat_ids() if private_ids is None else private_ids):
            return False
        return _plain_chat(session, home, workstreams)
    except Exception as exc:  # noqa: BLE001 — what can't be checked isn't visible
        logger.info("Guest chat visibility unreadable (%s): hidden", type(exc).__name__)
        return False


def list_for(guest: guest_records.Guest, profile: str, ledger: guest_ledger.Ledger, home: Any, *,
             names: Optional[Mapping[str, str]] = None) -> list[dict]:
    """The chats of ``profile`` the guest may see, newest first (up to LIST_LIMIT):
    ``{id, title, updated_at, started_by: {id, name} | "owner", mine}``. Raises
    GuestRefused ``not_yours`` for a bot that isn't the guest's, ``unavailable``
    when the ledger or the workstream registry can't be read (never a partial
    list), and what ``guest_turns`` raises when the API server can't answer."""
    if guest.active and profile in guest.stale_bots:
        raise GuestRefused("stale_bot")
    if guest.active and profile in guest.unavailable_bots:
        raise GuestRefused("unavailable")
    if not guest.active or profile not in guest.live_bots:
        raise GuestRefused("not_yours")
    profile_home = _profile_home(home, profile)
    api_url, api_key = guest_turns.api_endpoint(profile_home, profile)
    workstreams: Optional[frozenset] = None
    shown: list[dict] = []
    seen: set[str] = set()
    try:
        private_ids = ledger.private_chat_ids()
        offset = 0
        for _ in range(_READ_PAGES):
            rows = guest_turns.list_sessions(api_url, api_key, limit=_READ_ROWS, offset=offset)
            # Hermes back-fills every pinned session onto every page past the limit:
            # the window moves by the page size, and a page of only repeats is the end.
            fresh = [row for row in rows if row["id"] not in seen]
            seen.update(row["id"] for row in fresh)
            chats = ledger.chats([row["id"] for row in fresh])
            for row in fresh:
                if row.get("archived"):
                    continue
                chat = chats.get(row["id"])
                if chat is not None and chat.profile != profile:
                    continue  # the same id on another bot's list isn't this chat
                if chat is None and workstreams is None and guest.mode != "private":
                    workstreams = _workstream_ids(profile_home)
                if can_see(guest, chat, row, ledger, home=profile_home, workstreams=workstreams,
                           private_ids=private_ids):
                    shown.append(_list_row(guest, row, chat, names or {}))
                    if len(shown) >= LIST_LIMIT:
                        return shown
            if len(rows) < _READ_ROWS or not fresh:
                break
            offset += _READ_ROWS
    except guest_turns.GuestTurnError:
        raise
    except Exception as exc:  # noqa: BLE001 — a failed ledger or registry read never gives a partial list
        logger.info("Guest chat list unreadable (%s): refused", type(exc).__name__)
        raise GuestRefused("unavailable") from None
    return shown


def page_for(guest: guest_records.Guest, chat_id: str, before: Optional[int], ledger: guest_ledger.Ledger,
             home: Any, *, names: Optional[Mapping[str, str]] = None, files: Any = None) -> dict:
    """One page of the chat's messages (``guest_turns.read_messages``), older than
    message ``before``. Raises GuestRefused ``not_yours``, before any Hermes read
    when the ledger's view alone refuses it. A chat the ledger doesn't know is
    the owner's: its metadata is read first, on each of the guest's bots.
    ``unavailable`` (transient, as ``list_for``) when the ledger can't be
    read, with nothing read from Hermes."""
    if not isinstance(chat_id, str) or not chat_id:
        raise GuestRefused("not_yours")
    try:
        chat = ledger.chat(chat_id)
        if chat is not None and guest.active and chat.profile in guest.stale_bots:
            raise GuestRefused("stale_bot")
        if chat is not None and guest.active and chat.profile in guest.unavailable_bots:
            raise GuestRefused("unavailable")
        if chat is not None and not can_see(guest, chat, None, ledger):
            raise GuestRefused("not_yours")
    except guest_ledger.LedgerReadError:
        logger.info("Guest chat page unreadable (LedgerReadError): refused")
        raise GuestRefused("unavailable") from None
    if chat is not None:
        profile = chat.profile
        endpoint = guest_turns.api_endpoint(_profile_home(home, profile), profile)
    elif guest.mode == "private" or not guest.active:
        raise GuestRefused("not_yours")
    else:
        profile, endpoint = _find_owner_chat(guest, chat_id, ledger, home)
    try:
        page = _read_page(endpoint, chat_id, before, _profile_home(home, profile), ledger)
    except guest_turns.GuestTurnError as exc:
        if exc.code == "not_found":
            raise GuestRefused("not_yours") from None
        raise
    # Media presentation removes file references before the author frame. Verify
    # retry notes against the original text, including those references.
    raw = {m["id"]: m["text"] for m in page["messages"] if m["role"] == "user"}
    shown = with_media(page, guest, chat, files, chat_id, profile)
    return _with_authors(shown, chat, names or {}, ledger, chat_id, raw)


_PAGE = 40  # messages, as guest_turns.read_messages reads


def _read_page(endpoint: tuple, chat_id: str, before: Optional[int], profile_home: Path, ledger: guest_ledger.Ledger) -> dict:
    """``guest_turns.read_messages``' page, a row Hermes joined shown as the messages it holds (guest_joined)."""
    from . import guest_joined  # carried_display, which it reads, loads with Hermes' store alone

    def sent(text: str) -> bool:
        return guest_turns.prompt_digest(text) in ledger.sent_prompts(chat_id)

    row = guest_joined.row_before(before)
    whole = row == before  # asked with a row's own id: every message of the rows before it is before it
    while True:
        page = guest_turns.read_messages(*endpoint, chat_id, before=row, limit=_PAGE)
        try:
            messages = [message for message in guest_joined.split(page["messages"], profile_home, sent)
                        if whole or message["id"] < before]
        except (guest_joined.Unreadable, guest_ledger.LedgerReadError) as exc:
            logger.info("Guest chat page unreadable (%s): refused", type(exc).__name__)
            raise GuestRefused("unavailable") from None
        if messages or not page["more"] or not page["messages"]:
            return {**page, "messages": messages[-_PAGE:], "more": page["more"] or len(messages) > _PAGE}
        row = page["messages"][0]["id"]  # none of these is shown: a page with none and more would end a client's paging


def with_media(page: dict, guest: guest_records.Guest, chat: Optional[guest_ledger.Chat], files: Any,
               chat_id: str, profile: Optional[str] = None) -> dict:
    """Each message as a guest reads it (``guest_files.shown_text``), with an offer
    for each file it names or picture it sent that the guest may fetch
    (``files``, a GuestFiles; none without it) and its conduit_show cards. A
    picture it sent that can't be offered is counted in ``missing_pictures``,
    so a picture-only message still shows."""
    from . import guest_files  # guest_files' offers check chats with this module

    messages = []
    for message in page["messages"]:
        raw = message.get("text") or ""
        out = {key: value for key, value in message.items() if key not in ("show", "pictures")}
        out["text"] = guest_files.shown_text(raw)
        offered: list[dict] = []
        pictures = list(message.get("pictures") or ())
        missing = len(pictures)
        if files is not None:
            paths = guest_files.references_in(raw)
            if message.get("role") == "user":
                # A user's message offers only the uploads it sent: a path a guest typed is no file of theirs.
                kept_root = os.path.realpath(guest_files.files_root(files.root))
                paths = [p for p in paths if _real_or_none(p, kept_root)]
            picture_paths = []
            for digest in pictures:
                upload = ledger_upload = None
                try:
                    ledger_upload = files.ledger.upload_in_chat(chat_id, digest)
                except Exception as exc:  # noqa: BLE001 - a picture that can't be found isn't offered
                    logger.info("A guest picture's upload unreadable (%s)", type(exc).__name__)
                if ledger_upload is not None:
                    upload = str(guest_files.files_root(files.root) / ledger_upload["folder"] / ledger_upload["name"])
                if upload is not None:
                    picture_paths.append(upload)
                    if upload not in paths:
                        paths.append(upload)
            offered_paths = set()
            for path in paths:
                entry = files.offer(guest, path, chat=chat, chat_id=chat_id, bot=profile)
                if entry is not None:
                    offered_paths.add(path)
                    if all(entry["file"] != seen["file"] for seen in offered):
                        offered.append(entry)
            missing = len(pictures) - sum(1 for path in picture_paths if path in offered_paths)
        if offered:
            out["files"] = offered
        if missing:
            out["missing_pictures"] = missing  # pictures sent that can't be fetched: drawn as a placeholder
        cards = guest_files.cards_of(message.get("show"))
        if cards is not None:
            out["cards"] = cards
        if out["text"] or offered or missing or cards is not None or out.get("tools"):
            messages.append(out)
    return {**page, "messages": messages}


def _real_or_none(path: str, kept_root: str) -> bool:
    """Whether ``path`` really leads into ``kept_root``; a path no file can have (a NUL) doesn't."""
    try:
        return os.path.realpath(path).startswith(kept_root + os.sep)
    except (OSError, ValueError):
        return False


def _find_owner_chat(guest: guest_records.Guest, chat_id: str, ledger: guest_ledger.Ledger,
                     home: Any) -> tuple[str, tuple[str, str]]:
    """The profile and API endpoint of a chat the ledger doesn't know, once
    Hermes' metadata for it says a Shared guest may see it."""
    failure: Optional[guest_turns.GuestTurnError] = None
    for profile in getattr(guest, "live_bots", guest.bots):
        profile_home = _profile_home(home, profile)
        try:
            endpoint = guest_turns.api_endpoint(profile_home, profile)
            session = guest_turns.get_session(*endpoint, chat_id)
        except guest_turns.GuestTurnError as exc:
            failure = exc
            continue
        if session is None:
            continue
        if not can_see(guest, None, session, ledger, home=profile_home):
            raise GuestRefused("not_yours")
        return profile, endpoint
    if failure is not None:
        raise failure
    raise GuestRefused("not_yours")


def _plain_chat(session: dict, home: Any, workstreams: Optional[frozenset]) -> bool:
    """Whether the owner's session is a chat as the app's chat list shows one.
    Raises when the rooms or the workstream registry can't be read."""
    session_id = session["id"]
    source = str(session.get("source") or "").strip().lower()
    if source in _NOT_CHAT_SOURCES or room_rules.ROOM_SESSION_ID.fullmatch(session_id):
        return False
    if session.get("parent_session_id") or session.get("hidden") or session.get("archived") \
            or session.get("is_internal_child"):
        return False
    if " ".join(str(session.get("title") or "").split()) == session_titles.BOT_CHAT_TITLE:
        return False
    if room_rules.in_a_room(session_id, home):
        return False
    if workstreams is None:
        workstreams = _workstream_ids(home)
    return session_id not in workstreams


def _workstream_ids(home: Any) -> frozenset:
    from . import work_store  # a registry read, raising when it can't be read

    return frozenset(work_store.Store(Path(home)).session_ids())


def _profile_home(home: Any, profile: str) -> Path:
    """``profile``'s home, from the Hermes root or any profile's home."""
    home = Path(home)
    root = home.parent.parent if home.parent.name == "profiles" else home
    return root if profile == "default" else root / "profiles" / profile


def _list_row(guest: guest_records.Guest, row: dict, chat: Optional[guest_ledger.Chat],
              names: Mapping[str, str]) -> dict:
    if chat is None or chat.started_by == "owner":
        started_by: Any = "owner"
    else:
        started_by = {"id": chat.started_by, "name": _name(chat.started_by, names)}
    return {"id": row["id"], "title": row["title"], "updated_at": row["updated_at"],
            "started_by": started_by, "mine": chat is not None and chat.started_by == guest.id}


def _name(guest_id: str, names: Mapping[str, str]) -> str:
    name = names.get(guest_id)
    return name if isinstance(name, str) and name.strip() else UNKNOWN_GUEST_NAME


# A guest turn's framing (guest_handlers.framed_message): who is writing, then a retry's note.
_FRAME = re.compile(r"\A\[(?P<name>[^\]\n]{1,200}) is writing\.\]\n")
_NOTE_PREFIX = "[An earlier attempt at this message"
_RETRY_NOTE = re.compile(r"\A" + re.escape(_NOTE_PREFIX) + r" [^\n]*\]\n")


# A guest's reminder as it's written into their chat (guest_reminders): a note, so no turn answers it.
_REMINDER = re.compile(r"\A\[Reminder for [^\]\n]{1,200}: shown in the chat, no reply asked for\]\n")


def reminder_note(name: str, text: str) -> str:
    return f"[Reminder for {name}: shown in the chat, no reply asked for]\n{text}"


_INSIDE = re.compile(r"\n\n(?=\[)")


def names_its_writer(text: str, noted: bool) -> bool:
    """Whether a stored user row's first line says whose words it is: a guest's, or (``noted``) a reminder's."""
    return bool(_FRAME.match(text) or (noted and _REMINDER.match(text.lstrip())))


def starts_inside(text: str) -> bool:
    """Whether another message's first line follows a blank line in ``text``."""
    return any(_FRAME.match(text[at.end():]) or _REMINDER.match(text[at.end():]) for at in _INSIDE.finditer(text))


def quote_guest_markers(text: str) -> str:
    """Label literal guest lines before adding trusted framing. Keep line endings,
    and don't rely on indentation surviving a client's whitespace trimming."""
    lines = []
    for line in text.splitlines(keepends=True):
        candidate = line.strip() + "\n"
        if _FRAME.match(candidate) or candidate.startswith(_NOTE_PREFIX):
            line = "Guest text: " + line
        lines.append(line)
    return "".join(lines)


def _with_authors(page: dict, chat: Optional[guest_ledger.Chat], names: Mapping[str, str],
                  ledger: guest_ledger.Ledger, chat_id: str, raw: Mapping[int, str]) -> dict:
    """Each user message with its author, and a guest's without the framing
    their turn sent Hermes. Hermes keeps no author per message: a message a
    guest's turn sent starts with its framing line, which names them (by id
    where one guest has that name); any other user message is the owner's
    (``"owner"``), a Private chat's unframed ones included."""
    private_guest = chat is not None and chat.mode == "private" and chat.started_by != "owner"
    by_name: dict[str, list[str]] = {}
    for guest_id, name in names.items():
        by_name.setdefault(name, []).append(guest_id)
    retry_prompts = None
    messages = []
    for message in page["messages"]:
        noted = bool(message.get("note"))
        message = {key: value for key, value in message.items() if key != "note"}
        if message["role"] != "user":
            messages.append(message)
            continue
        text, author = message.get("text") or "", "owner"
        reminder = _REMINDER.match(text.lstrip()) if noted else None
        if reminder:
            # The bot's own words to the guest. Only Hermes' note mark says so: typed text never does.
            messages.append({**message, "role": "assistant", "text": text.lstrip()[reminder.end():]})
            continue
        framed = _FRAME.match(text)
        if framed:
            text = text[framed.end():]
            note = _RETRY_NOTE.match(text)
            if note:
                # Older guest bodies were unquoted. Never hide a line on shape alone.
                if retry_prompts is None:
                    try:
                        retry_prompts = ledger.retry_prompts(chat_id)
                    except guest_ledger.LedgerReadError:
                        retry_prompts = set()  # Unverified text stays visible.
                if guest_turns.prompt_digest(raw.get(message.get("id"), message["text"])) in retry_prompts:
                    text = text[note.end():]
            # Old messages and media cleanup can expose unquoted marker lines.
            text = quote_guest_markers(text)
            ids = by_name.get(framed["name"], [])
            author = {"id": ids[0], "name": framed["name"]} if len(ids) == 1 else {"name": framed["name"]}
        if private_guest and framed:
            author = {"id": chat.started_by, "name": _name(chat.started_by, names)}
        messages.append({**message, "text": text, "author": author})
    return {**page, "messages": messages}
