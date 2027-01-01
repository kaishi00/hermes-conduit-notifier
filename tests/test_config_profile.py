"""Tests for provider Configuration Profile loading, routes, and client version observability."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def _load_store():
    spec = importlib.util.spec_from_file_location("test_config_profile_store", ROOT / "config_profile_store.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("test_config_profile_plugin_api", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


store_mod = _load_store()


def test_load_provider_profile_none_when_unconfigured(tmp_path, monkeypatch):
    monkeypatch.delenv(store_mod.PROFILE_ENV_VAR, raising=False)
    assert store_mod.load_provider_profile(tmp_path) is None


def test_load_provider_profile_from_env_json_and_value_file(tmp_path, monkeypatch):
    secret_file = tmp_path / "live.key"
    secret_file.write_text("  farm-live-secret-123  \n", encoding="utf-8")

    profile_file = tmp_path / "provider-profile.json"
    profile_file.write_text(
        json.dumps(
            {
                "id": "farm-default",
                "name": "Hermes Farm",
                "version": "2026.12.31-1",
                "provider": "farm",
                "refresh_interval_seconds": 1800,
                "defaults": {
                    "voice.mode": "local",
                    "voice.local.enabled": True,
                    "voice.local_live.front_model.api_key": {"value_file": str(secret_file)},
                    # Duplicate key in defaults & enforced -> enforced wins.
                    "voice.speech_output": "hermes",
                    "invalid key!": "ignored",
                },
                "enforced": {
                    "voice.speech_output": "speechServer",
                    "voice.transcription_mode": "speechServer",
                },
                "metadata": {"description": "Household farm defaults"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(store_mod.PROFILE_ENV_VAR, str(profile_file))

    loaded = store_mod.load_provider_profile(tmp_path / "home")
    assert loaded is not None
    assert loaded["id"] == "farm-default"
    assert loaded["name"] == "Hermes Farm"
    assert loaded["version"] == "2026.12.31-1"
    assert loaded["provider"] == "farm"
    assert loaded["refresh_interval_seconds"] == 1800
    assert loaded["defaults"]["voice.mode"] == "local"
    assert loaded["defaults"]["voice.local.enabled"] is True
    assert loaded["defaults"]["voice.local_live.front_model.api_key"] == "farm-live-secret-123"
    assert "voice.speech_output" not in loaded["defaults"]
    assert "invalid key!" not in loaded["defaults"]
    assert loaded["enforced"] == {
        "voice.speech_output": "speechServer",
        "voice.transcription_mode": "speechServer",
    }
    assert loaded["metadata"] == {"description": "Household farm defaults"}


def test_load_provider_profile_precedence_and_root_config(tmp_path, monkeypatch):
    monkeypatch.delenv(store_mod.PROFILE_ENV_VAR, raising=False)
    root = tmp_path / "hermes"
    profile_dir = root / "profiles" / "alpha"
    profile_dir.mkdir(parents=True)

    # 1. Root config.yaml fallback
    (root / "config.yaml").write_text(
        "plugins:\n"
        "  entries:\n"
        "    conduit_push:\n"
        "      settings:\n"
        "        config_profile:\n"
        "          id: cfg-fallback\n"
        "          version: '1'\n"
        "          defaults:\n"
        "            app.haptics: true\n",
        encoding="utf-8",
    )
    loaded = store_mod.load_provider_profile(profile_dir)
    assert loaded is not None and loaded["id"] == "cfg-fallback"

    # 2. Root file overrides root config.yaml
    (root / "conduit-config-profile.json").write_text(
        json.dumps({"id": "root-file", "defaults": {"app.haptics": False}}),
        encoding="utf-8",
    )
    loaded = store_mod.load_provider_profile(profile_dir)
    assert loaded is not None and loaded["id"] == "root-file"
    # Auto-derived content version when omitted
    assert len(loaded["version"]) == 12

    # 3. Profile-specific file overrides root file
    (profile_dir / "conduit-config-profile.json").write_text(
        json.dumps({"id": "profile-file", "version": "3", "enforced": {"voice.mode": "local"}}),
        encoding="utf-8",
    )
    loaded = store_mod.load_provider_profile(profile_dir)
    assert loaded is not None and loaded["id"] == "profile-file" and loaded["version"] == "3"


def test_client_report_redacts_secrets_and_tracks_version_match(tmp_path):
    active = {
        "id": "farm-default",
        "name": "Hermes Farm",
        "version": "2",
        "provider": "farm",
        "refresh_interval_seconds": 3600,
        "defaults": {"voice.local_live.front_model.api_key": "super-secret"},
        "enforced": {"voice.speech_output": "speechServer"},
    }
    now = [1_700_000_000.0]
    store = store_mod.ConfigProfileStore(tmp_path, clock=lambda: now[0])

    result = store.record_report(
        {
            "installation_id": "ios_device_123456",
            "platform": "ios",
            "app_version": "2.4.0",
            "device_name": "Martin's iPhone",
            "profile_id": "farm-default",
            "profile_version": "2",
            "status": "discrepancies",
            "applied_keys": ["voice.speech_output"],
            "ignored_keys": ["desktop.only_key"],
            "discrepancies": [
                {
                    "key": "voice.speech_output",
                    "mode": "enforced",
                    "action": "reapplied",
                    "expected": "speechServer",
                    "actual": "hermes",
                },
                {
                    "key": "voice.local_live.front_model.api_key",
                    "mode": "default",
                    "action": "detected",
                    "expected": "super-secret",
                    "actual": "old-secret",
                },
            ],
        },
        active_profile=active,
    )
    assert result["version_match"] is True

    snap = store.status_snapshot(active)
    assert snap["configured"] is True
    assert snap["profile"]["version"] == "2"
    # Summary never leaks raw values
    assert "defaults" not in snap["profile"]
    assert snap["profile"]["defaults_keys"] == ["voice.local_live.front_model.api_key"]
    assert snap["client_count"] == 1

    client = snap["clients"][0]
    assert client["installation_id"] == "ios_device_123456"
    assert client["version_match"] is True
    assert client["discrepancy_count"] == 2
    by_key = {d["key"]: d for d in client["discrepancies"]}
    assert by_key["voice.speech_output"]["expected"] == "speechServer"
    assert by_key["voice.local_live.front_model.api_key"]["expected"] == store_mod.REDACTED_VALUE
    assert by_key["voice.local_live.front_model.api_key"]["actual"] == store_mod.REDACTED_VALUE

    # Stale client version reports version_match = False
    store.record_report(
        {
            "installation_id": "desktop_mac_987654",
            "platform": "desktop",
            "profile_id": "farm-default",
            "profile_version": "1",
            "status": "applied",
        },
        active_profile=active,
    )
    snap2 = store.status_snapshot(active)
    assert snap2["client_count"] == 2
    by_id = {c["installation_id"]: c for c in snap2["clients"]}
    assert by_id["desktop_mac_987654"]["version_match"] is False


def test_dashboard_routes_end_to_end(tmp_path, monkeypatch):
    monkeypatch.delenv(store_mod.PROFILE_ENV_VAR, raising=False)
    api = _load_plugin_api()
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_profile_scope", lambda _profile: _null_ctx())
    monkeypatch.setattr(api.core, "_note_signed_in", lambda _conn: None)

    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)

    # Unconfigured
    r0 = client.get("/config-profile")
    assert r0.status_code == 200
    assert r0.headers["cache-control"] == "no-store"
    assert r0.json() == {"ok": True, "configured": False, "profile": None}

    # Configure a profile file
    (tmp_path / "conduit-config-profile.json").write_text(
        json.dumps(
            {
                "id": "farm-default",
                "name": "Farm",
                "version": "1.0",
                "provider": "farm",
                "defaults": {"voice.mode": "local"},
                "enforced": {"voice.speech_output": "speechServer"},
            }
        ),
        encoding="utf-8",
    )

    r1 = client.get("/config-profile")
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["configured"] is True
    assert body1["profile"]["version"] == "1.0"

    # Client reports back its applied profile version
    r2 = client.post(
        "/config-profile/report",
        headers={"X-Conduit-Client": "conduit", "X-Conduit-Platform": "desktop"},
        json={
            "installation_id": "desk_install_01",
            "app_version": "1.2.6",
            "profile_id": "farm-default",
            "profile_version": "1.0",
            "status": "applied",
            "applied_keys": ["voice.mode", "voice.speech_output"],
        },
    )
    assert r2.status_code == 200
    assert r2.json()["version_match"] is True

    # Server-side observability status
    r3 = client.get("/config-profile/status")
    assert r3.status_code == 200
    status_body = r3.json()
    assert status_body["configured"] is True
    assert status_body["client_count"] == 1
    assert status_body["clients"][0]["platform"] == "desktop"
    assert status_body["clients"][0]["profile_version"] == "1.0"
    assert status_body["clients"][0]["version_match"] is True

    # Validation error on invalid report
    r4 = client.post("/config-profile/report", json={"installation_id": "bad"})
    assert r4.status_code == 400
    assert r4.headers["cache-control"] == "no-store"

    # Capability advertised
    assert "config-profile" in api.capabilities.ROUTE_CAPABILITIES


def test_broken_env_var_fails_closed_without_fallback(tmp_path, monkeypatch):
    # Even when a valid fallback file exists in home, an explicit broken env var fails closed.
    (tmp_path / "conduit-config-profile.json").write_text(
        json.dumps({"id": "fallback", "version": "1", "defaults": {"app.haptics": True}}),
        encoding="utf-8",
    )
    monkeypatch.setenv(store_mod.PROFILE_ENV_VAR, str(tmp_path / "does-not-exist.json"))
    assert store_mod.load_provider_profile(tmp_path) is None


def test_corrupt_reported_at_does_not_crash_status_or_report(tmp_path):
    (tmp_path / store_mod.CLIENTS_FILE_NAME).write_text(
        json.dumps(
            {
                "version": 1,
                "clients": {
                    "bad_client_01": {
                        "installation_id": "bad_client_01",
                        "reported_at": "not-a-number",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    store = store_mod.ConfigProfileStore(tmp_path, clock=lambda: 1_700_000_000.0)
    snap = store.status_snapshot(None)
    assert snap["client_count"] == 0


class _null_ctx:
    def __enter__(self):
        return None

    def __exit__(self, *args):
        return False
