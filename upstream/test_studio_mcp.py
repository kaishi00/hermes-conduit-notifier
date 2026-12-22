"""``hermes conduit-push studio-mcp`` answers an MCP client over a real Hermes' stdin and
stdout: nothing Hermes prints while it starts gets in among the answers, and the tool is
there with no MCP package installed."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from conftest import _hermes_bin, own_host


@pytest.mark.parametrize("profile", ["default", "second"])
def test_an_mcp_client_finds_the_studio_tool(dashboard, profile):
    ask = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "probe", "version": "1"}}},
           {"jsonrpc": "2.0", "method": "notifications/initialized"},
           {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    command = [_hermes_bin(), *([] if profile == "default" else ["-p", profile]), "conduit-push", "studio-mcp"]
    env = {**os.environ, "HERMES_HOME": str(dashboard.home), "NO_COLOR": "1", **own_host(dashboard.home)}
    ran = subprocess.run(command, input="".join(json.dumps(line) + "\n" for line in ask), env=env,
                         capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr[-4000:]
    answers = [json.loads(line) for line in ran.stdout.splitlines()]
    assert [answer["id"] for answer in answers] == [1, 2]
    assert answers[0]["result"]["protocolVersion"] == "2025-06-18"
    assert [tool["name"] for tool in answers[1]["result"]["tools"]] == ["conduit_studio"]
