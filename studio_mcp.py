"""Serve the ``conduit_studio`` Hermes tool to MCP clients on this host over stdio."""

from __future__ import annotations

import functools
import logging
import sys
from typing import Any

import anyio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from . import studio_tool

logger = logging.getLogger("hermes.plugins.conduit_push")


async def list_tools() -> ListToolsResult:
    return ListToolsResult(tools=[
        Tool(name=studio_tool.TOOL_NAME, description=studio_tool.SCHEMA["description"],
             input_schema=studio_tool.SCHEMA["parameters"]),
    ])


async def call_tool(name: str, arguments: dict[str, Any] | None = None, profile: str = "default") -> CallToolResult:
    if name != studio_tool.TOOL_NAME:
        return CallToolResult(content=[TextContent(type="text", text=f"Unknown tool: {name}")], is_error=True)
    try:
        result = await anyio.to_thread.run_sync(
            functools.partial(studio_tool.handle, arguments or {}, session_id=None, profile=profile))
    except Exception:  # noqa: BLE001 — an MCP tool call reports errors in its result
        logger.exception("%s failed over MCP", studio_tool.TOOL_NAME)
        return CallToolResult(content=[TextContent(type="text", text=f"{studio_tool.TOOL_NAME} failed")], is_error=True)
    return CallToolResult(content=[TextContent(type="text", text=result)])


def build_server(profile: str) -> Server:
    async def on_list_tools(ctx: Any, params: Any) -> ListToolsResult:
        return await list_tools()

    async def on_call_tool(ctx: Any, params: Any) -> CallToolResult:
        return await call_tool(params.name, params.arguments, profile)

    return Server("conduit-studio", on_list_tools=on_list_tools, on_call_tool=on_call_tool)


def run(profile: str) -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    async def serve() -> None:
        server = build_server(profile)
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    try:
        anyio.run(serve)
    except KeyboardInterrupt:
        pass
