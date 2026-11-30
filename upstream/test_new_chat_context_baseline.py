"""A new chat's context before its first message: the plugin's
/context/baseline runs Hermes' `prompt-size --json` for the profile named
and reads the window Hermes resolves for its model.

Named to sort after the modules that start a dashboard of their own: Hermes
0.23.4 refuses a second dashboard while the shared one here is running."""

from __future__ import annotations

import yaml


def test_the_baseline_is_measured_in_the_profile_named(dashboard):
    config_path = dashboard.home / "profiles" / "second" / "config.yaml"
    config = yaml.safe_load(config_path.read_text()) or {}
    config["model"] = {**(config.get("model") or {}), "default": "baseline-test-model", "context_length": 123456}
    config_path.write_text(yaml.safe_dump(config))

    status, body = dashboard.request("GET", "context/baseline", profile="second")
    assert status == 200, body
    # The profile's own model and its configured window, not the launch profile's.
    assert body["model"] == "baseline-test-model" and body["context_max"] == 123456, body
    tokens = {c["id"]: c["tokens"] for c in body["categories"]}
    # A fresh profile still has a system prompt and Hermes' default tools.
    assert tokens["system_prompt"] > 0 and tokens.get("tool_definitions", 0) > 0, body
    assert body["context_used"] == sum(tokens.values()) and 0 < body["context_percent"] <= 100, body


def test_a_picked_model_gets_its_own_window(dashboard):
    status, body = dashboard.request("GET", "context/baseline", profile="second", model="gpt-4o")
    assert status == 200, body
    assert body["model"] == "gpt-4o" and body["context_max"] > 0 and body["context_max"] != 123456, body
