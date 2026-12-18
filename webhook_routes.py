"""The gateway's webhook routes and MCP event subscriptions, as connector
event rules see them (event_routes; hermes-conduit FEATURE_MAP "Connector
events in a Bot Chat", stage 2).

Hermes' webhook listener keeps two kinds of route, both in the launch
home: static ones in config.yaml (``platforms.webhook.extra.routes``) and
dynamic ones in ``webhook_subscriptions.json`` (``hermes webhook
subscribe``, and the MCP Events subscriptions ``tools/mcp/events.py``
writes, each with an ``mcp_event`` block). A static route wins over a
dynamic one of the same name, as in the listener.

Only a route that starts an agent run reaches the admission hook, so only
those are listed: a ``deliver_only`` route (its message goes straight out)
and a ``cron_job`` one (it fires a cron job) never reach a rule, and a
turned-off route takes no deliveries. A route serves one profile (its
``profile``, "default" when it has none), so a bot sees its own.

Read only, never written: the plugin never changes Hermes' webhook config.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

SUBSCRIPTIONS = "webhook_subscriptions.json"
MAX_LISTED = 200
# As many event types as a rule can name (event_routes_store.MAX_FILTER_ITEMS).
MAX_EVENTS = 20


def _root() -> Path:
    """The listener's launch home, where both kinds of route are kept."""
    try:
        from hermes_constants import get_routing_process_hermes_home

        home = get_routing_process_hermes_home()
        if home:
            return Path(home)
    except (ImportError, AttributeError):
        pass
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root())
    except (ImportError, AttributeError):
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())


def profile_for(home: Path, root: Optional[Path] = None) -> Optional[str]:
    """The name the listener gives a bot's home: "default" for the root, a
    profile's own name under profiles/; None for a home outside both."""
    try:
        home, root = Path(home).resolve(), (root or _root()).resolve()
    except (OSError, TypeError):
        return None
    if home == root:
        return "default"
    if home.parent == root / "profiles" and home.name:
        return home.name
    return None


def _static(root: Path) -> dict[str, Any]:
    try:
        try:
            from hermes_cli.config_effective import load_user_config_effective

            config = load_user_config_effective(root / "config.yaml")
        except ImportError:
            import yaml

            config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 — no config, or one that can't be read: no static routes
        return {}
    webhook = ((config or {}).get("platforms") or {}).get("webhook") if isinstance(config, dict) else None
    if not isinstance(webhook, dict):
        return {}
    routes = (webhook.get("extra") or {}).get("routes") if isinstance(webhook.get("extra"), dict) else None
    return routes if isinstance(routes, dict) else {}


def _dynamic(root: Path) -> dict[str, Any]:
    try:
        data = json.loads((root / SUBSCRIPTIONS).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def routes(root: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """Every route by name, a static one over a dynamic one of its name."""
    root = root or _root()
    merged = {**_dynamic(root), **_static(root)}
    return {name: route for name, route in merged.items() if isinstance(name, str) and isinstance(route, dict)}


def profile_of(route: dict[str, Any]) -> Optional[str]:
    """The profile a route serves (Hermes' _route_allows_profile): "default"
    without one; None for a blank or non-text one, which serves none."""
    configured = route.get("profile") if "profile" in route else "default"
    if not isinstance(configured, str) or not configured.strip():
        return None
    return configured.strip()


def reaches_rules(route: dict[str, Any]) -> bool:
    """Whether the route's deliveries start an agent run, which is where a rule sees them."""
    return route.get("enabled", True) is not False and not route.get("deliver_only") and not route.get("cron_job")


def mcp_event(route: dict[str, Any]) -> Optional[dict[str, str]]:
    event = route.get("mcp_event")
    if not isinstance(event, dict):
        return None
    server, name = event.get("server"), event.get("name")
    if not isinstance(server, str) or not isinstance(name, str) or not server or not name:
        return None
    return {"server": server, "name": name}


def describe(name: str, route: dict[str, Any]) -> dict[str, Any]:
    """One route as Edit Bot > Events lists it."""
    entry: dict[str, Any] = {"name": name, "kind": "webhook"}
    mcp = mcp_event(route)
    if mcp:
        entry.update(kind="mcp", server=mcp["server"], event=mcp["name"])
    events = route.get("events")
    if isinstance(events, list):
        entry["events"] = [event for event in events if isinstance(event, str)][:MAX_EVENTS]
    description = route.get("description")
    if isinstance(description, str) and description.strip():
        entry["description"] = " ".join(description.split())[:200]
    return entry


def listed(profile: Optional[str], root: Optional[Path] = None) -> list[dict[str, Any]]:
    """The routes a bot of ``profile`` can make a rule for, by name."""
    if not profile:
        return []
    try:
        found = routes(root)
    except Exception:  # noqa: BLE001 — an unreadable store lists none; a rule can still be typed
        logger.debug("conduit_push: webhook routes not read", exc_info=True)
        return []
    eligible = [describe(name, route) for name, route in sorted(found.items())
                if profile_of(route) == profile and reaches_rules(route)]
    if len(eligible) > MAX_LISTED:
        # Past the cap a route is left off the list, not off the rules: a
        # rule can still name it, so the log says which ones went unlisted.
        logger.info("conduit_push: %d webhook routes for %s, listing the first %d (from %s on, unlisted)",
                    len(eligible), profile, MAX_LISTED, eligible[MAX_LISTED]["name"])
    return eligible[:MAX_LISTED]


def mcp_route_event(name: str, root: Optional[Path] = None, *,
                    profile: Optional[str] = None) -> Optional[dict[str, str]]:
    """The MCP event an MCP Events route subscribes to (server and event
    name), or None. Only an ``mcp-`` name can be one (the admission hook
    asks, on the gateway's loop, so other routes read nothing); a static
    route of that name wins over the subscription, as in the listener."""
    if not name.startswith("mcp-"):
        return None
    try:
        found = routes(root).get(name)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(found, dict):
        return None
    if profile is not None and (profile_of(found) != profile or not reaches_rules(found)):
        return None
    return mcp_event(found)
