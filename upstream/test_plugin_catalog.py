"""The plugin catalog built once and kept: the plugin's /plugin-catalog lists the
same plugins as Hermes' own GET /api/dashboard/plugins/catalog, through Hermes'
functions, slimmed to what the apps read (hermes-conduit #3545).

The file's name sorts after the modules that start a dashboard of their own:
Hermes 0.23.4 refuses a second dashboard while the shared one here is running."""

from __future__ import annotations

import json
import urllib.request

from conftest import TOKEN

BASE = "/api/plugins/conduit_push"


def _get(dashboard, path):
    req = urllib.request.Request(f"http://127.0.0.1:{dashboard.port}{path}", headers={"X-Hermes-Session-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read())


def test_the_kept_catalog_lists_what_hermes_lists(dashboard):
    hermes = _get(dashboard, "/api/dashboard/plugins/catalog")
    ours = _get(dashboard, f"{BASE}/plugin-catalog")
    assert [e["name"] for e in ours["entries"]] == [e["name"] for e in hermes["entries"]]
    assert ours["entries"], "Hermes' catalog lists plugins"
    by_name = {e["name"]: e for e in hermes["entries"]}
    for entry in ours["entries"]:
        full = by_name[entry["name"]]
        assert entry.get("installed", False) == bool(full.get("installed"))
        assert entry.get("tier") == full.get("tier")
        assert "capability_summary" not in entry
    again = _get(dashboard, f"{BASE}/plugin-catalog")
    assert again == ours, "kept between reads"
