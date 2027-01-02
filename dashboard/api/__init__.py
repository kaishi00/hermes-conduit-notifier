"""The dashboard API's modules, one per feature. plugin_api.py, the file
Hermes loads, loads this package and lists what each module holds."""

from __future__ import annotations

import importlib.util
import os
import sys
from typing import Dict

# In the order they run, which is also the order their routes are tried (the
# first match wins). Every module is created before the first one runs, so
# ``from . import watch_jobs`` at the top of a module only names it: what a
# module's top-level statements use while it loads (a base class, a default
# value, a constant made from another's) has to come from a module above it
# here, while its functions can use any of them.
MODULES = (
    "core",
    "gemini_qwen_live",
    "gemini_live_relay",
    "memory",
    "gpt_live",
    "grok_live",
    "speech_server",
    "local_live",
    "local_live_read_back",
    "local_live_agent",
    "local_live_own_model",
    "local_live_omni",
    "local_live_minicpm",
    "voice_calls",
    "chats",
    "history",
    "session_usage",
    "context_baseline",
    "chat_tasks",
    "chat_marks",
    "chat_sync",
    "chat_unread",
    "bots_read",
    "chat_previews",
    "new_chat",
    "review_changes",
    "pairing",
    "notifications",
    "hermes_calls",
    "settings",
    "linked_rooms",
    "link_asks",
    "pulse",
    "phone_data",
    "watch_memory",
    "watch_tools",
    "watch_jobs",
    "watch_audio",
    "watch_local_live",
    "link_status",
    "desktop_views",
    "session_route",
    "bot_toolsets",
    "rooms",
    "guests",
    "guest_watch_live",
    "guest_live",
    "workspace",
    "source_control",
    "terminals",
    "workspace_preview",
    "pages",
    "workstreams",
    "waiting",
    "live_steps",
    "pets",
    "live_work",
    "boards",
    "capabilities",
    "plugin_channel",
    "self_update",
    "dashboards",
    "bot_plugin",
    "bot_pictures",
    "helper_models",
    "hermes_update",
    "config_unset",
    "media_models",
    "pc_control",
    "plugin_catalog",
    "directory",
    "desktop_plugins",
    "studio",
    "studio_engine",
    "studio_move",
    "feeds",
    "event_routes",
    "dictation",
    "voice_messages",
    "project_pins",
)


def _load() -> Dict:
    modules = {}
    for name in MODULES:
        spec = importlib.util.spec_from_file_location(f"{__name__}.{name}", os.path.join(__path__[0], f"{name}.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        globals()[name] = module
        modules[name] = module
    for module in modules.values():
        module.__spec__.loader.exec_module(module)
    return modules


# The router Hermes mounts: core's, which every module adds its routes to.
router = _load()["core"].router
