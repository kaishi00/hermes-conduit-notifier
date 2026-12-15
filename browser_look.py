"""The bot looks at the shared browser's page when it asks to (hermes-conduit FEATURE_MAP "Shared browser").

Hermes' tools for the in-app browser give a bot the page's words (``desktop_preview`` action ``read``)
and its controls (``drive_preview`` action ``elements``), never what the page looks like: an image, a
chart, a layout, what the user means by "this one". Eric (2026-12-01): "turns out the bot can't see
images, or look at the websites like i do. can we solve that", then "that effects the speed, so it
shouldn't be automatic. but the agent should be able to see if asked", and "some models also aren't
multi-modal".

So a look is a step of its own, taken only when the bot calls for it: the plugin adds ``look`` to
``drive_preview``'s actions (its list and its schema, in place, at load). Hermes sends it to the app as
any other action (``preview.act``), and Conduit for desktop answers with a picture of the page as the
user sees it, a JPEG data URL under ``screenshot`` (secret fields and payment frames kept out of it).

What the model gets is decided as Hermes' own ``vision_analyze`` decides it, by calling that tool with
the picture through Hermes' dispatch (so a host's guard on it applies): a main model that sees images gets the picture itself (Hermes' ``_multimodal``
result), any other gets the words of Hermes' vision model (``auxiliary.vision``) about it; with neither,
the bot is told it can't see pictures here. The picture's letters never reach the model as text.

The same install adds ``upload`` (Eric, 2026-12-14: the bot "can't upload a copy of a file they have"
in the shared browser, "because it opens a file picker"): the bot names a file field, or the button
that opens a page's picker, and its files by their paths on this host in ``text``, one per line.
Conduit for desktop copies them down through the dashboard's file route, in the chat's scope, and puts
them in the field, or in the picker the click opens, caught before it shows; nobody answers a picker.
Its answer is Conduit's as it comes, with a note when the app is from before uploads.

A Hermes whose ``drive_preview`` is laid out differently is left as it is: no look, no upload, and the
rest of the plugin works.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable, Optional

try:
    from . import tool_dispatch
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    # The inner-call flag is shared by every copy (tool_dispatch._shared_flag).
    _spec = _util.spec_from_file_location("conduit_push_tool_dispatch", _pathlib.Path(__file__).with_name("tool_dispatch.py"))
    tool_dispatch = _util.module_from_spec(_spec)
    _spec.loader.exec_module(tool_dispatch)

logger = logging.getLogger(__name__)
_lock = threading.Lock()

TOOL = "drive_preview"
LOOK = "look"
# What the bot is told a look is, after Hermes' own list of actions in the tool's description.
LOOK_DESCRIBED = (" Conduit adds look: a picture of the page as the user sees it, for when its words aren't "
                  "enough (an image, a chart, a layout, what the user points at) or the user asks you to look; "
                  "slower than a read, so not for every page. text: what to look for.")
LOOK_TEXT = " look: what to look for on the page."
UPLOAD = "upload"
# What the bot is told an upload is: its files into the page with no picker anyone has to answer.
UPLOAD_DESCRIBED = (" Conduit adds upload: puts files you have on this host into a file field of the page, with no "
                    "file picker to answer. ref or selector: the file field, its label, or the button or drop area "
                    "that opens the page's picker (a hidden input[type=file] works too); text: each file's full path "
                    "on this host, one per line. The page can read and send them as soon as they're in, as many upload "
                    "fields do, so upload only what the user wants this site to have.")
UPLOAD_TEXT = " upload: the files' paths on this host, one per line."
# What an upload's answer adds when Conduit for desktop is from before uploads.
OLD_APP_UPLOAD_NOTE = ("The user's Conduit for desktop is from before the bot could upload files: updating it is the "
                       "fix. Until then the user picks the file in the page's picker.")
# What install adds to drive_preview: each action, with its words in the description and in text's.
ADDED = ((LOOK, LOOK_DESCRIBED, LOOK_TEXT), (UPLOAD, UPLOAD_DESCRIBED, UPLOAD_TEXT))
# The question a look with no text asks of the picture.
LOOK_QUESTION = "What does this page show? Describe what is on screen as the user sees it."
NO_VISION = ("Conduit took a picture of the page, but this bot's model can't see pictures and Hermes has no vision "
             "model set up to describe one (auxiliary.vision in its config), so there's nothing to show you. Read "
             "its words with desktop_preview action=read, and tell the user a look needs a model that sees images.")
NOT_SEEN = ("Conduit took a picture of the page, but Hermes couldn't look at it just now ({error}). Its words "
            "are still there: desktop_preview action=read.")
# Conduit for desktop's answer to an action it doesn't know, from before looks.
OLD_APP = "doesn’t know the action"
OLD_APP_NOTE = ("The user's Conduit for desktop is from before the bot could look at a page: updating it is the "
                "fix. Its words are still there: desktop_preview action=read.")

_saved: Optional[dict] = None
# How many of the plugin's loads in this process have look on: a gateway serving several profiles loads the
# plugin once for each, and one profile's unload leaves it on for the others.
_loads = 0


def install() -> bool:
    """Adds ``look`` and ``upload`` to Hermes' ``drive_preview``: its list of actions and the schema the
    model is given. True when they're there; anything unexpected leaves them off and the rest of the plugin
    loading."""
    try:
        return _install()
    except Exception:  # noqa: BLE001 — a Hermes that changed under us: no look or upload
        logger.warning("conduit_push: couldn't add look and upload to Hermes' drive_preview", exc_info=True)
        return False


def installed() -> bool:
    """Whether this process's Hermes has look and upload: what the browser lines tell the bot follows it."""
    return _saved is not None


def _install() -> bool:
    global _saved, _loads
    with _lock:
        if _saved is not None:
            _loads += 1
            return True
        try:
            from tools import drive_preview_tool
            from tools.registry import registry
        except Exception:  # noqa: BLE001 — a Hermes without the in-app browser tools
            logger.debug("conduit_push: no drive_preview to add look and upload to", exc_info=True)
            return False
        actions = getattr(drive_preview_tool, "ACTIONS", None)
        schema = registry.get_schema(TOOL) or getattr(drive_preview_tool, "ACT_PREVIEW_SCHEMA", None)
        properties = ((schema or {}).get("parameters") or {}).get("properties") or {}
        action = properties.get("action")
        if (not isinstance(actions, tuple) or not isinstance(action, dict)
                or not isinstance(action.get("enum"), list) or not isinstance(schema.get("description"), str)):
            logger.warning("conduit_push: Hermes' drive_preview isn't laid out as the plugin knows it; "
                           "the bot can't look at the shared browser's page or upload into it")
            return False
        text = properties.get("text")
        saved = {"module": drive_preview_tool, "actions": actions, "schema": schema,
                 "enum": list(action["enum"]), "description": schema["description"],
                 "text": dict(text) if isinstance(text, dict) else None}
        try:
            for name, described, said in ADDED:
                if name not in drive_preview_tool.ACTIONS:
                    drive_preview_tool.ACTIONS = drive_preview_tool.ACTIONS + (name,)
                if name not in action["enum"]:
                    action["enum"].append(name)
                if described not in schema["description"]:
                    schema["description"] += described
                if isinstance(text, dict) and said not in str(text.get("description") or ""):
                    text["description"] = str(text.get("description") or "") + said
        except Exception:
            # Half added: put back what was there, so neither the tool nor the browser lines offer look.
            _restore(saved)
            raise
        _saved, _loads = saved, 1
        return True


def _restore(saved: dict) -> None:
    saved["module"].ACTIONS = saved["actions"]
    schema = saved["schema"]
    properties = schema["parameters"]["properties"]
    properties["action"]["enum"][:] = saved["enum"]
    schema["description"] = saved["description"]
    if saved["text"] is not None:
        properties["text"] = saved["text"]


def uninstall() -> None:
    global _saved, _loads
    with _lock:
        if _saved is None:
            return
        _loads -= 1
        if _loads > 0:
            return
        saved, _saved, _loads = _saved, None, 0
        _restore(saved)


def is_look(tool_name: Any, args: Any) -> bool:
    return (tool_name == TOOL and isinstance(args, dict)
            and str(args.get("action") or "").strip().lower() == LOOK)


def is_upload(tool_name: Any, args: Any) -> bool:
    return (tool_name == TOOL and isinstance(args, dict)
            and str(args.get("action") or "").strip().lower() == UPLOAD)


def uploaded(result: Any) -> Any:
    """An upload's answer as Conduit gave it, with what to do when the app is from before uploads."""
    if not isinstance(result, str):
        return result
    try:
        answer = json.loads(result)
    except ValueError:
        return result
    error = answer.get("error") if isinstance(answer, dict) else None
    if isinstance(error, str) and OLD_APP in error and OLD_APP_UPLOAD_NOTE not in error:
        answer["error"] = f"{error} {OLD_APP_UPLOAD_NOTE}"
        return json.dumps(answer, ensure_ascii=False)
    return result


def _see(picture: str, question: str, task_id: str, session_id: str = "") -> Any:
    """Hermes' vision_analyze on the picture, as a tool call through its dispatch (tool_dispatch): a
    host's pre_tool_call guard on vision_analyze sees it and may refuse it, as it would the bot's own
    call (notifier#1390). A ``_multimodal`` result for a main model that sees images, its vision model's
    words for any other, a guard's refusal as the tool's error; None with neither way to see."""
    from tools import vision_tools

    if not vision_tools.check_vision_requirements():
        return None
    # Inside the drive_preview call this plugin's hook already checked: its own rules let it through.
    return tool_dispatch.run("vision_analyze", {"image_url": picture, "question": question},
                             session_id=session_id, task_id=task_id, own_rules=False)


def _page_line(answer: dict) -> str:
    title = str(answer.get("title") or "").strip()[:200]
    url = str(answer.get("url") or "").strip()[:500]
    where = f"{title} ({url})" if title and url else (title or url)
    line = f"A picture of the shared browser's page as the user sees it: {where}." if where else \
        "A picture of the shared browser's page as the user sees it."
    note = str(answer.get("note") or "").strip()
    return f"{line} {note}" if note else line


def looked(result: Any, question: Any = None, task_id: Any = "",
           see: Callable[[str, str, str, str], Any] = _see, session_id: Any = "") -> Any:
    """What the model gets for a look: Conduit's answer with its picture handed to Hermes' vision
    (*see*), or the answer as it came when it has no picture."""
    if not isinstance(result, str):
        return result
    try:
        answer = json.loads(result)
    except ValueError:
        return result
    if not isinstance(answer, dict):
        return result
    picture = answer.pop("screenshot", None)
    if not isinstance(picture, str) or not picture.startswith("data:image/"):
        error = answer.get("error")
        if isinstance(error, str) and OLD_APP in error and OLD_APP_NOTE not in error:
            answer["error"] = f"{error} {OLD_APP_NOTE}"
            return json.dumps(answer, ensure_ascii=False)
        return result if picture is None else json.dumps(answer, ensure_ascii=False)
    asked = question.strip() if isinstance(question, str) and question.strip() else LOOK_QUESTION
    page = _page_line(answer)
    try:
        seen = see(picture, asked, str(task_id or ""), str(session_id or ""))
    except Exception as exc:  # noqa: BLE001 — the bot is told, the turn goes on
        logger.debug("conduit_push: a look's picture wasn't seen", exc_info=True)
        return json.dumps({"success": False, "error": NOT_SEEN.format(error=type(exc).__name__)},
                          ensure_ascii=False)
    if seen is None:
        return json.dumps({"success": False, "error": NO_VISION}, ensure_ascii=False)
    if isinstance(seen, dict) and seen.get("_multimodal") is True and isinstance(seen.get("content"), list):
        # The picture itself, for a model that sees images: said what page it is.
        parts = [dict(part) if isinstance(part, dict) else part for part in seen["content"]]
        first = next((part for part in parts if isinstance(part, dict) and part.get("type") == "text"), None)
        if first is not None:
            first["text"] = f"{page}\n\n{first.get('text') or ''}".strip()
        else:
            parts.insert(0, {"type": "text", "text": page})
        summary = seen.get("text_summary")
        return {**seen, "content": parts,
                "text_summary": f"{page} {summary}".strip() if isinstance(summary, str) else page}
    # Hermes' vision model's words about it, for a model that doesn't see images.
    if isinstance(seen, str):
        try:
            words = json.loads(seen)
        except ValueError:
            words = None
        if isinstance(words, dict):
            return json.dumps({**words, "page": page}, ensure_ascii=False)
        return json.dumps({"page": page, "analysis": seen}, ensure_ascii=False)
    return seen


def middleware(**kwargs: Any) -> Any:
    """``tool_execution`` middleware: a ``drive_preview`` look's answer handed to Hermes' vision, and an
    upload's told what to do with an app from before uploads."""
    args = kwargs.get("args") or {}
    if is_upload(kwargs.get("tool_name"), args):
        result = kwargs["next_call"](args)
        try:
            return uploaded(result)
        except Exception:  # noqa: BLE001 — middleware must never break the tool call
            logger.debug("conduit_push: an upload's answer couldn't be read", exc_info=True)
            return result
    if not is_look(kwargs.get("tool_name"), args):
        return kwargs["next_call"](args)
    result = kwargs["next_call"](args)
    try:
        return looked(result, args.get("text"), kwargs.get("task_id") or "", session_id=kwargs.get("session_id") or "")
    except Exception as exc:  # noqa: BLE001 — middleware must never break the tool call
        logger.warning("conduit_push: a look's answer couldn't be handed over", exc_info=True)
        # Never the picture's letters as text: the bot is told it wasn't seen.
        return json.dumps({"success": False, "error": NOT_SEEN.format(error=type(exc).__name__)}, ensure_ascii=False)
