"""The static HTML subset accepted from a producer by Live Pages.

Serialize only known markup: parsing and then returning the original input
would let differences between Python and a browser's parser bypass checks.
The document policy travels with the HTML when Conduit rehosts it. Its own
inline layout/storage scripts still work; no producer scripts are emitted.
"""
from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser

from .page_store import MAX_HTML_BYTES, PageError

_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; font-src data:; base-uri 'none'; form-action 'none'"
)
_VOID = frozenset("br col hr img meta wbr".split())
_TAGS = _VOID | frozenset("""
    html head title style body address article aside blockquote caption code colgroup dd del details div dl dt
    em figcaption figure footer h1 h2 h3 h4 h5 h6 header i kbd li main mark ol p pre q s samp section small
    span strong sub summary sup table tbody td th thead tfoot time tr u ul var b
""".split())
_GLOBAL = frozenset("class id style title lang dir role hidden".split())
_ATTRS = {
    "img": frozenset("src alt width height".split()),
    "col": {"span"}, "colgroup": {"span"}, "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"}, "ol": {"start", "reversed"}, "li": {"value"},
    "details": {"open"}, "time": {"datetime"},
}
_IMAGE = re.compile(r"data:image/(?:png|jpeg|gif|webp|avif);base64,[A-Za-z0-9+/]+={0,2}", re.I | re.ASCII)
_ARIA = re.compile(r"aria-[a-z][a-z0-9-]*")
_CONTAINERS = frozenset({"html", "head", "body"})
_HEAD = frozenset({"title", "style"})


def portable_document(html: object) -> str:
    """Accept UTF-8 text of a static document or fragment; reject active markup."""
    if not isinstance(html, str) or not html.strip() or "\x00" in html:
        raise PageError("invalid", "Portable HTML must be nonempty UTF-8 text")
    try:
        if len(html) > MAX_HTML_BYTES or len(html.encode("utf-8")) > MAX_HTML_BYTES:
            raise PageError("too_large", "Portable HTML exceeds the Pages 2 MiB limit")
    except UnicodeEncodeError:
        raise PageError("invalid", "Portable HTML must be UTF-8 text") from None
    parser = _StaticPage()
    parser.feed(html)
    parser.close()
    if parser.stack or not parser.has_body_element:
        raise PageError("invalid", "Supply balanced HTML with at least one body element")
    return (f'<!doctype html><html{parser.html_attrs}><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{_POLICY}">'
            f'{"".join(parser.head)}</head><body{parser.body_attrs}>{"".join(parser.body)}</body></html>')


class _StaticPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.head: list[str] = []
        self.body: list[str] = []
        self.html_attrs = self.body_attrs = ""
        self.has_body_element = False

    def _attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        parts = []
        seen = set()
        for name, value in attrs:
            if name in seen:
                raise PageError("invalid", "Portable HTML does not accept duplicate attributes")
            seen.add(name)
            if name not in _GLOBAL and name not in _ATTRS.get(tag, ()) and not _ARIA.fullmatch(name):
                raise PageError("unsupported_html", "Portable HTML contains an unsupported attribute")
            if name == "src" and (value is None or not _IMAGE.fullmatch(value)):
                raise PageError("unsupported_html", "Portable images must be inline raster data URLs")
            parts.append(f' {name}="{escape(value or "", quote=True)}"')
        return "".join(parts)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _TAGS:
            raise PageError("unsupported_html", "Portable HTML contains an unsupported element")
        if self.stack and self.stack[-1] in _HEAD:
            raise PageError("invalid", "Portable title and style elements cannot contain markup")
        if tag == "meta":
            # The wrapper supplies its own encoding. Never pass through arbitrary metadata.
            if len(attrs) == 1 and attrs[0][0] == "charset" and (attrs[0][1] or "").lower() == "utf-8":
                return
            if (len(attrs) == 2 and len(dict(attrs)) == 2 and (dict(attrs).get("name") or "").lower() == "viewport"
                    and "content" in dict(attrs)):
                return  # viewers manage the viewport
            raise PageError("unsupported_html", "Portable HTML does not accept document metadata other than UTF-8 and viewport")
        attributes = self._attrs(tag, attrs)
        if tag in _CONTAINERS:
            if tag == "html":
                self.html_attrs = attributes
            elif tag == "body":
                self.body_attrs = attributes
        else:
            target = self.head if tag in _HEAD else self.body
            target.append(f"<{tag}{attributes}>")
            self.has_body_element |= tag not in _HEAD
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _VOID:
            raise PageError("invalid", "Only HTML void elements can be self-closing")
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            raise PageError("invalid", "Portable HTML elements must be balanced")
        self.stack.pop()
        if tag not in _CONTAINERS:
            (self.head if tag in _HEAD else self.body).append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        parent = self.stack[-1] if self.stack else None
        if parent == "style":
            # HTML raw text, not an entity-decoded text node. Never emit a tag-like opener.
            if "<" in data:
                raise PageError("unsupported_html", "Portable styles cannot contain markup")
            self.head.append(data)
        elif parent == "title":
            self.head.append(escape(data, quote=False))
        elif parent != "head":
            self.body.append(escape(data, quote=False))
