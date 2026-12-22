"""The Watch receives synthetic facts over its original call grant, not a phone reply."""

import contextlib
import importlib.util
import json
import os
import pathlib
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push/watch-tools"
SCOPE = "abcdef01-2345-4678-9abc-0123456789ab"
OTHER = str(uuid.uuid4())


def load():
    spec = importlib.util.spec_from_file_location("watch_consent_test", ROOT / "dashboard" / "plugin_api.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = load()
wt = api.watch_tools
MEMORY_CONTEXT = api.memory.memory_context  # the fixture replaces it


@pytest.fixture
def setup(tmp_path, monkeypatch):
    current = threading.local()

    @contextlib.contextmanager
    def profile(name):
        current.home = tmp_path / (name or "default")
        try:
            yield
        finally:
            del current.home

    def pairing():
        home = getattr(current, "home", tmp_path / "default")
        home.mkdir(exist_ok=True)
        path = home / "conduit-push.json"
        if not path.exists():
            path.write_text(json.dumps({"gateway_id": "gateway", "credential": "synthetic",
                                        "relay_url": "https://relay.example"}))
        return path

    def relay(url, method, credential, body, timeout):
        if method == "DELETE":
            return 204, {}
        assert "memory_scope" not in body
        return 201, {"grant_id": wt._b64u(os.urandom(16))}

    seen = []

    def context(key, limiter_key):
        seen.append(("context", current.home.name))
        return {"context": "Likes tea", "recall": True, "provider": "hidden"}

    def recall(query, key, limiter_key):
        seen.append((query, current.home.name))
        return {"results": "Afternoon tea", "provider": "hidden"}

    monkeypatch.setattr(api.core, "_profile_scope", profile)
    monkeypatch.setattr(api.core, "_pairing_state_path", pairing)
    monkeypatch.setattr(wt, "_watch_grants", wt._WatchGrants())
    monkeypatch.setattr(wt, "_watch_grant_limiter", api.core._MintLimiter(100, 60.0))
    monkeypatch.setattr(wt, "_relay_request", relay)
    monkeypatch.setattr(wt, "_start_watch_poller", lambda grant: None)
    monkeypatch.setattr(api.memory, "memory_context", context)
    monkeypatch.setattr(api.memory, "run_memory_recall", recall)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/conduit_push")
    return TestClient(app), seen


def opened(client, profile="default", scope=SCOPE, recall=True, **kwargs):
    body = {"tools": ["web_search"], "memory_scope": scope, "memory_recall": recall, **kwargs}
    response = client.post(f"{BASE}/grant?profile={profile}", json=body)
    assert response.status_code == 200, response.text
    answer = response.json()
    assert "web_search" in answer["tools"]
    assert ("watch_memory" in answer["tools"]) == ("memory_scope" in answer)
    return answer, wt._watch_grants.get(answer["grant_id"])


def off(client, profile="default", scope=SCOPE):
    response = client.post(f"{BASE}/memory-off?profile={profile}", json={"memory_scope": scope})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "memory_scope": scope, "revoked": True}


def call(grant, op, scope=SCOPE, **args):
    rid = wt._b64u(os.urandom(16))
    request = {"tool": "watch_memory", "args": {"op": op, "memory_scope": scope, **args}}
    sealed = wt.seal_watch_tool(grant.call_key, "call", grant.grant_id, rid, request)
    answers = []

    def post(url, method, credential, body, timeout):
        assert url.endswith("/results/" + rid) and method == "POST"
        answers.append(wt.open_watch_tool(grant.result_key, "result", grant.grant_id, rid, body, max_bytes=64 * 1024))
        return 200, {}

    assert wt.answer_watch_call(grant, {"rid": rid, **sealed}, relay=post) == "answered"
    [answer] = answers
    return answer


def refused(answer):
    assert answer["ok"] is False and answer["status"] in (403, 410)
    assert set(answer) == {"ok", "status", "detail"}


def test_standalone_watch_context_recall_revoke_and_rejoin(setup):
    client, seen = setup
    reply, grant = opened(client, profile="work", tools=["web_search", "recall_memory"])
    assert reply["tools"] == ["web_search", "watch_memory"] and reply["memory_scope"] == SCOPE
    refused(wt.run_watch_tool(grant, {"tool": "recall_memory", "args": {"query": "legacy"}}))
    ok = {"ok": True, "memory_scope": SCOPE}
    assert call(grant, "context") == {**ok, "op": "context", "context": "Likes tea", "recall": True}
    assert call(grant, "recall", query="when?") == {**ok, "op": "recall", "results": "Afternoon tea"}
    assert call(grant, "check") == {**ok, "op": "check", "allowed": True}
    _, renewal = opened(client, profile="work", carry_jobs_from=grant.grant_id)
    for source in (grant, renewal):
        assert call(source, "revoke") == {**ok, "op": "revoke", "revoked": True}
        for target in (grant, renewal):
            refused(call(target, "check"))
            refused(call(target, "context"))
            refused(call(target, "recall", query="again"))
            assert not target.closed.is_set()
    assert seen == [("context", "work"), ("when?", "work")]
    _, fresh = opened(client, profile="work", scope=OTHER)
    assert call(fresh, "recall", OTHER, query="new")["results"] == "Afternoon tea"


def test_phone_revocation_before_setup_survives_restart_and_is_home_bound(setup, monkeypatch):
    client, seen = setup
    off(client, profile="Case")
    off(client, profile="Case")
    monkeypatch.setattr(wt, "_watch_grants", wt._WatchGrants())
    reply, stale = opened(client, profile="Case", tools=["web_search", "recall_memory"])
    assert reply["tools"] == ["web_search"]
    refused(call(stale, "context"))
    _, other = opened(client, profile="case")
    assert call(other, "context")["context"] == "Likes tea"
    assert seen == [("context", "case")]
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "")
    response = client.post(f"{BASE}/memory-off?profile=case", json={"memory_scope": SCOPE})
    assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    assert call(other, "check")["allowed"]


def test_racing_grant_completion_cannot_restore_a_phone_veto(setup, monkeypatch):
    client, seen = setup
    monkeypatch.setattr(wt, "_start_watch_poller", lambda grant: off(client))
    reply, live = opened(client)
    assert reply["tools"] == ["web_search"] and not live.closed.is_set()
    refused(call(live, "context"))
    assert not seen


def test_legacy_grant_and_unscoped_renewal_are_distinct(setup):
    client, seen = setup
    legacy = {"tools": ["web_search", "recall_memory"]}
    reply = client.post(f"{BASE}/grant", json=legacy).json()
    assert reply["tools"] == legacy["tools"] and "memory_scope" not in reply
    _, first = opened(client)
    reply = client.post(f"{BASE}/grant", json={**legacy, "carry_jobs_from": first.grant_id}).json()
    assert reply["tools"] == ["web_search"] and not seen


def test_scope_can_only_narrow_even_if_grants_arrive_out_of_order(setup):
    client, seen = setup
    _, first = opened(client)
    _, narrowed = opened(client, recall=False)
    refused(call(first, "recall", query="older grant"))
    assert call(narrowed, "context")["recall"] is False
    _, stale = opened(client, recall=True)
    refused(call(stale, "recall", query="late grant"))
    assert seen == [("context", "default")]


def test_context_only_cannot_be_widened_by_a_renewal_or_legacy_tool(setup):
    client, seen = setup
    _, first = opened(client, recall=False)
    _, replay = opened(client, recall=True, carry_jobs_from=first.grant_id)
    for grant in (first, replay):
        assert call(grant, "context")["recall"] is False
        refused(call(grant, "recall", query="private"))
        refused(call(grant, "context", OTHER))
        refused(call(grant, "revoke", OTHER))
        refused(call(grant, "context", profile=None))
        refused(call(grant, "enable"))
        refused(call(grant, "check", query="extra"))
        assert call(grant, "check")["allowed"]
    assert seen == [("context", "default")] * 2
    reply, _ = opened(client, scope=OTHER, carry_jobs_from=first.grant_id)
    assert reply["tools"] == ["web_search"]


def test_off_during_lookup_and_just_before_post_blocks_delivery(setup, monkeypatch):
    client, seen = setup
    _, grant = opened(client)
    entered, release = threading.Event(), threading.Event()

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return {"results": "private"}

    monkeypatch.setattr(api.memory, "run_memory_recall", held)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(call, grant, "recall", query="private")
        assert entered.wait(5)
        off(client)
        release.set()
        refused(pending.result(timeout=5))
    _, fresh = opened(client, scope=OTHER)
    seal = wt.seal_watch_tool

    def revoke_while_sealing(key, direction, gid, rid, payload):
        sealed = seal(key, direction, gid, rid, payload)
        if direction == "result" and payload.get("context"):
            off(client, scope=OTHER)
        return sealed

    monkeypatch.setattr(wt, "seal_watch_tool", revoke_while_sealing)
    refused(call(fresh, "context", OTHER))
    assert seen == [("context", "default")]


def test_revoke_during_provider_lock_wait_never_sends_the_query(setup, monkeypatch):
    client, _ = setup
    _, grant = opened(client)
    entry = api.memory._ProviderEntry("synthetic")
    waiting, sent = threading.Event(), []
    entry.call_lock.acquire()

    def read(query, key, limiter_key):
        waiting.set()
        return entry.call(lambda: sent.append(query) or {"results": "private"}, time.monotonic() + 5, "recall")

    monkeypatch.setattr(api.memory, "run_memory_recall", read)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(call, grant, "recall", query="held")
        assert waiting.wait(5)
        off(client)
        entry.call_lock.release()
        refused(pending.result(timeout=5))
    assert sent == []
    _, fresh = opened(client, scope=OTHER)
    assert call(fresh, "recall", OTHER, query="fresh")["results"] == "private"
    assert sent == ["fresh"]


def test_revocation_while_waiting_for_worker_prevents_provider_call(setup, monkeypatch):
    client, seen = setup
    _, grant = opened(client)
    submit = api.memory._memory_executor.submit

    def revoke_then_submit(*args):
        off(client)
        return submit(*args)

    monkeypatch.setattr(api.memory._memory_executor, "submit", revoke_then_submit)
    refused(call(grant, "recall", query="held"))
    assert not seen


@pytest.mark.parametrize("bad", [None, {}, [], True, "x", SCOPE.upper(), SCOPE + "\n"])
def test_malformed_scope_never_grants_unscoped_recall(setup, bad):
    client, seen = setup
    reply, _ = opened(client, scope=bad, tools=["web_search", "recall_memory"])
    assert reply["tools"] == ["web_search"]
    response = client.post(f"{BASE}/memory-off", json={"memory_scope": bad})
    assert response.status_code == 400 and not seen


def test_malformed_request_and_expiry_cannot_reach_provider(setup):
    client, seen = setup
    reply, _ = opened(client, recall=1, tools=["web_search", "recall_memory"])
    assert reply["tools"] == ["web_search"]
    _, grant = opened(client)
    for args in ({}, {"query": " "}, {"query": True}, {"query": "ok", "extra": False}):
        refused(call(grant, "recall", **args))
    grant.expires_at = time.monotonic() - 1
    refused(call(grant, "context"))
    assert not seen


def test_storage_failure_does_not_end_the_call_or_claim_sync(setup, monkeypatch):
    client, _ = setup
    _, grant = opened(client)
    monkeypatch.setattr(api.watch_memory, "_level", lambda *args: (_ for _ in ()).throw(OSError()))
    refused(call(grant, "check"))
    assert call(grant, "revoke")["status"] == 503
    assert not grant.closed.is_set()
    assert client.post(f"{BASE}/memory-off", json={"memory_scope": SCOPE}).status_code == 503
    reply, _ = opened(client)
    assert reply["tools"] == ["web_search"]


def test_watch_never_returns_provider_diagnostics_or_oversized_facts(setup, monkeypatch, caplog):
    client, _ = setup
    _, grant = opened(client)
    monkeypatch.setattr(api.memory, "memory_context", lambda *a, **kw: {"context": "話" * 8000, "recall": True})
    assert call(grant, "context")["context"] == ""
    monkeypatch.setattr(api.memory, "run_memory_recall", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("SECRET")))
    answer = call(grant, "recall", query="SECRET")
    assert answer["status"] == 503 and "SECRET" not in str(answer) + caplog.text


@pytest.mark.parametrize("notes, expected", [
    ("Trails off…", "Trails off…"),
    ("Likes tea\nTrails off…", "Likes tea\nTrails off…"),
    # Cut at the limit, the second line would read as its opposite.
    ("Likes tea\nEats peanuts" + " " * 7980 + "never", "Likes tea"),
    ("話" * 9000, ""),
])
def test_the_watch_gets_whole_notes_and_keeps_their_own_ellipsis(setup, monkeypatch, notes, expected):
    client, _ = setup
    monkeypatch.setattr(api.memory, "memory_context", MEMORY_CONTEXT)
    monkeypatch.setattr(api.memory, "_hermes_memory_config", lambda: {})
    monkeypatch.setattr(api.memory, "_hermes_builtin_memory", lambda config: notes)
    monkeypatch.setattr(api.memory, "_configured_memory_provider", lambda config: "")
    monkeypatch.setattr(api.memory._memory_providers, "get", lambda *a: None)
    _, grant = opened(client)
    assert call(grant, "context")["context"] == expected
    phone = MEMORY_CONTEXT()["context"]  # the phone's own answer still cuts to its limit
    assert phone == (notes if len(notes) <= 8000 else notes[:7999].rstrip() + "…")


def test_a_renewal_of_a_lost_grant_comes_without_memory_but_with_its_tools(setup):
    client, seen = setup
    _, grant = opened(client)
    wt._watch_grants = wt._WatchGrants()  # the gateway restarted
    reply, renewal = opened(client, carry_jobs_from=grant.grant_id)
    assert reply["tools"] == ["web_search"]
    refused(call(renewal, "context"))
    assert not seen
