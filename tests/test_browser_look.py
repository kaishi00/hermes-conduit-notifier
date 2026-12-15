"""browser_look: the bot looks at the shared browser's page when it asks to (drive_preview action look)."""
import importlib.util
import json
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("conduit_push_test_browser_look", ROOT / "browser_look.py")
look = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(look)

PICTURE = "data:image/jpeg;base64,/9j/4AAQ"
ANSWER = json.dumps({"success": True, "url": "https://shop.example.com/item", "title": "Blue mug", "screenshot": PICTURE})


def _native(picture, question, task_id, session_id=""):
    """What Hermes' vision_analyze gives a main model that sees images."""
    return {"_multimodal": True,
            "content": [{"type": "text", "text": f"Image loaded.\n\nQuestion: {question}"},
                        {"type": "image_url", "image_url": {"url": picture}}],
            "text_summary": "Image attached natively for the main model (1.0 KB)."}


def test_a_model_that_sees_images_gets_the_picture_said_what_page_it_is():
    seen = []

    def see(picture, question, task_id, session_id=""):
        seen.append((picture, question, task_id))
        return _native(picture, question, task_id)

    told = look.looked(ANSWER, "the mug's colour", "task-1", see=see)
    assert seen == [(PICTURE, "the mug's colour", "task-1")]
    assert told["_multimodal"] is True
    assert told["content"][1] == {"type": "image_url", "image_url": {"url": PICTURE}}
    first = told["content"][0]["text"]
    assert first.startswith("A picture of the shared browser's page as the user sees it: Blue mug "
                            "(https://shop.example.com/item).")
    assert "the mug's colour" in first and "Blue mug" in told["text_summary"]


def test_a_look_with_no_text_asks_what_the_page_shows():
    asked = []
    look.looked(ANSWER, "  ", "", see=lambda p, q, t, s="": asked.append(q) or _native(p, q, t))
    assert asked == [look.LOOK_QUESTION]


def test_a_model_that_cant_see_images_gets_the_vision_models_words():
    words = json.dumps({"success": True, "analysis": "A blue mug on a white table, priced $12."})
    told = json.loads(look.looked(ANSWER, None, "", see=lambda p, q, t, s="": words))
    assert told["analysis"].startswith("A blue mug")
    assert told["page"].endswith("Blue mug (https://shop.example.com/item).")
    assert PICTURE not in json.dumps(told)


def test_with_no_way_to_see_it_the_bot_is_told_and_never_given_the_letters():
    told = look.looked(ANSWER, None, "", see=lambda p, q, t, s="": None)
    assert json.loads(told) == {"success": False, "error": look.NO_VISION}
    assert "base64" not in told


def test_a_failed_look_says_why_without_the_picture():
    def broken(picture, question, task_id, session_id=""):
        raise RuntimeError("vision provider timed out")

    told = json.loads(look.looked(ANSWER, None, "", see=broken))
    assert told["success"] is False and "RuntimeError" in told["error"]
    assert "base64" not in json.dumps(told)


def test_a_failure_that_quotes_the_picture_never_passes_it_on():
    def quoting(picture, question, task_id, session_id=""):
        raise ValueError(f"provider rejected image_url {picture}")

    told = look.looked(ANSWER, None, "", see=quoting)
    assert "/9j/" not in told and "base64" not in told


def test_an_answer_with_no_picture_stays_as_it_came():
    refused = json.dumps({"success": False, "error": "The shared browser isn’t on screen in Conduit right now."})
    assert look.looked(refused, see=lambda *a: pytest.fail("nothing to see")) == refused
    assert look.looked("not json", see=lambda *a: pytest.fail("nothing to see")) == "not json"


def test_an_app_from_before_looks_is_named_as_the_reason():
    old = json.dumps({"success": False, "error": "Conduit’s shared browser doesn’t know the action “look”."})
    told = json.loads(look.looked(old))
    assert told["error"].endswith(look.OLD_APP_NOTE)
    assert look.looked(json.dumps(told)) == json.dumps(told)


def test_the_middleware_hands_over_only_a_drive_preview_look(monkeypatch):
    monkeypatch.setattr(look, "_see", lambda p, q, t, s="": _native(p, q, t))
    monkeypatch.setattr(look.looked, "__defaults__", (None, "", look._see, ""))
    calls = []

    def next_call(args):
        calls.append(args)
        return ANSWER

    told = look.middleware(tool_name="drive_preview", args={"action": "Look", "text": "price"},
                           next_call=next_call, task_id="t")
    assert told["_multimodal"] is True and calls == [{"action": "Look", "text": "price"}]
    assert look.middleware(tool_name="drive_preview", args={"action": "click", "ref": "b"},
                           next_call=lambda a: "clicked") == "clicked"
    assert look.middleware(tool_name="desktop_preview", args={"action": "look"},
                           next_call=lambda a: "read") == "read"


def test_the_middleware_never_lets_the_letters_through_when_handing_over_breaks(monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("bad")

    monkeypatch.setattr(look, "looked", broken)
    told = look.middleware(tool_name="drive_preview", args={"action": "look"}, next_call=lambda a: ANSWER)
    assert json.loads(told)["success"] is False and "base64" not in told


@pytest.fixture
def hermes(monkeypatch):
    """Hermes' drive_preview as tools/drive_preview_tool.py lays it out, and its registry."""
    schema = {"name": "drive_preview", "description": "Use the desktop preview-pane page.",
              "parameters": {"type": "object", "properties": {
                  "action": {"type": "string", "enum": ["elements", "click"]},
                  "text": {"type": "string", "description": "type: the text."}}, "required": ["action"]}}
    tool = types.ModuleType("tools.drive_preview_tool")
    tool.ACTIONS = ("elements", "click")
    tool.ACT_PREVIEW_SCHEMA = schema
    registry = types.SimpleNamespace(get_schema=lambda name: schema if name == "drive_preview" else None)
    tools = types.ModuleType("tools")
    tools.drive_preview_tool = tool
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.drive_preview_tool", tool)
    monkeypatch.setitem(sys.modules, "tools.registry", types.SimpleNamespace(registry=registry))
    monkeypatch.setattr(look, "_saved", None)
    monkeypatch.setattr(look, "_loads", 0)
    yield tool
    while look._saved is not None:
        look.uninstall()


def test_install_adds_look_and_upload_to_drive_preview_and_uninstall_takes_them_off(hermes):
    assert look.install() is True
    schema = hermes.ACT_PREVIEW_SCHEMA
    assert hermes.ACTIONS == ("elements", "click", "look", "upload")
    assert schema["parameters"]["properties"]["action"]["enum"] == ["elements", "click", "look", "upload"]
    assert schema["description"].endswith(look.LOOK_DESCRIBED + look.UPLOAD_DESCRIBED)
    assert schema["parameters"]["properties"]["text"]["description"] == "type: the text." + look.LOOK_TEXT + look.UPLOAD_TEXT
    assert look.installed() is True
    # A second profile's load adds nothing, and its unload leaves them on for the first.
    assert look.install() is True and hermes.ACTIONS.count("look") == 1 and hermes.ACTIONS.count("upload") == 1
    look.uninstall()
    assert hermes.ACTIONS == ("elements", "click", "look", "upload")
    look.uninstall()
    assert hermes.ACTIONS == ("elements", "click")
    assert schema["parameters"]["properties"]["action"]["enum"] == ["elements", "click"]
    assert schema["description"] == "Use the desktop preview-pane page."
    assert schema["parameters"]["properties"]["text"]["description"] == "type: the text."
    assert look.installed() is False


def test_a_drive_preview_laid_out_differently_is_left_alone(hermes):
    hermes.ACTIONS = ["elements", "click"]
    assert look.install() is False
    assert hermes.ACT_PREVIEW_SCHEMA["parameters"]["properties"]["action"]["enum"] == ["elements", "click"]


def test_a_registry_that_breaks_leaves_look_off_and_the_load_going(hermes, monkeypatch):
    def broken(name):
        raise TypeError("get_schema() missing 1 required positional argument")

    monkeypatch.setattr(sys.modules["tools.registry"].registry, "get_schema", broken)
    assert look.install() is False and look.installed() is False
    assert hermes.ACTIONS == ("elements", "click")


def test_the_vision_models_words_never_replace_the_page_line():
    words = json.dumps({"page": "not this", "analysis": "A mug."})
    told = json.loads(look.looked(ANSWER, None, "", see=lambda p, q, t, s="": words))
    assert told["page"].endswith("Blue mug (https://shop.example.com/item).")


def test_a_look_half_added_is_taken_back_and_not_said(hermes):
    class Refusing(dict):
        def __setitem__(self, key, value):
            if key == "description":
                raise TypeError("frozen")
            super().__setitem__(key, value)

    hermes.ACT_PREVIEW_SCHEMA["parameters"]["properties"]["text"] = Refusing(
        hermes.ACT_PREVIEW_SCHEMA["parameters"]["properties"]["text"])
    assert look.install() is False and look.installed() is False
    schema = hermes.ACT_PREVIEW_SCHEMA
    assert hermes.ACTIONS == ("elements", "click")
    assert schema["parameters"]["properties"]["action"]["enum"] == ["elements", "click"]
    assert schema["description"] == "Use the desktop preview-pane page."


def test_the_picture_goes_to_vision_analyze_through_hermes_dispatch(monkeypatch):
    """notifier#1390: the look's vision step is a vision_analyze tool call a
    host's pre_tool_call guard can refuse; the bot is told the refusal."""
    seen = []
    dispatch = look.tool_dispatch

    def handle_function_call(name, args, **ids):
        seen.append((name, args["question"], ids, dispatch.inner()))
        return json.dumps({"error": "Blocked by vision-policy: no screenshots leave this host."})

    vision_tools = types.SimpleNamespace(check_vision_requirements=lambda: True,
                                         _handle_vision_analyze=lambda *a, **k: pytest.fail("ran around Hermes"))
    monkeypatch.setitem(sys.modules, "tools", types.SimpleNamespace(vision_tools=vision_tools))
    monkeypatch.setitem(sys.modules, "tools.vision_tools", vision_tools)
    monkeypatch.setattr(dispatch, "dispatcher", lambda: handle_function_call)
    told = json.loads(look.middleware(tool_name="drive_preview", args={"action": "look", "text": "price"},
                                      next_call=lambda a: ANSWER, task_id="t", session_id="chat-1"))
    assert seen == [("vision_analyze", "price", {"session_id": "chat-1", "task_id": "t"}, True)]
    assert "no screenshots leave this host" in told["error"] and told["page"].startswith("A picture")
    monkeypatch.setattr(dispatch, "dispatcher", lambda: None)
    told = json.loads(look.middleware(tool_name="drive_preview", args={"action": "look"},
                                      next_call=lambda a: ANSWER, task_id="t"))
    assert told["success"] is False and "LookupError" in told["error"]


def test_an_upload_goes_through_as_conduit_answered_it():
    calls = []
    answer = json.dumps({"success": True, "acted": "put “cv.pdf” into input"})

    def next_call(args):
        calls.append(args)
        return answer

    args = {"action": "upload", "ref": "input-resume", "text": "/home/bot/cv.pdf"}
    assert look.middleware(tool_name="drive_preview", args=args, next_call=next_call) == answer
    assert calls == [args]


def test_an_upload_to_an_app_from_before_uploads_says_updating_it_is_the_fix():
    old = json.dumps({"success": False, "error": "Conduit’s shared browser doesn’t know the action “upload”."})
    told = json.loads(look.middleware(tool_name="drive_preview", args={"action": "upload"}, next_call=lambda args: old))
    assert told["error"].endswith(look.OLD_APP_UPLOAD_NOTE)
    # Told once, however often it passes through.
    assert look.uploaded(json.dumps(told)) == json.dumps(told)
