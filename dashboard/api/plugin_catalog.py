"""The plugin catalog, built once and kept (hermes-conduit #3545, Eric 2026-11-29).

Hermes' ``GET /api/dashboard/plugins/catalog`` rebuilds its answer on every
request: it re-reads the 2,685 plugin YAMLs in its tree once for the list and
once more for each installed plugin whose install record it adopts, about 2.2 s
on a host with three such plugins (measured on .52, 2026-11-29), and it sends
10 MB, half of it fields Conduit never shows. This route builds the same answer
through Hermes' own functions, keeps only the fields Conduit and Conduit for
desktop read, and keeps that until something it depends on changes: the
installed plugins (their directories, switches and install records), the live
catalog Hermes downloaded, or ``PLUGIN_CATALOG_TTL_S`` passing.

On a Hermes without those functions it answers 501, and the apps read Hermes'
own route as before.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, Response

from . import core

router = core.router
logger = core.logger

# A catalog kept longer than this is built again even when nothing it reads changed:
# Hermes' in-tree catalog only changes with a Hermes update, which restarts the dashboard.
PLUGIN_CATALOG_TTL_S = 15 * 60

# What Conduit's PluginCatalogEntry and the desktop's parseCatalog read of an entry.
ENTRY_KEYS = (
    "name", "title", "description", "tier", "installed", "update_available", "maintainer", "category",
    "version", "repo", "docs_url", "image", "screenshots", "platforms", "known_issues",
)
CAPABILITY_KEYS = ("provides_tools", "provides_hooks", "provides_middleware", "requires_env")

_lock = threading.Lock()
_kept: Optional[Tuple[Any, float, Dict[str, Any]]] = None


class CatalogUnavailable(Exception):
    """This Hermes doesn't have the functions its own catalog route uses."""


def slim_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """An entry with only what the apps read: empty values and capability_summary (the apps build it) left out."""
    kept = {key: entry[key] for key in ENTRY_KEYS if entry.get(key) not in (None, "", [])}
    caps = entry.get("capabilities") if isinstance(entry.get("capabilities"), dict) else {}
    kept_caps = {key: caps[key] for key in CAPABILITY_KEYS if isinstance(caps.get(key), list) and caps[key]}
    if kept_caps:
        kept["capabilities"] = kept_caps
    return kept


def _hermes():
    try:
        from hermes_cli import plugin_catalog
        from hermes_cli.plugins_cmd import _discover_all_plugins, _get_disabled_set, _get_enabled_set
        from hermes_cli.plugins_cmd_catalog import installed_catalog_state
        from hermes_cli.web_server_dashboard import _plugin_runtime_status
    except ImportError as exc:
        raise CatalogUnavailable(str(exc)) from exc
    return plugin_catalog, _discover_all_plugins, _get_enabled_set, _get_disabled_set, installed_catalog_state, \
        _plugin_runtime_status


def _stat(path: Any) -> Optional[Tuple[float, int]]:
    try:
        info = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    return info.st_mtime, info.st_size


def _installed(discover, enabled, disabled, runtime_status) -> Dict[str, Dict[str, Any]]:
    """Every alias of a discovered plugin to its directory and status, as Hermes' catalog route builds it."""
    installed: Dict[str, Dict[str, Any]] = {}
    for name, _version, _description, _source, dir_str, key in discover():
        aliases = {name, key} - {""}
        info = {"dir": dir_str, "runtime_status": runtime_status(aliases, enabled, disabled)}
        installed.update({alias: info for alias in aliases})
    return installed


def _fingerprint(plugin_catalog, installed: Dict[str, Dict[str, Any]]) -> Any:
    """What the answer depends on that can change while the dashboard runs."""
    plugins: List[Tuple[str, str, Any, Any]] = []
    dirs = set()
    for alias, info in sorted(installed.items()):
        plugins.append((alias, str(info.get("dir")), info.get("runtime_status"), _stat(info.get("dir"))))
        if info.get("dir"):
            dirs.add(os.path.dirname(str(info["dir"])))
    live_cache = getattr(plugin_catalog, "_live_cache_path", None)
    # Each plugins directory's install records (.install-metadata.json) say what's installed from the catalog
    # and at which commit; an update rewrites them.
    records = sorted((d, _stat(os.path.join(d, ".install-metadata.json"))) for d in dirs)
    return tuple(plugins), tuple(records), _stat(live_cache()) if callable(live_cache) else None


def build_catalog() -> Dict[str, Any]:
    """The slim catalog, from the kept copy when nothing it depends on changed."""
    global _kept
    plugin_catalog, discover, enabled_set, disabled_set, installed_catalog_state, runtime_status = _hermes()
    installed = _installed(discover, enabled_set(), disabled_set(), runtime_status)
    fingerprint = _fingerprint(plugin_catalog, installed)
    with _lock:
        kept = _kept
        if kept and kept[0] == fingerprint and time.monotonic() - kept[1] < PLUGIN_CATALOG_TTL_S:
            return kept[2]
        state = installed_catalog_state(installed)
        answer = {
            "entries": [slim_entry(e) for e in state.get("entries", []) if isinstance(e, dict)],
            "removed": state.get("removed", []),
            "generated_at": state.get("generated_at"),
        }
        # A build can adopt an install record (rewriting it), so the copy is kept under what's there now.
        _kept = (_fingerprint(plugin_catalog, installed), time.monotonic(), answer)
        return answer


def forget() -> None:
    """Drops the kept catalog (tests)."""
    global _kept
    with _lock:
        _kept = None


@router.get("/plugin-catalog")
async def get_plugin_catalog(response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await asyncio.to_thread(build_catalog)
    except CatalogUnavailable as exc:
        logger.info("conduit_push: plugin catalog unavailable on this Hermes: %s", exc)
        raise HTTPException(status_code=501, detail="This Hermes builds its plugin catalog another way; read its own route",
                            headers={"Cache-Control": "no-store"})
    except Exception as exc:
        raise core._unexpected("plugin-catalog", exc, feature="Plugin catalog")
