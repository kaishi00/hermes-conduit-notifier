"""What the apps wait on isn't held up behind a busy thread (thread_turns)."""

import sys
import types

import pytest

from test_history_page import BASE, _client, hermes  # noqa: F401
from test_turn_end_pushes import plugin

PYTHONS_OWN = 0.005


@pytest.fixture(autouse=True)
def interval():
    before = sys.getswitchinterval()
    sys.setswitchinterval(PYTHONS_OWN)
    yield
    sys.setswitchinterval(before)


def test_a_loaded_plugin_shortens_the_wait_for_a_turn():
    plugin.register(types.SimpleNamespace(
        profile_name="default", register_hook=lambda name, fn: None, register_cli_command=lambda **kwargs: None,
        register_tool=lambda **kwargs: None, register_skill=lambda *args, **kwargs: None))
    assert sys.getswitchinterval() == pytest.approx(0.001)


def test_a_request_shortens_it_again_after_hermes_put_its_own_back(hermes):  # noqa: F811
    def read():
        assert _client().post(f"{BASE}/sessions/history-page", json={"session_id": "s1"}).status_code == 200
        return sys.getswitchinterval()

    assert read() == pytest.approx(0.001)
    sys.setswitchinterval(PYTHONS_OWN)  # Hermes' MCP discovery ends, begun before the plugin loaded
    assert read() == pytest.approx(0.001)
    sys.setswitchinterval(0.0005)  # and while one runs it's shorter still
    assert read() == pytest.approx(0.0005)
