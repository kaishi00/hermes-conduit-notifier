"""Exercise the real Hermes registry, lifecycle hooks and authenticated dashboard ASGI app."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from conftest import COPY_IGNORE, PLUGIN, ROOT, TOKEN, own_host

FIXTURES = Path(__file__).parent / "fixtures" / "interactive_plugins"
PROBE = r'''
import hashlib
import json
import os
import re
from pathlib import Path

from fastapi.testclient import TestClient
from hermes_cli.lifecycle import invoke_hook
from hermes_cli.plugins import discover_plugins, get_plugin_manager
from hermes_cli.web_server import app
from hermes_cli.web_server_profiles import _config_profile_scope
from tools.registry import registry

isolation = os.environ["INTERACTIVE_TEST_ISOLATION"]
auth = {"X-Hermes-Session-Token": os.environ["HERMES_DASHBOARD_SESSION_TOKEN"]}
base = "/api/plugins/conduit_push/pages"
parent_id, child_id = "interactive-parent", "interactive-child"


def call(name, args=None, *, session_id=parent_id):
    return json.loads(registry.dispatch(name, args or {}, scope=get_plugin_manager().scope_key,
                                        session_id=session_id))


def publish(producer):
    discover_plugins()
    receipt = call("fixture_" + producer)
    assert receipt.get("ok"), receipt
    assert (receipt["producer_pid"] != os.getpid()) == (isolation == "host"), receipt
    match = re.fullmatch(r'::page\{id="([a-z0-9-]+)" v="(1)"\}', receipt["reply"].splitlines()[-1])
    assert match and match.group(0) == receipt["directive"], receipt
    page_id, version = match.groups()
    assert (page_id, int(version)) == (receipt["id"], receipt["version"]), receipt
    before = call("conduit_page_list")
    assert [page["id"] for page in before["pages"]] == [page_id], before
    child = dict(parent_session_id=parent_id, child_session_id=child_id,
                 child_subagent_id="fixture-child", child_goal="Synthetic report")
    invoke_hook("subagent_start", **child)
    try:
        refusal = call("fixture_" + producer, session_id=child_id)
        assert refusal.get("error") == "subagent" and not {"id", "directive", "reply"} & refusal.keys(), refusal
    finally:
        invoke_hook("subagent_stop", **child)
    refusal = call("conduit_page_publish_interactive", {"title": "Rejected", "document": {
        "version": 1, "blocks": [{"type": "network", "url": "https://example.invalid"}]}})
    assert refusal.get("error") == "invalid" and call("conduit_page_list") == before, refusal
    return receipt


def read_back(producer, profile, other, receipt):
    page_id, version = receipt["id"], str(receipt["version"])
    path = f"{base}/{page_id}/html"
    query = {"v": version, "profile": profile}
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get(path, params=query).status_code == 401
        assert client.get(path, params=query, headers={"X-Hermes-Session-Token": "wrong"}).status_code == 401
        first = client.get(path, params=query, headers=auth)
        assert first.status_code == 200, first.text
        assert first.headers["x-conduit-page-version"] == version
        assert first.headers["cache-control"] == "no-store"
        assert "sandbox allow-scripts" in first.headers["content-security-policy"]
        assert "allow-same-origin" not in first.headers["content-security-policy"]
        assert client.get(path, params={"v": version, "profile": other}, headers=auth).status_code == 404
        assert client.get(f"{base}/{page_id}/data", params={"profile": profile}, headers=auth).json() == {
            "ok": True, "data": {}}
    with TestClient(app, base_url="http://127.0.0.1") as client:
        again = client.get(path, params=query, headers=auth)
        assert again.status_code == 200 and again.content == first.content
    digest = hashlib.sha256(first.content).hexdigest()
    out = Path(os.environ["INTERACTIVE_TEST_EXPORT"])
    (out / (producer + ".html")).write_bytes(first.content)
    (out / (producer + ".json")).write_text(json.dumps(dict(
        id=page_id, version=version, sha256=digest, csp=first.headers["content-security-policy"],
        directive=receipt["directive"], profile=profile, hermes_pid=os.getpid(), producer_pid=receipt["producer_pid"],
    )))


report = publish("interactive_report")
with _config_profile_scope("second"):
    tally = publish("interactive_tally")
assert (report["producer_pid"] != tally["producer_pid"]) == (isolation == "host")
read_back("interactive_report", "current", "second", report)
read_back("interactive_tally", "second", "current", tally)
'''


@pytest.mark.parametrize("isolation", ["in_process", "host"])
def test_interactive_registered_producers(tmp_path, isolation):
    home = tmp_path / "agent"
    for profile_home, producer in [(home, "interactive_report"), (home / "profiles" / "second", "interactive_tally")]:
        plugins = profile_home / "plugins"
        shutil.copytree(ROOT, plugins / PLUGIN, ignore=lambda folder, names: COPY_IGNORE(folder, names) | {".venv"})
        shutil.copytree(FIXTURES / producer, plugins / producer)
        (profile_home / "config.yaml").write_text(yaml.safe_dump({"plugins": {
            "enabled": [PLUGIN, producer], "isolation": isolation,
        }}))
    out = tmp_path / "export"
    out.mkdir()
    env = {"HERMES_HOME": str(home), "HOME": str(tmp_path), "HERMES_DASHBOARD_SESSION_TOKEN": TOKEN,
           "INTERACTIVE_TEST_ISOLATION": isolation, "INTERACTIVE_TEST_EXPORT": str(out),
           "HERMES_MANAGED_DIR": str(tmp_path / "managed"), "TMPDIR": str(tmp_path),
           "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "NO_COLOR": "1", "PYTHONDONTWRITEBYTECODE": "1",
           **own_host(home)}
    result = subprocess.run([sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, timeout=150,
                            cwd=tmp_path)
    assert result.returncode == 0, (result.stdout + result.stderr[-7000:]).replace(TOKEN, "<fixture-token>")
    for producer in ("interactive_report", "interactive_tally"):
        row = json.loads((out / (producer + ".json")).read_text())
        print(f"{isolation}/{row['profile']}: {producer} Hermes PID {row['hermes_pid']}, "
              f"producer PID {row['producer_pid']}; {row['directive']} SHA256 {row['sha256']}; "
              "GET/reopen 200, auth failures 401, profile miss 404, child and unsupported action refused, host data empty")