"""Two registered producer plugins through real Hermes dispatch and the authenticated dashboard ASGI app."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from conftest import COPY_IGNORE, PLUGIN, ROOT, TOKEN, own_host

FIXTURES = Path(__file__).parent / "fixtures" / "portable_plugins"
PROBE = r'''
import json
import os
import re

from fastapi.testclient import TestClient
from hermes_cli.lifecycle import invoke_hook
from hermes_cli.plugins import discover_plugins, get_plugin_manager
from hermes_cli.web_server import app
from hermes_cli.web_server_profiles import _config_profile_scope
from tools.registry import registry


isolation = os.environ["PORTABLE_TEST_ISOLATION"]
parent_id = "portable-fixture-turn"
child_id = "portable-fixture-child"


def call(name, args, *, session_id=parent_id):
    return json.loads(registry.dispatch(name, args, scope=get_plugin_manager().scope_key,
                                        session_id=session_id))


def exercise(producer, args):
    discover_plugins()
    receipt = call(producer, args)
    assert receipt.get("ok"), receipt
    assert (receipt["producer_pid"] != os.getpid()) == (isolation == "host"), receipt
    before = call("conduit_page_list", {})
    assert before.get("ok") and [page["id"] for page in before["pages"]] == [receipt["id"]], before
    # Emit the same lifecycle event as Hermes' delegation runner, without a model.
    # Unlike a ContextVar in the parent, the lifecycle hook also reaches the hosted notifier.
    child = {"parent_session_id": parent_id, "child_session_id": child_id,
             "child_subagent_id": "fixture-child", "child_goal": "Synthetic report"}
    invoke_hook("subagent_start", **child)
    try:
        denied = call(producer, args, session_id=child_id)
        assert denied.get("ok") is False and denied.get("error") == "subagent", denied
        assert not {"directive", "id", "reply", "version"}.intersection(denied), denied
        assert denied["producer_pid"] == receipt["producer_pid"], denied
        assert call("conduit_page_list", {}) == before
    finally:
        invoke_hook("subagent_stop", **child)
    return receipt


weather = exercise("fixture_weather_report", {})
with _config_profile_scope("second"):
    inventory = exercise("fixture_inventory_report", {"item": "Bolts & nuts", "count": 17})

assert (weather["producer_pid"] != inventory["producer_pid"]) == (isolation == "host")

base = "/api/plugins/conduit_push/pages"
auth = {"X-Hermes-Session-Token": os.environ["HERMES_DASHBOARD_SESSION_TOKEN"]}
for receipt, profile, missing, marker in [
    (weather, "current", "second", "<strong>18°C</strong>"),
    (inventory, "second", "current", "<th>Bolts &amp; nuts</th><td>17</td>"),
]:
    # Derive the route arguments from what the producer emitted in its chat text,
    # not from fields supplied separately by the publisher.
    match = re.fullmatch(r'::page\{id="([a-z0-9-]+)" v="([1-9][0-9]*)"\}', receipt["reply"].splitlines()[-1])
    assert match, receipt
    page_id, version = match.groups()
    assert (page_id, int(version)) == (receipt["id"], receipt["version"])
    path = f"{base}/{page_id}/html"
    query = {"v": version, "profile": profile}
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get(path, params=query).status_code == 401
    assert client.get(path, params=query, headers={"X-Hermes-Session-Token": "wrong"}).status_code == 401
    first = client.get(path, params=query, headers=auth)
    assert first.status_code == 200, first.text
    assert marker in first.text
    assert first.headers["content-type"] == "text/html; charset=utf-8"
    assert first.headers["x-conduit-page-version"] == version
    assert first.headers["cache-control"] == "no-store"
    assert "sandbox" in first.headers["content-security-policy"]
    assert "allow-same-origin" not in first.headers["content-security-policy"]
    assert "default-src 'none'" in first.text
    assert client.get(path, params={"v": version, "profile": missing}, headers=auth).status_code == 404
    assert client.get(f"{base}/{page_id}/data", params={"profile": profile}, headers=auth).json() == {
        "ok": True, "data": {}}
    assert client.get(f"{base}/{page_id}/data", params={"profile": missing}, headers=auth).status_code == 404
    # Reopen via a fresh viewer and repeat the versioned read.
    client.close()
    if profile == "current":
        newer = call("conduit_page_publish", {"title": "Later forecast", "html": "<p>Updated</p>", "page_id": page_id})
        assert newer.get("version") == 2, newer
    reopened = TestClient(app, base_url="http://127.0.0.1")
    again = reopened.get(path, params=query, headers=auth)
    reopened.close()
    assert again.status_code == 200 and again.content == first.content
    print(f"{isolation}/{profile}: Hermes PID {os.getpid()}, producer PID {receipt['producer_pid']}; "
          "authenticated GET 200, repeat 200, unauthenticated/bad token 401, other profile 404; "
          "child refused (subagent), list unchanged")

assert weather["id"] != inventory["id"]
'''


@pytest.mark.parametrize("isolation", ["in_process", "host"])
def test_registered_plugins_publish_cards_read_by_the_same_authenticated_pages_routes(tmp_path, isolation):
    home = tmp_path / "agent"
    for profile_home, producer in [(home, "portable_weather"), (home / "profiles" / "second", "portable_inventory")]:
        plugins = profile_home / "plugins"
        shutil.copytree(ROOT, plugins / PLUGIN, ignore=lambda folder, names: COPY_IGNORE(folder, names) | {".venv"})
        shutil.copytree(FIXTURES / producer, plugins / producer)
        (profile_home / "config.yaml").write_text(yaml.safe_dump({"plugins": {
            "enabled": [PLUGIN, producer], "isolation": isolation,
        }}))
    env = {"HERMES_HOME": str(home), "HOME": str(tmp_path), "HERMES_DASHBOARD_SESSION_TOKEN": TOKEN,
           "PORTABLE_TEST_ISOLATION": isolation, "HERMES_MANAGED_DIR": str(tmp_path / "managed"),
           "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "NO_COLOR": "1", "PYTHONDONTWRITEBYTECODE": "1",
           **own_host(home)}
    result = subprocess.run([sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, timeout=150,
                            cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr[-7000:]
    print(result.stdout, end="")
