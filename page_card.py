"""Cards kept as pages: a reply's ``ui`` card (card_markup) the user keeps, or
Hermes publishes, as a Live Page of kind ``card`` (page_store).

The page's version is the card's markup, so it draws as it did in the chat,
Hermes reads and changes it as it wrote it, and its versions are a page's.
Its live values (``<Data>``, card_data) are asked again when Conduit opens
the page or the user asks for it, through the same read-only calls, and
written where the last answers were. A Conduit older than card pages opens
the card's words as a plain HTML page.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
from typing import Any, Optional

from . import card_data, card_markup, card_pictures, card_state_store
from .page_store import CARD, PageError, PageStore

logger = logging.getLogger(__name__)

# A Conduit that draws a page of kind card says this in its exchange.
FEATURE = "card-pages"
# What the user sets in the card, in the page's data: a list as POST /boards/card-state takes.
STATE_KEY = "card-state"
MAX_PROBLEMS = card_markup.MAX_PROBLEMS
# A live value from an MCP server, wherever its tag has the tool. One too many only looks for servers once more.
_MCP = re.compile(r"\btool\s*=\s*\W{0,2}mcp_", re.IGNORECASE)


def checked(markup: Any) -> tuple[dict[str, Any], list[str]]:
    """The card a page's markup writes, and what was left out of it. The
    markup may come in its fence, as a reply holds it."""
    problems: list[str] = []
    card = card_markup.compile_card(unfenced(markup), True, problems)
    if card is None:
        raise PageError("invalid", "; ".join(problems[:MAX_PROBLEMS]) or "card is the markup of one ui block")
    return card, problems


def unfenced(markup: Any) -> Any:
    found = card_markup.blocks(markup)
    return found[0].markup if len(found) == 1 else markup


def keep(store: PageStore, markup: Any, sessions: list[str]) -> dict[str, Any]:
    """The card of a chat as a page: a new one, a new version of the page the
    same card was kept as before when it changed since, or that page as it is."""
    markup = unfenced(markup)
    card, _ = checked(markup)
    key = card_state_store.card_key(card)
    # A chat's cards with no name share their state's key, but each is its own page.
    named = any(card.get(field) for field in ("live", "title"))
    known = key if named else hashlib.sha256(card_markup.unanswered(markup).encode()).hexdigest()
    kept, is_new = store.keep(card.get("title") or "Card", markup, sessions, known,
                              lambda before: card_markup.unanswered(before) == card_markup.unanswered(markup))
    if is_new:
        _bring_state(store, kept["id"], sessions, key)
    return kept


def _bring_state(store: PageStore, page_id: str, sessions: list[str], key: str) -> None:
    """A new page starts as the user left the card in the chat."""
    try:
        state = card_state_store.CardStateStore(store.root.parent).states(sessions).get(key) if sessions else None
        if state:
            store.set_data(page_id, STATE_KEY, state)
    except (OSError, ValueError):  # it's kept, from its starting values
        logger.debug("conduit_push: couldn't bring a kept card's state", exc_info=True)


def read(store: PageStore, page_id: Any, version: Optional[int] = None) -> dict[str, Any]:
    """A card page's version as Conduit draws it."""
    meta, markup, entry = store.version(page_id, version)
    if meta["kind"] != CARD:
        raise PageError("not_found", f"Page {meta['id']} is an HTML page")
    number = entry["n"]
    filled: list[str] = []
    card = card_markup.compile_card(markup, True, pictures=card_pictures.wanted, filled=filled)
    if card is None:
        raise PageError("invalid", f"Version {number} of page {meta['id']} can't be drawn")
    return {"id": meta["id"], "title": meta["title"], "version": number, "current": meta["current"],
            "card": card, "markdown": card_markup.markdown(card), "markup": markup, "filled": filled,
            "refreshed_at": entry.get("refreshed_at") or entry["created_at"]}


def refresh(store: PageStore, page_id: Any, max_age: float = 0) -> dict[str, Any]:
    """The current version with its live values asked again, unless they're
    younger than ``max_age`` seconds; ``problems`` says which couldn't be had."""
    shown = read(store, page_id)
    if not shown["filled"] and not _MCP.search(shown["markup"]):
        return {**shown, "problems": []}
    if store.clock() - shown["refreshed_at"] < max_age:
        return {**shown, "problems": []}
    if _MCP.search(shown["markup"]):
        card_data.connect()
    markup, problems = card_markup.refill(shown["markup"], lambda calls: card_data.run(calls, own_rules=False))
    if markup != shown["markup"] or not problems:
        store.refill(page_id, shown["version"], shown["markup"], markup)
    now = read(store, page_id)
    # A version published while the tools ran has its own values: these problems aren't about it.
    return {**now, "problems": problems if now["version"] == shown["version"] else []}


def as_html(title: str, markup: str) -> str:
    """The card's words as a page, for a Conduit that can't draw it."""
    card = card_markup.compile_card(markup, True)
    words = card_markup.markdown(card) if card else ""
    return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width\">"
            f"<title>{html.escape(title)}</title><style>body{{font:16px system-ui;margin:20px;color-scheme:light dark}}"
            "pre{white-space:pre-wrap;font:inherit}</style></head><body>"
            f"<pre>{html.escape(words)}</pre><p><small>Update Conduit to use this card.</small></p></body></html>")
