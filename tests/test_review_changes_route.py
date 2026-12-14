"""GET /review-changes (dashboard/api/review_changes.py, hermes-conduit-desktop#1757)."""

import importlib.util
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

BASE = "/api/plugins/conduit_push"


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_review_changes", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.review_changes, "_review_changes_limiter", api.core._MintLimiter(120, 60.0))
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_reads_the_reviews_of_the_chats_asked_for(client, tmp_path):
    store = api.core._plugin_package_module("review_changes").ReviewChanges(tmp_path, now=time.time)
    store.record("chat-1", ["Memory updated"], [{"area": "memory", "action": "added", "text": "likes tea"}])
    store.record("chat-2", ["Skill updated"], [{"area": "skill", "action": "changed", "name": "tidy"}])

    response = client.get(f"{BASE}/review-changes", params={"session_id": [" chat-1 ", "x" * 900]})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    reviews = response.json()["reviews"]
    assert [r["summary"] for r in reviews] == ["Memory updated"]
    assert reviews[0]["changes"][0]["text"] == "likes tea"


def test_ids_are_cut_to_length_and_count(client, tmp_path):
    module = api.core._plugin_package_module("review_changes")
    store = module.ReviewChanges(tmp_path, now=time.time)
    store.record("x" * module.MAX_ID_CHARS, ["Memory updated"], [{"area": "memory", "action": "added", "text": "long id"}])
    store.record("chat-9", ["Skill updated"], [{"area": "skill", "action": "changed", "name": "ninth"}])

    long_id = client.get(f"{BASE}/review-changes", params={"session_id": "x" * (module.MAX_ID_CHARS + 50)})
    assert [r["changes"][0]["text"] for r in long_id.json()["reviews"]] == ["long id"]
    # Only the first eight ids are read: the ninth chat's review isn't sent.
    ids = [f"chat-{n}" for n in range(1, 10)]
    assert client.get(f"{BASE}/review-changes", params={"session_id": ids}).json()["reviews"] == []
    assert len(client.get(f"{BASE}/review-changes", params={"session_id": ids[-1:]}).json()["reviews"]) == 1


def test_no_chat_asked_reads_nothing(client):
    response = client.get(f"{BASE}/review-changes")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "reviews": []}


def test_an_install_without_the_store_says_to_update(client, monkeypatch):
    def missing(name):
        raise api.core.TokenError(501, f"This plugin install is missing {name}.py; update the plugin")

    monkeypatch.setattr(api.core, "_plugin_package_module", missing)
    response = client.get(f"{BASE}/review-changes", params={"session_id": "chat-1"})
    assert response.status_code == 501
    assert response.headers["cache-control"] == "no-store"
    assert "update the plugin" in response.json()["detail"]


def test_too_many_reads_are_refused(client, monkeypatch):
    monkeypatch.setattr(api.review_changes, "_review_changes_limiter", api.core._MintLimiter(1, 60.0))
    assert client.get(f"{BASE}/review-changes", params={"session_id": "chat-1"}).status_code == 200
    response = client.get(f"{BASE}/review-changes", params={"session_id": "chat-1"})
    assert response.status_code == 429
    assert response.headers["cache-control"] == "no-store"
