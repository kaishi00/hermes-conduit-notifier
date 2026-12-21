"""The Conduit Studio MCP server on this host: one ``conduit_studio`` tool,
``studio_tool.handle`` with the arguments and the current profile, over stdio."""

import asyncio
import importlib.util
import json
import os
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

pytest.importorskip("mcp")
from mcp.types import TextContent

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tool = _load("conduit_push.studio_tool", ROOT / "studio_tool.py")
studio_mcp = _load("conduit_push.studio_mcp", ROOT / "studio_mcp.py")


def test_list_tools_serves_the_conduit_studio_tool():
    result = asyncio.run(studio_mcp.list_tools())
    assert len(result.tools) == 1
    served = result.tools[0]
    assert served.name == "conduit_studio"
    assert served.description == tool.SCHEMA["description"]
    assert served.input_schema == tool.SCHEMA["parameters"]


def test_call_tool_forwards_arguments_and_profile(monkeypatch):
    seen = []

    def handle(args, *, session_id=None, profile="default"):
        seen.append((args, session_id, profile))
        return json.dumps({"ok": True, "action": args.get("action")})

    monkeypatch.setattr(tool, "handle", handle)
    arguments = {"action": "status", "text": "Working"}
    result = asyncio.run(studio_mcp.call_tool("conduit_studio", arguments, "nahida"))
    assert result.is_error is False
    assert len(result.content) == 1 and isinstance(result.content[0], TextContent)
    assert result.content[0].text == json.dumps({"ok": True, "action": "status"})
    assert seen == [(arguments, None, "nahida")]
    asyncio.run(studio_mcp.call_tool("conduit_studio", None, "nahida"))
    assert seen[-1] == ({}, None, "nahida")


def test_an_unknown_tool_is_an_error_result(monkeypatch):
    def handle(*args, **kwargs):
        raise AssertionError("handle must not be called for an unknown tool")

    monkeypatch.setattr(tool, "handle", handle)
    result = asyncio.run(studio_mcp.call_tool("not_a_tool", {}, "nahida"))
    assert result.is_error is True
    assert len(result.content) == 1 and isinstance(result.content[0], TextContent)
    assert "not_a_tool" in result.content[0].text
