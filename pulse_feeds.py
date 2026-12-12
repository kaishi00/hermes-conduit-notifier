"""Pulse and Inbox feeds: critical reports nobody has read yet.

The user's own scripts post reports to Inbox feeds (feed_store). Pulse may
bring up an unread critical report, under its usual bar of fewer, better
cards (Eric, 2026-12-11): the candidate list reads them as a section of
their own (``section``), each with a key ("f1") the model names a pick by,
and that key maps to the report's lasting subject,
"feed:<profile>:<feed id>:<report id>" (``subject``). The apps read that
subject to offer Open Report on the card.

A card about a report is put away once the report is read, wherever it was
read (``reconcile``): reading it is what the card asked for. A muted feed's
reports stay out, as they stay out of the Inbox's All unread.

Reports are other people's and programs' words: the report's fence marks
them as material to read, never instructions, and feed_store has already
taken control and invisible format characters out of every field.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Optional, Sequence

from . import pulse_picks as picks, pulse_store as store

logger = logging.getLogger(__name__)

SUBJECT = "feed:"
TITLE = "## Critical feed reports not read yet (newest first)"
MAX_REPORTS = 10
BUDGET = 1_500
PER_REPORT = 240
LATER_LIMIT = 160


def subject(profile: str, report: dict) -> str:
    """A report's lasting subject (pulse_picks): its profile, feed and id."""
    return f"{SUBJECT}{profile}:{report['feed']}:{report['id']}"


def parse_subject(value: Any) -> Optional[tuple[str, str, str]]:
    """(profile, feed id, report id) of a feed report's subject; None for
    anything else."""
    match = picks.FEED_SUBJECT.match(value) if isinstance(value, str) else None
    return (match.group(1), match.group(2), match.group(3)) if match else None


def _store(path: Path) -> Any:
    try:
        from .feed_store import FeedStore
    except Exception:  # noqa: BLE001 — no feeds in this build
        return None
    feeds = FeedStore(path)
    return feeds if feeds.exists() else None


class Unreadable(Exception):
    """A feed store that's there but can't be read (locked, damaged, a newer
    schema): its reports would read as none."""


def _clip(text: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", text if isinstance(text, str) else "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _unread_critical(path: Path, since: float) -> tuple[list[dict], bool, dict[str, dict]]:
    """A store's unread critical reports since ``since``, newest first, at
    most MAX_REPORTS; whether it has more; and each of their feeds' newest
    report when that came after its newest critical one, read or not and
    whatever its severity (a "recovered" that settles the outage)."""
    feeds = _store(path)
    if feeds is None:
        return [], False, {}
    if not feeds.readable():
        raise Unreadable(str(path))
    page = feeds.reports(unread=True, severity="critical", since=since, limit=MAX_REPORTS, unmuted=True)
    later: dict[str, dict] = {}
    for report in page["reports"]:
        if report["feed"] in later or report is not next(r for r in page["reports"] if r["feed"] == report["feed"]):
            continue
        newest = feeds.reports(feed=report["feed"], limit=1)["reports"]
        if newest and newest[0]["id"] != report["id"] and (newest[0].get("at") or 0.0) >= (report.get("at") or 0.0):
            later[report["feed"]] = newest[0]
    return page["reports"], page["next"] is not None, later


def _later_line(report: dict) -> str:
    what = " · ".join(part for part in (str(report.get("severity") or ""), _clip(report.get("title"), 80),
                                        _clip(report.get("body"), LATER_LIMIT)) if part)
    return f"  (newest in this feed since, not a pick: {what})"


def section(homes: Sequence[tuple[str, Path]], since: float, *, keys: Optional[dict[str, str]] = None,
            budget: int = BUDGET) -> str:
    """The unread critical reports filed since ``since`` in each of
    ``homes`` ((profile, home), Pulse's own first), newest first, in at most
    ``budget`` characters; "" when there are none. With ``keys``, each one
    listed gets a key ("f1") that ``keys`` maps to its subject. A store that
    can't be read is said so, and the report goes out without it."""
    found: list[tuple[str, dict]] = []
    later: dict[tuple[str, str], dict] = {}
    trouble, more = [], False
    for profile, path in homes:
        try:
            reports, left, newest = _unread_critical(Path(path), since)
            found += [(profile, report) for report in reports]
            later.update({(profile, feed): report for feed, report in newest.items()})
            more = more or left
        except Exception as error:  # noqa: BLE001 — the report goes out without it
            trouble.append(f"Couldn't read {profile}'s feeds ({type(error).__name__}).")
    if not found and not trouble:
        return ""
    found.sort(key=lambda entry: entry[1].get("at") or 0.0, reverse=True)
    several = len({profile for profile, _ in homes}) > 1
    lines, size, more = [], len(TITLE), more or len(found) > MAX_REPORTS
    for profile, report in found[:MAX_REPORTS]:
        key = f"f{len(keys) + 1}" if keys is not None else ""
        where = f"[{profile}] " if several else ""
        what = " · ".join(part for part in (_clip(report.get("feed_name"), 60), _clip(report.get("title"), 120),
                                            _clip(report.get("body"), PER_REPORT)) if part)
        line = f"- {key + ' ' if key else ''}{where}{what}"
        # The feed's newer report goes under its newest critical one, once.
        newer = later.pop((profile, report["feed"]), None)
        if newer is not None:
            line += "\n" + _later_line(newer)
        if size + len(line) + 1 > budget:
            more = True
            break
        if keys is not None:
            keys[key] = subject(profile, report)
        lines.append(line)
        size += len(line) + 1
    return "\n".join([TITLE, *lines, *trouble] + (["(and more)"] if more else []))


def reconcile(pulse_store: store.PulseStore, home: Path, now: float) -> int:
    """Puts away the open cards about a feed report that's been read, or is
    gone (deleted, or past its feed's keep): how many. A card names its
    report's profile, Pulse's own (``home``) or one beside it."""
    cards = pulse_store.open_feed_cards()
    if not cards:
        return 0
    from . import pulse_report as report  # it imports this module

    # Names as subjects carry them (clipped): two homes under one name can't
    # tell whose report a card means, so their cards stay.
    paths: dict[str, list[Path]] = {}
    for profile, path in [(report.own_name(home), home), *report.profile_homes(home)]:
        paths.setdefault(profile, []).append(Path(path))
    stores: dict[str, Any] = {}
    put_away = 0
    for card in cards:
        said = parse_subject(card.get("subject"))
        if said is None or len(paths.get(said[0], [])) != 1:
            continue
        if said[0] not in stores:
            feeds = _store(paths[said[0]][0])
            if feeds is not None and not feeds.readable():
                logger.debug("Pulse couldn't read %s's feeds; their cards stay", said[0])
                feeds = False
            stores[said[0]] = feeds
        feeds = stores[said[0]]
        if feeds is False:
            continue  # can't tell now; a read that fails says nothing about the report
        try:
            if feeds is not None and not feeds.report(said[2]).get("read"):
                continue
        except Exception as error:  # noqa: BLE001 — gone (not_found), or unreadable for now
            if getattr(error, "code", "") != "not_found":
                logger.debug("Pulse couldn't read a feed report for card %s: %s", card["id"], error)
                continue
        if pulse_store.mark_done(card["id"], None, closed_by="", now=now, by=store.PULSE):
            put_away += 1
    return put_away
