"""Live Pages across profiles on a real Hermes dashboard (notifier#1858).

Verifies that the plugin's /pages routes (list, meta, versioned HTML with
Content-Type, X-Conduit-Page-Version, and sandbox CSP headers, and per-page
data) stay isolated per profile both in-process (launch profile and
?conduit_profile=) and through Hermes PLG-3's secondary plugin host
(?profile=second), and that a profile that hasn't enabled the plugin is
refused.
"""

from __future__ import annotations

import contextlib
import importlib.util
import urllib.error
import urllib.request
from typing import Any, Dict, Tuple

import pytest

from conftest import ROOT, TOKEN
from test_profile_routing import _hermes_gates_profile_consent

_SPEC = importlib.util.spec_from_file_location("upstream_page_store", ROOT / "page_store.py")
assert _SPEC is not None and _SPEC.loader is not None
_PAGE_STORE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_PAGE_STORE)


def _raw_get(dashboard, path: str, **query: str) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(
        dashboard.plugin_url(path, **query),
        method="GET",
        headers={"X-Hermes-Session-Token": TOKEN, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return exc.code, headers, exc.read()


def _assert_html_headers(headers: Dict[str, str], version: int, context: Any) -> None:
    assert headers.get("content-type", "").lower() == "text/html; charset=utf-8", (context, headers)
    assert headers.get("x-conduit-page-version") == str(version), (context, headers)
    assert headers.get("cache-control") == "no-store", (context, headers)
    assert headers.get("x-content-type-options", "").lower() == "nosniff", (context, headers)
    csp = headers.get("content-security-policy", "")
    assert csp.startswith("sandbox allow-scripts"), (context, headers)
    assert "allow-same-origin" not in csp.lower(), (context, headers)


def test_live_pages_follow_profile_and_preserve_html_headers(dashboard):
    launch_store = _PAGE_STORE.PageStore(dashboard.home)
    second_store = _PAGE_STORE.PageStore(dashboard.home / "profiles" / "second")

    launch_html = "<!DOCTYPE html><html><body><h1>Launch</h1></body></html>"
    second_v1 = "<!DOCTYPE html><html><body><h1>Second v1</h1></body></html>"
    second_v2 = "<!DOCTYPE html><html><body><h1>Second v2</h1></body></html>"

    launch_id = launch_store.publish("Launch Page", launch_html)["id"]
    second_id = second_store.publish("Second Page", second_v1)["id"]
    second_store.publish("Second Page", second_v2, page_id=second_id, note="update")

    try:
        # Launch profile (implicit and explicit ?profile=default): sees only its own page.
        for query in ({}, {"profile": "default"}):
            status, body = dashboard.get("pages", **query)
            assert status == 200, (query, body)
            ids = [row["id"] for row in body["pages"]]
            assert launch_id in ids and second_id not in ids, (query, body)

            status, headers, raw = _raw_get(dashboard, f"pages/{launch_id}/html", **query)
            assert status == 200 and raw.decode("utf-8") == launch_html, (query, status, raw)
            _assert_html_headers(headers, 1, query)

            status, _ = dashboard.get(f"pages/{second_id}", **query)
            assert status == 404, (query, status)

        # Secondary profile via ?profile=second (Hermes PLG-3 plugin_host_child) and
        # via ?conduit_profile=second (in-process dashboard scope).
        for param in ("profile", "conduit_profile"):
            scope = {param: "second"}
            status, body = dashboard.get("pages", **scope)
            assert status == 200, (scope, body)
            rows = {row["id"]: row for row in body["pages"]}
            assert second_id in rows and launch_id not in rows, (scope, body)
            assert rows[second_id]["version_count"] == 2, body

            status, meta = dashboard.get(f"pages/{second_id}", **scope)
            assert status == 200 and meta["page"]["current"] == 2, (scope, meta)
            assert [v["n"] for v in meta["page"]["versions"]] == [1, 2], meta

            status, headers, raw = _raw_get(dashboard, f"pages/{second_id}/html", **scope)
            assert status == 200 and raw.decode("utf-8") == second_v2, (scope, status, raw)
            _assert_html_headers(headers, 2, scope)

            status, headers, raw = _raw_get(dashboard, f"pages/{second_id}/html", v="1", **scope)
            assert status == 200 and raw.decode("utf-8") == second_v1, (scope, status, raw)
            _assert_html_headers(headers, 1, scope)

            # Isolation: launch's page is not visible on second.
            status, _ = dashboard.get(f"pages/{launch_id}", **scope)
            assert status == 404, (scope, status)

            # Per-page data lands in second's store.
            key = f"via_{param}"
            status, saved = dashboard.request("PUT", f"pages/{second_id}/data/{key}", body={"value": param}, **scope)
            assert status == 200 and saved.get("ok") is True, (scope, saved)
            assert second_store.data(second_id).get(key) == param
            status, removed = dashboard.request("DELETE", f"pages/{second_id}/data/{key}", **scope)
            assert status == 200 and removed.get("removed") is True, (scope, removed)
    finally:
        with contextlib.suppress(Exception):
            launch_store.delete(launch_id)
        with contextlib.suppress(Exception):
            second_store.delete(second_id)


def test_live_pages_respect_profile_consent(dashboard):
    if not _hermes_gates_profile_consent(dashboard):
        pytest.skip("this Hermes has no per-profile plugin consent")
    launch_store = _PAGE_STORE.PageStore(dashboard.home)
    launch_id = launch_store.publish("Consent Check", "<!DOCTYPE html><html><body>hi</body></html>")["id"]
    try:
        for param in ("profile", "conduit_profile"):
            status, body = dashboard.get("pages", **{param: "disabled"})
            assert status in (401, 403, 404), (param, status, body)
            status, body = dashboard.get(f"pages/{launch_id}/html", **{param: "disabled"})
            assert status in (401, 403, 404), (param, status, body)
    finally:
        with contextlib.suppress(Exception):
            launch_store.delete(launch_id)
