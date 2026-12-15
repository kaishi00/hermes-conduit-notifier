"""Hermes publishes pages the user opens in Conduit: the ``conduit_page_publish``,
``conduit_page_list``, ``conduit_page_read`` and ``conduit_page_data`` tools (hermes-conduit: Pages).

A page is a self-contained HTML document kept on the host (page_store), with
a version per publish. Conduit lists them under Pages, and draws one in a chat
where a reply puts ``::page{id="…"}`` on its own line. A page keeps the
user's input in a small store of its own through ``window.hermes.storage``;
Hermes reads it with ``conduit_page_data``, never writes it. A page can't send
prompts: ``window.hermes.send`` answers ``undelivered``.
"""

from __future__ import annotations

import datetime
import json
import logging
from typing import Any, Callable, Optional

from hermes_constants import get_hermes_home

from .interactive_html import interactive_document
from .page_store import PageError, PageStore, directive
from .portable_html import portable_document

logger = logging.getLogger("hermes.plugins.conduit_push")

TOOLSET = "conduit"
PUBLISH = "conduit_page_publish"
PORTABLE = "conduit_page_publish_portable"
INTERACTIVE = "conduit_page_publish_interactive"
LIST = "conduit_page_list"
READ = "conduit_page_read"
DATA = "conduit_page_data"

PUBLISH_DESCRIPTION = (
    "Publish an HTML page the user opens in Conduit's Pages, or a new version of one. Use it when the user asks "
    "for a page, an app, a tracker, a checklist, a calculator or a document they'll come back to; a table, chart "
    "or list in the conversation is a conduit_show card instead. html is the whole self-contained document, with "
    "its CSS and JavaScript inline, at most 2 MB. A subagent can't publish: it hands the HTML back. To change a page, pass its page_id with the whole new document: "
    "read its current source with conduit_page_read first, and keep what the user didn't ask to change. Each publish adds "
    "a version; older ones stay readable. The page can keep the user's input with window.hermes.storage (get, set, "
    "remove and keys, each returning a Promise; values are any JSON, up to 256 KB a page); read it with conduit_page_data. "
    "A page can't send you messages. After publishing, put the directive from the result on its own line in your "
    "reply, so the page shows in the chat."
)
PORTABLE_DESCRIPTION = (
    "Publish a plugin's self-contained static HTML as a new Live Page. Pass the UTF-8 HTML text, not a path "
    "or URL. Scripts, event handlers, frames, forms and external assets are not supported. Put the returned "
    "version-pinned directive on its own line in the reply. A subagent can't publish."
)
INTERACTIVE_DESCRIPTION = (
    "Publish a new version-pinned Live Page using bounded declarative blocks. The notifier supplies the only "
    "page script. Controls are local and reset on reopening. No HTML, code, URLs, storage, or page updates. "
    "Put the returned directive on its own line in the reply. A subagent can't publish."
)
LIST_DESCRIPTION = (
    "List the pages in Conduit's Pages, the one updated last first. Each has its id, title, description, when it "
    "was last updated and how many versions it has."
)
READ_DESCRIPTION = (
    "Read a page's HTML source, with its title and its versions. It reads the current version unless version is "
    "given. Read it before publishing a change with conduit_page_publish."
)
DATA_DESCRIPTION = (
    "Read the data a page saved, key by key. It is what the user entered, kept through window.hermes.storage. "
    "Read-only."
)

_PAGE_ID = {"type": "string", "description": "The page's id, from conduit_page_list or conduit_page_publish."}

PUBLISH_SCHEMA: dict[str, Any] = {
    "name": PUBLISH,
    "description": PUBLISH_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "The page's title, as Pages lists it."},
            "html": {"type": "string", "description": "The whole HTML document, self-contained."},
            "page_id": {"type": "string", "description": "A page to add this version to; leave out for a new page."},
            "description": {"type": "string", "description": "One line on what the page is for, shown under its title."},
            "note": {"type": "string", "description": "What changed in this version, in a few words."},
        },
        "required": ["title", "html"],
    },
}
PORTABLE_SCHEMA: dict[str, Any] = {
    "name": PORTABLE,
    "description": PORTABLE_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            key: prop for key, prop in PUBLISH_SCHEMA["parameters"]["properties"].items() if key != "page_id"
        },
        "required": ["title", "html"],
        "additionalProperties": False,
    },
}
INTERACTIVE_SCHEMA: dict[str, Any] = {
    "name": INTERACTIVE,
    "description": INTERACTIVE_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            **{key: PUBLISH_SCHEMA["parameters"]["properties"][key] for key in ("title", "description", "note")},
            "document": {
                "type": "object", "required": ["version", "blocks"], "additionalProperties": False,
                "properties": {
                    "version": {"type": "integer", "enum": [1]},
                    "blocks": {"type": "array", "minItems": 1, "maxItems": 32, "items": {"type": "object"},
                               "description": "At most 32 blocks total. Exact fields: heading or text: {type,text}; "
                               "section: {type,title,collapsed:boolean,children:[heading or text]}; "
                               "counter: {type,label,initial:integer 0–999}. Text max 1024 characters."},
                },
            },
        },
        "required": ["title", "document"],
        "additionalProperties": False,
    },
}
LIST_SCHEMA: dict[str, Any] = {
    "name": LIST,
    "description": LIST_DESCRIPTION,
    "parameters": {"type": "object", "properties": {}},
}
READ_SCHEMA: dict[str, Any] = {
    "name": READ,
    "description": READ_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "page_id": _PAGE_ID,
            "version": {"type": "integer", "description": "A version number; leave out for the current one."},
        },
        "required": ["page_id"],
    },
}
DATA_SCHEMA: dict[str, Any] = {
    "name": DATA,
    "description": DATA_DESCRIPTION,
    "parameters": {"type": "object", "properties": {"page_id": _PAGE_ID}, "required": ["page_id"]},
}

SCHEMAS = (PUBLISH_SCHEMA, LIST_SCHEMA, READ_SCHEMA, DATA_SCHEMA, PORTABLE_SCHEMA, INTERACTIVE_SCHEMA)



def available() -> bool:
    """Shown to the model only while a Conduit uses this profile (conduit_here, notifier#1476)."""
    from . import conduit_here

    return conduit_here.available()

def register(ctx: Any, *, is_child: Callable[[Any], bool] = lambda _: False) -> None:
    """Registers the tools, if this Hermes supports plugin tools."""
    if not hasattr(ctx, "register_tool"):
        return
    for schema in SCHEMAS:
        name = schema["name"]

        def handler(args: Any, session_id: Any = None, _name: str = name, **_: Any) -> str:
            return handle(_name, args, session_id=session_id, is_child=is_child)

        tool = {"name": name, "toolset": TOOLSET, "schema": schema, "handler": handler, "check_fn": available}
        try:
            try:
                ctx.register_tool(**tool, description=schema["description"], emoji="📄")
            except TypeError:
                ctx.register_tool(**tool)
        except Exception:  # noqa: BLE001
            logger.warning("conduit_push: could not register %s", name, exc_info=True)


def _answer(**fields: Any) -> str:
    return json.dumps(fields, ensure_ascii=False)


def _when(at: float) -> str:
    return datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat(timespec="seconds")


def _version(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise PageError("invalid", "version is a version number")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise PageError("invalid", "version is a version number") from None


def handle(name: str, args: Any, *, session_id: Any = None, store: Optional[PageStore] = None,
           is_child: Callable[[Any], bool] = lambda _: False) -> str:
    """Runs one of the page tools; never raises."""
    try:
        args = args if isinstance(args, dict) else {}
        # A page is the user's to keep, so the conversation they're in
        # publishes it: a subagent reads pages and hands its HTML back
        # (Eric, 2026-12-08).
        if name in (PUBLISH, PORTABLE, INTERACTIVE) and is_child(session_id):
            return _answer(ok=False, error="subagent",
                           note="Only the main conversation publishes pages. Hand the "
                                f"{'document' if name == INTERACTIVE else 'HTML'} back in your report "
                                "and it can publish it.")
        store = store or PageStore(get_hermes_home())
        return _HANDLERS[name](store, args, session_id)
    except PageError as error:
        return _answer(ok=False, error=error.code, note=str(error))
    except Exception:  # noqa: BLE001 — a tool must never raise
        logger.warning("conduit_push: %s failed", name, exc_info=True)
        return _answer(ok=False, error="unavailable", note="Pages couldn't be reached on this host. Tell the user.")


def _publish(store: PageStore, args: dict, session_id: Any, *, pinned: bool = False) -> str:
    page_id = args.get("page_id") or None
    meta = store.publish(args.get("title"), args.get("html"), page_id=page_id, description=args.get("description"),
                         note=args.get("note"), session_id=session_id if isinstance(session_id, str) else None)
    line = directive(meta["id"], meta["current"] if pinned else None)
    what = "Published" if page_id is None else f"Published version {meta['current']} of"
    return _answer(ok=True, id=meta["id"], version=meta["current"], title=meta["title"], directive=line,
                   note=f"{what} \"{meta['title']}\". Put {line} on its own line in your reply so Conduit shows "
                        f"the page. Pages keeps it, so the user can open it again later.")


def _publish_portable(store: PageStore, args: dict, session_id: Any) -> str:
    if args.keys() - PORTABLE_SCHEMA["parameters"]["properties"].keys():
        raise PageError("invalid", "Portable output must create a new page; pass only title, html, description and note")
    return _publish(store, {**args, "html": portable_document(args.get("html"))}, session_id, pinned=True)


def _publish_interactive(store: PageStore, args: dict, session_id: Any) -> str:
    if args.keys() - INTERACTIVE_SCHEMA["parameters"]["properties"].keys():
        raise PageError("invalid", "Interactive output accepts only title, document, description and note")
    return _publish(store, {**args, "html": interactive_document(args.get("document"))}, session_id, pinned=True)


def _list(store: PageStore, args: dict, session_id: Any) -> str:
    pages = [{**page, "created_at": _when(page["created_at"]), "updated_at": _when(page["updated_at"])}
             for page in store.pages()]
    return _answer(ok=True, pages=pages, note=None if pages else "There are no pages yet.")


def _read(store: PageStore, args: dict, session_id: Any) -> str:
    meta = store.page(args.get("page_id"))
    html, number = store.html(meta["id"], _version(args.get("version")))
    return _answer(ok=True, id=meta["id"], title=meta["title"], description=meta["description"], version=number,
                   current=meta["current"], versions=[entry["n"] for entry in meta["versions"]], html=html)


def _data(store: PageStore, args: dict, session_id: Any) -> str:
    meta = store.page(args.get("page_id"))
    data = store.data(meta["id"])
    return _answer(ok=True, id=meta["id"], title=meta["title"], data=data,
                   note=None if data else "The page hasn't saved anything yet.")


_HANDLERS: dict[str, Callable[[PageStore, dict, Any], str]] = {
    PUBLISH: _publish, LIST: _list, READ: _read, DATA: _data, PORTABLE: _publish_portable,
    INTERACTIVE: _publish_interactive,
}
