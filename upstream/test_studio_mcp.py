"""``hermes conduit-push studio-mcp`` answers an MCP client over a real Hermes' stdin and
stdout: nothing Hermes prints while it starts gets in among the answers, and the tool is
there with no MCP package installed. A call goes out as the profile it was started for."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from conftest import _hermes_bin, own_host


def _started(dashboard, profile):
    command = [_hermes_bin(), *([] if profile == "default" else ["-p", profile]), "conduit-push", "studio-mcp"]
    env = {**os.environ, "HERMES_HOME": str(dashboard.home), "NO_COLOR": "1", **own_host(dashboard.home)}
    return subprocess.Popen(command, env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)


@pytest.mark.parametrize("profile", ["default", "second"])
def test_an_mcp_client_finds_the_studio_tool(dashboard, profile):
    ask = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "probe", "version": "1"}}},
           {"jsonrpc": "2.0", "method": "notifications/initialized"},
           {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    server = _started(dashboard, profile)
    out, err = server.communicate("".join(json.dumps(line) + "\n" for line in ask), timeout=120)
    assert server.returncode == 0, err[-4000:]
    answers = [json.loads(line) for line in out.splitlines()]
    assert [answer["id"] for answer in answers] == [1, 2]
    assert answers[0]["result"]["protocolVersion"] == "2025-06-18"
    assert [tool["name"] for tool in answers[1]["result"]["tools"]] == ["conduit_studio"]


@pytest.mark.parametrize("profile", ["default", "second"])
def test_a_call_reaches_the_computer_as_its_profiles_bot(dashboard, profile):
    computer = f"studio-mcp-{profile}"
    home = dashboard.home if profile == "default" else dashboard.home / "profiles" / profile
    about = home / "profile.yaml"
    before = about.read_bytes() if about.exists() else None
    about.write_text(f"display_name: Studio {profile}\n")
    assert dashboard.get("studio/next", computer=computer, name=computer, wait="0")[0] == 200
    server = _started(dashboard, profile)
    try:
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "conduit_studio", "arguments": {"action": "notes", "computer": computer}}}) + "\n")
        server.stdin.flush()
        requests, end = [], time.monotonic() + 60
        while not requests and time.monotonic() < end:
            status, found = dashboard.get("studio/next", computer=computer, name=computer, wait="2")
            assert status == 200, found
            requests = found["requests"]
        assert [(asked["profile"], asked["bot"], asked["tool"]) for asked in requests] == [
            (profile, f"Studio {profile}", "notes")]
        result = {"ok": True, "production": "Afterglow", "data": {"notes": []}}
        assert dashboard.request("POST", "studio/result", body={
            "computer": computer, "id": requests[0]["id"], "result": result})[1]["taken"]
        answer = json.loads(server.stdout.readline())
        assert answer["id"] == 1 and "Afterglow" in answer["result"]["content"][0]["text"]
        assert server.communicate(timeout=30) and server.returncode == 0
    finally:
        server.kill()
        server.wait(15)
        if before is None:
            about.unlink()
        else:
            about.write_bytes(before)
