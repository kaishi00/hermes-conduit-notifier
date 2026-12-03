"""A bot's Tools switches show the tools it has (hermes-conduit FEATURE_MAP
"Bots: create and edit", desktop issue 1110).

The bot editors in Conduit and Conduit for desktop read a profile's toolsets
from Hermes' ``profiles.describe`` (tui_gateway/methods_profiles.py), whose
``_describe_toolsets`` marks a toolset on only if the profile's saved list
names it: ``platform_toolsets.cli: [hermes-cli, connections]`` showed
Connections on and every toolset ``hermes-cli`` brings off, although the
runtime (``tools.toolsets._get_platform_tools``, before v0.23.6
``hermes_cli.tools_config._get_platform_tools``, which ``hermes tools`` and
the dashboard's ``/api/tools/toolsets`` also read) expands the bundle and
gives the bot 17 of them. A save from that editor then wrote the one toolset
it showed on, and the bot lost the rest.

Until Hermes reads its own expansion there, a wrapper on the server's
``_describe_toolsets`` keeps Hermes' rows and marks each one on when the
runtime gives the profile that toolset, adding the rows Hermes hid as
default-off that the runtime has on (an explicit save must keep them).
Config-only toolsets (``stt``), whose switch is their own config section,
keep Hermes' answer. A profile without a saved list is Hermes' answer as is:
it already reads the runtime's set then.

The gateway publishes its split modules' bodies onto ``tui_gateway.server``
and runs them against its globals, so the wrapper goes on the server's copy,
as in api/session_route.py. Never imported here; every Conduit request
installs it if the server is loaded and doesn't have it.
"""

from __future__ import annotations

import functools
import sys
import threading
from typing import Any, Callable, Optional

from . import core

SERVER = "tui_gateway.server"
METHOD = "_describe_toolsets"
PLATFORM = "cli"
_GUARD_FLAG = "__conduit_bot_toolsets__"

_lock = threading.Lock()
_logged = False


def _runtime() -> tuple:
    """Hermes' readers: the runtime's set for a platform, the configurable
    toolsets in the editor's order, which ones a platform allows, a toolset's
    tools, and the config-only toolsets."""
    from hermes_cli import tools_config
    toolsets: Any = None
    try:
        from tools import toolsets  # v0.23.6 moved toolsets.py into tools/
    except ImportError:
        pass
    if toolsets is None:
        try:
            import toolsets  # before v0.23.6
        except ImportError:
            raise ModuleNotFoundError("this Hermes has no toolsets module") from None

    # Before v0.23.6 the platform resolver lived in tools_config, which still
    # imports it from tools.toolsets after the move.
    platform_tools = getattr(toolsets, "_get_platform_tools", None) or tools_config._get_platform_tools
    return (platform_tools, tools_config._get_effective_configurable_toolsets,
            tools_config._toolset_allowed_for_platform, toolsets.resolve_toolset,
            set(getattr(tools_config, "_CONFIG_ONLY_TOOLSETS", ()) or ()))


def corrected(rows: Any, pinned: Any, cfg: Any, runtime: Optional[tuple] = None) -> Any:
    """``rows`` with each toolset on when the runtime gives the profile it.
    Unchanged without a saved list (``pinned`` None) or rows to fix."""
    if pinned is None or not isinstance(rows, list) or not isinstance(cfg, dict):
        return rows
    platform_tools, configurable, allowed, resolve, config_only = runtime or _runtime()
    effective = {str(name) for name in platform_tools(cfg, PLATFORM, include_default_mcp_servers=False)}
    shown = {row.get("name"): row for row in rows if isinstance(row, dict)}
    out = []
    for name, label, description in configurable():
        row = shown.pop(name, None)
        if row is not None:
            out.append(row if name in config_only else {**row, "enabled": name in effective})
        elif name in effective and name not in config_only and allowed(name, PLATFORM):
            try:
                count = len(set(resolve(name)))
            except Exception:  # noqa: BLE001 — Hermes' own rows count the same way
                count = 0
            out.append({"name": name, "label": label, "description": description or "",
                        "tool_count": count, "enabled": True})
    # A row Hermes listed that the catalog doesn't (a newer Hermes) stays as Hermes gave it, after the rest.
    out.extend(row for row in rows if isinstance(row, dict) and row.get("name") in shown)
    return out


def _guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def describe_toolsets(cfg: Any, *args: Any, **kwargs: Any) -> Any:
        answer = own(cfg, *args, **kwargs)
        try:
            rows, pinned = answer
            return corrected(rows, pinned, cfg), pinned
        except Exception:  # noqa: BLE001 — Hermes' own answer stands
            core.logger.debug("Conduit: couldn't read a profile's toolsets the way its runtime does", exc_info=True)
            return answer

    functools.update_wrapper(describe_toolsets, own)
    setattr(describe_toolsets, _GUARD_FLAG, True)
    return describe_toolsets


def ensure_installed() -> bool:
    """Puts the wrapper on the loaded server's ``_describe_toolsets``. False
    while no server is loaded here, or it has no such function."""
    global _logged
    server = sys.modules.get(SERVER)
    current: Optional[Callable[..., Any]] = getattr(server, METHOD, None) if server is not None else None
    if not callable(current):
        return False
    if getattr(current, _GUARD_FLAG, False):
        return True
    with _lock:
        current = getattr(server, METHOD, None)
        if getattr(current, _GUARD_FLAG, False):
            return True
        if not callable(current):
            return False
        setattr(server, METHOD, _guard(current))
        if not _logged:
            _logged = True
            core.logger.info("Conduit: a bot's Tools switches now read the toolsets its runtime gives it")
    return True


def uninstall() -> None:
    """Puts the server's own function back (tests)."""
    global _logged
    _logged = False
    server = sys.modules.get(SERVER)
    current = getattr(server, METHOD, None) if server is not None else None
    if getattr(current, _GUARD_FLAG, False):
        setattr(server, METHOD, current.__wrapped__)
