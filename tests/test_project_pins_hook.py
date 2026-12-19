"""pre_llm_call tells a chat its project's pinboard (project_pins.note)."""
import os

import pytest

from test_turn_surface import plugin  # noqa: F401


@pytest.fixture(autouse=True)
def _pinboard_key(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("CONDUIT_PINBOARD_KEY", str(tmp_path_factory.mktemp("key") / "pinboard.key"))


def _history(*contexts):
    rows = []
    for context in contexts:
        rows.append({"role": "user", "content": "hi", "api_content": f"hi\n\n{context}"})
        rows.append({"role": "assistant", "content": "ok"})
    return rows + [{"role": "user", "content": "this turn"}]


def test_a_chat_in_the_project_folder_is_told_the_board_then_only_what_changed(tmp_path, monkeypatch):
    folder = tmp_path / "game"
    (folder / "src").mkdir(parents=True)
    board = plugin.project_pins.Pinboard(str(folder))
    board.add({"kind": "note", "title": "This week", "text": "Shadows only."})
    monkeypatch.setattr(plugin.push_place, "_session_row", lambda home, sid: {"cwd": str(folder / "src")})
    monkeypatch.setattr(plugin.project_pins, "find_board",
                        lambda cwd, home=None: os.path.realpath(folder) if cwd.startswith(str(folder)) else None)

    whole = plugin._project_pins_note("s1", _history())
    assert "- This week: Shadows only." in whole
    assert plugin._project_pins_note("s1", _history(whole)) is None
    board.add({"kind": "link", "url": "https://example.com", "title": "Spec"})
    line = plugin._project_pins_note("s1", _history(whole))
    assert line.startswith("Project pinboard changed") and "“Spec”" in line


def test_a_chat_without_a_folder_or_board_is_told_nothing(monkeypatch):
    monkeypatch.setattr(plugin.push_place, "_session_row", lambda home, sid: {})
    assert plugin._project_pins_note("s1", []) is None
    monkeypatch.setattr(plugin.push_place, "_session_row", lambda home, sid: {"cwd": "/nowhere/at/all"})
    assert plugin._project_pins_note("s1", []) is None


def test_a_docker_chat_isnt_told_a_board_above_its_mount(tmp_path, monkeypatch):
    import sys
    import types

    host = tmp_path / "srv"
    (host / "game").mkdir(parents=True)
    plugin.project_pins.Pinboard(str(host)).add({"kind": "note", "text": "above the mount"})
    mounted = host / "game"
    files = types.ModuleType("hermes_cli.web_server_files")

    def agent_fs_path(path, profile_home=None):
        path = str(path)
        return str(mounted) + path[len("/workspace"):] if path.startswith("/workspace") else "/nowhere" + path

    files._agent_fs_path = agent_fs_path
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_files", files)
    monkeypatch.setattr(plugin.push_place, "_session_row", lambda home, sid: {"cwd": "/workspace"})
    monkeypatch.setattr(plugin.project_pins, "find_board", lambda cwd, home=None: os.path.realpath(host))
    assert plugin._project_pins_note("s1", _history()) is None
