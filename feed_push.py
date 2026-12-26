"""The push a new Inbox feed report sends (``feed.report``), whoever filed it.

A script's report is sent from the dashboard (dashboard/api/feeds.py), one
Hermes files itself from the agent's process (feed_manage_tool.py). Both go by
the feed's own push setting, decided here once.
"""

from __future__ import annotations

from typing import Any, Optional


def push_level(feed: dict[str, Any], severity: str) -> Optional[str]:
    """How a feed's new report reaches the phone: None for no push (a muted
    or Off feed, and Badge only, where the Inbox's count says it), else the
    interruption level. A critical report notifies on a Badge only feed too."""
    if feed.get("muted") or feed.get("push") == "off":
        return None
    if feed.get("push") == "time-sensitive":
        return "time-sensitive"
    if feed.get("push") == "notify" or severity == "critical":
        return "active"
    return None


def event(events: Any, feed: dict[str, Any], report_id: str, report: dict[str, Any], *, profile: str,
          profile_name: str) -> Optional[dict[str, Any]]:
    """The push for ``report``, or None when the feed's setting sends none.
    ``events``: the events module of the plugin load that sends it."""
    level = push_level(feed, report["severity"])
    if level is None:
        return None
    return events.push_event(
        "feed.report", identifier=events.event_id("feed-report", feed["id"], report_id),
        profile=profile, profile_name=profile_name, title=feed["name"],
        body=report["title"], title_label="feed.report", level=level,
        feed={"id": feed["id"], "report": report_id, "name": feed["name"], "severity": report["severity"]})
