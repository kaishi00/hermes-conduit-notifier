"""Pictures a card asks for by what they show: ``<Image query="sesame bagel">``
in a reply's ``ui`` block (card_markup).

The model names the picture instead of a link it would have to look up first
(or make up). The card is compiled at once, with the picture's place in it: a
file of this host's, ``MEDIA:<cache/conduit-pictures/…jpg>``, named after the
query. Conduit draws it as any local picture, and waits for one that isn't
there yet. Meanwhile ``wanted`` finds it: Hermes' own web search, run as a tool
call so every guard sees it, then the picture the first good page names for
itself (``og:image``), fetched through Hermes' own checks against private
addresses and blocked sites. Neither the card nor the phone ever asks another
site for it, and a query is written out by the model, never made from what the
user typed into a card.

The file is what's kept: a card drawn again finds the same picture. The least
lately asked for go past ``MAX_KEPT``.
"""

from __future__ import annotations

import collections
import contextvars
import hashlib
import html
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urljoin

from hermes_constants import get_hermes_home

from . import tool_dispatch

logger = logging.getLogger(__name__)

# A Conduit that waits for a card's picture that isn't there yet says this.
FEATURE = "card-pictures"
FOLDER = "conduit-pictures"  # under cache/, where Hermes' /api/media serves pictures
MAX_QUERY = 200
MAX_KEPT = 300
RESULTS = 5
PAGE_BYTES = 512 * 1024
PICTURE_BYTES = 8 * 1024 * 1024
SMALLEST_BYTES = 4 * 1024  # under this it's an icon or a tracking dot
REDIRECTS = 4
TIMEOUT_S = 8.0
# How long one search may go on over its pages.
FIND_S = 30.0
# A query nothing was found for isn't searched again for this long.
MISSED_S = 600.0
AT_ONCE = 4
# Past this many waiting, a picture is left for the next time its card is asked for.
MAX_WAITING = 24
_BROWSER = "Mozilla/5.0 (compatible; Hermes)"
_META = re.compile(r"<meta\b[^>]{0,2000}>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
_NAMES = ("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src")

_lock = threading.Lock()
_finding: set[str] = set()
_missed: dict[str, float] = {}
_waiting: collections.deque[tuple[contextvars.Context, str, Path]] = collections.deque()
_finders = 0  # threads finding pictures, at most AT_ONCE

Fetch = Callable[[str, int], "tuple[str, bytes] | None"]
Search = Callable[[str], "list[str]"]


def clean(query: Any) -> str:
    """A query as it's searched, "" when it isn't one."""
    text = " ".join(query.split()) if isinstance(query, str) else ""
    return text if len(text) <= MAX_QUERY else ""


def path_for(query: str) -> Path:
    name = hashlib.sha256(clean(query).lower().encode("utf-8")).hexdigest()[:32]
    return Path(get_hermes_home()) / "cache" / FOLDER / f"{name}.jpg"


def url_for(query: str) -> str:
    """Where the query's picture is, or will be, as a card says it."""
    return f"MEDIA:{path_for(query).as_posix()}"


def wanted(query: str) -> str:
    """``url_for``, and starts finding the picture when it isn't there."""
    global _finders
    path = path_for(query)
    key = str(path)
    now = time.monotonic()
    try:
        os.utime(path)  # asked for again: kept longer
        return url_for(query)
    except OSError:
        pass
    with _lock:
        for old in [each for each, at in _missed.items() if now - at >= MISSED_S]:
            del _missed[old]
        if key in _finding or key in _missed or len(_waiting) >= MAX_WAITING:
            return url_for(query)
        _finding.add(key)
        # Found in the profile this request is for.
        _waiting.append((contextvars.copy_context(), clean(query), path))
        if _finders >= AT_ONCE:
            return url_for(query)
        try:
            threading.Thread(target=_find_waiting, name="conduit-picture", daemon=True).start()
            _finders += 1
        except RuntimeError:  # no thread to be had just now: the next ask for it tries again
            _waiting.pop()
            _finding.discard(key)
    return url_for(query)


def _find_waiting() -> None:
    global _finders
    while True:
        with _lock:
            if not _waiting:
                _finders -= 1
                return
            context, query, path = _waiting.popleft()
        context.run(_run, query, path)


def _run(query: str, path: Path) -> None:
    found = False
    try:
        found = find(query, path)
    except Exception:  # noqa: BLE001 — a card without its picture still draws
        logger.info("conduit_push: couldn't find a card's picture", exc_info=True)
    finally:
        with _lock:
            _finding.discard(str(path))
            if not found:
                _missed[str(path)] = time.monotonic()


def find(query: str, path: Path, search: Search | None = None, fetch: Fetch | None = None) -> bool:
    """Saves the first picture a page found for ``query`` names for itself."""
    search, fetch = search or _search, fetch or _fetch
    until = time.monotonic() + FIND_S
    tried: set[str] = set()
    for page in search(query):
        if time.monotonic() > until:
            break
        answer = fetch(page, PAGE_BYTES)
        if answer is None:
            continue
        url = named_picture(answer[1].decode("utf-8", "replace"), answer[0])
        if url is None or url in tried or time.monotonic() > until:
            continue
        tried.add(url)
        picture = fetch(url, PICTURE_BYTES)
        if picture is not None and SMALLEST_BYTES <= len(picture[1]) < PICTURE_BYTES and is_picture(picture[1]):
            _save(path, picture[1])
            return True
    return False


def named_picture(page: str, base: str) -> str | None:
    """The https picture a page's head names for itself."""
    named: dict[str, str] = {}
    for tag in _META.findall(page):
        given = {name.lower(): html.unescape(first or second or third)
                 for name, first, second, third in _ATTRIBUTE.findall(tag)}
        name = given.get("property", given.get("name", "")).lower()
        if name in _NAMES and given.get("content", "").strip():
            named.setdefault(name, given["content"].strip())
    for name in _NAMES:
        if name in named:
            url = urljoin(base, named[name])
            if url.lower().startswith("https://"):
                return url
    return None


def is_picture(body: bytes) -> bool:
    """A picture both apps draw, by its first bytes: never an SVG."""
    return body.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")) or \
        (body[:4] == b"RIFF" and body[8:12] == b"WEBP")


def _search(query: str) -> list[str]:
    answer = tool_dispatch.run_json("web_search", {"query": query, "limit": RESULTS}, own_rules=False)
    data = answer.get("data")
    found = data.get("web") if isinstance(data, dict) else None
    urls = [item.get("url") for item in found if isinstance(item, dict)] if isinstance(found, list) else []
    return [url for url in urls if isinstance(url, str) and url.lower().startswith("https://")][:RESULTS]


def _fetch(url: str, limit: int) -> tuple[str, bytes] | None:
    """Up to ``limit`` bytes of an https address and where it ended up, each
    hop through Hermes' checks: no private address, no blocked site."""
    import httpx
    from tools.url_safety import create_ssrf_safe_client, is_safe_url
    from tools.website_policy import check_website_access

    try:
        with create_ssrf_safe_client(timeout=TIMEOUT_S, follow_redirects=False,
                                     headers={"User-Agent": _BROWSER}) as client:
            for _ in range(REDIRECTS + 1):
                if not url.lower().startswith("https://") or not is_safe_url(url) or check_website_access(url):
                    return None
                with client.stream("GET", url) as answer:
                    if answer.is_redirect:
                        there = urljoin(url, answer.headers.get("location", ""))
                        if there == url:
                            return None
                        url = there
                        continue
                    if answer.status_code != 200:
                        return None
                    body = _read(answer.iter_bytes(), limit)
                    return None if body is None else (url, body)
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as error:
        logger.debug("conduit_push: a card's picture couldn't be fetched: %s", type(error).__name__)
    return None


def _read(chunks: Iterator[bytes], limit: int) -> bytes | None:
    """The body, up to ``limit``; None when it didn't come in time, since part of a picture is kept as it is."""
    body = b""
    until = time.monotonic() + TIMEOUT_S * 2
    for chunk in chunks:
        body += chunk
        if len(body) >= limit:
            break
        if time.monotonic() > until:
            return None
    return body[:limit]


def _save(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".part")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(body)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    _trim(path.parent)


def _trim(folder: Path) -> None:
    def asked(file: Path) -> float:
        try:
            return file.stat().st_mtime
        except OSError:
            return 0.0

    kept = sorted(folder.glob("*.jpg"), key=asked, reverse=True)
    for old in kept[MAX_KEPT:]:
        old.unlink(missing_ok=True)
