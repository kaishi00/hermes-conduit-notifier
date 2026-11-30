"""bot_chat_desktop: a Bot Chat the gateway carried over as a terminal chat opens as a desktop chat."""
import dataclasses
import importlib.util
import json
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("conduit_push_test_bot_chat_desktop", ROOT / "bot_chat_desktop.py")
desktop = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(desktop)


@dataclasses.dataclass(frozen=True)
class Policy:
    """The fields of Hermes' LocalSessionPolicy the wrapper reads."""
    source: str = "tui"
    platform: str = "tui"
    request_json: str = '{"follow_profile_config": true, "source": "tui"}'
    ignore_user_config: bool = False
    editor_mcp_json: object = None
    toolsets: tuple = ("file", "project", "terminal")


def test_a_bot_chats_terminal_policy_becomes_a_desktop_chats():
    carried = Policy()
    now = desktop.as_desktop(carried, "desktop", lambda: True)
    assert (now.source, now.platform) == ("gui", "desktop")
    # Hermes derives the tools from the label and commits them itself; its record of the launch stays.
    assert now.toolsets == carried.toolsets and now.request_json == carried.request_json
    assert (carried.source, carried.platform) == ("tui", "tui")


def test_a_terminal_chat_that_is_not_the_bot_chat_stays_one():
    carried = Policy()
    assert desktop.as_desktop(carried, "desktop", lambda: False) is carried


@pytest.mark.parametrize("policy", [
    Policy(source="gui", platform="desktop"),  # already a desktop chat
    Policy(source="cli", platform="cli"),
    Policy(source="tui", platform="desktop"),  # not a pair the plugin knows
    Policy(request_json='{"toolsets": ["file"], "source": "tui"}'),  # tools picked at launch are kept as picked
    Policy(request_json="[]"),
    Policy(ignore_user_config=True),
    Policy(editor_mcp_json="{}"),
])
def test_other_policies_are_left_alone_without_asking_whose_chat_it_is(policy):
    def asked():
        raise AssertionError("looked up the chat")

    assert desktop.as_desktop(policy, "desktop", asked) is policy


class _Row:
    def __init__(self, session_id, title):
        self.session_id, self.title = session_id, title


class _Store:
    """Hermes' authority store, as far as the Bot Chat rule reads it."""

    def __init__(self, rows, conversation=()):
        self.rows = {row.session_id: row for row in rows}
        self.sessions, self.bindings = self, self
        self.conversation = list(conversation)

    def get(self, session_id):
        return self.rows.get(session_id)

    def get_by_title(self, title):
        return next((row for row in self.rows.values() if row.title == title), None)

    def conversation_ids(self, session_id):
        return self.conversation


@pytest.fixture
def hermes(monkeypatch):
    """Hermes' modules the wrapper reaches: the Bot Chat follow, its row rule and the surface table."""
    migration = types.ModuleType("gateway.session_local_migration")
    migration.store = _Store([_Row("bot", "Bot Chat"), _Row("other", "Notes")])
    migration.authority_persistence = lambda authority: migration.store
    migration.bot_chat_row = lambda row: row is not None and row.title == "Bot Chat"
    migration.seen = []

    def follow_bot_chat(authority, session_id, policy, live, picked=()):
        migration.seen.append((session_id, live, picked))
        return policy

    migration.follow_bot_chat = follow_bot_chat
    migration.own = follow_bot_chat
    policy = types.ModuleType("gateway.session_policy")
    policy.SURFACES = {"cli": "cli", "tui": "tui", "gui": "desktop"}
    gateway = types.ModuleType("gateway")
    gateway.session_local_migration, gateway.session_policy = migration, policy
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.session_local_migration", migration)
    monkeypatch.setitem(sys.modules, "gateway.session_policy", policy)
    monkeypatch.delitem(sys.modules, desktop._SHARED, raising=False)
    yield migration
    desktop.uninstall()


def test_hermes_follow_is_wrapped_once_and_put_back(hermes):
    assert desktop.install() is True
    wrapper = hermes.follow_bot_chat
    assert wrapper is not hermes.own and wrapper.__wrapped__ is hermes.own
    assert desktop.install() is True and hermes.follow_bot_chat is wrapper
    desktop.uninstall()
    assert hermes.follow_bot_chat is hermes.own


def test_the_bot_chat_opens_as_a_desktop_chat_and_another_chat_as_it_was(hermes):
    desktop.install()
    carried = Policy()
    now = hermes.follow_bot_chat("authority", "bot", carried, {"model": {}}, ("model",))
    assert (now.source, now.platform) == ("gui", "desktop")
    # Hermes' own follow ran first, with what it was given.
    assert hermes.seen == [("bot", {"model": {}}, ("model",))]
    assert hermes.follow_bot_chat("authority", "other", carried, {}) is carried


def test_a_later_segment_of_the_bot_chats_conversation_counts_as_the_bot_chat(hermes):
    # Compression moves the title on to the conversation's newest segment (Hermes' follow_bot_chat).
    hermes.store = _Store([_Row("first", "Bot Chat #1"), _Row("newest", "Bot Chat")], conversation=["first", "newest"])
    desktop.install()
    assert hermes.follow_bot_chat("authority", "first", Policy(), {}).source == "gui"
    hermes.store.conversation = ["first"]
    assert hermes.follow_bot_chat("authority", "first", Policy(), {}).source == "tui"


def test_a_store_that_cannot_be_read_opens_the_chat_as_hermes_had_it(hermes):
    def broken(authority):
        raise RuntimeError("store")

    hermes.authority_persistence = broken
    desktop.install()
    carried = Policy()
    assert hermes.follow_bot_chat("authority", "bot", carried, {}) is carried


def _another_load():
    """A second load of the plugin's module: its own state, the same Hermes module."""
    spec = importlib.util.spec_from_file_location("conduit_push_test_bot_chat_desktop_again", ROOT / "bot_chat_desktop.py")
    again = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(again)
    return again


def test_a_later_load_wraps_hermes_own_and_hands_back_to_the_earlier_one(hermes):
    # A gateway serving several profiles loads the plugin once for each.
    desktop.install()
    first = hermes.follow_bot_chat
    again = _another_load()
    assert again.install() is True
    assert hermes.follow_bot_chat is not first and hermes.follow_bot_chat.__wrapped__ is hermes.own
    # The later load goes (its profile turned the plugin off): the earlier one's wrapper is on duty again.
    again.uninstall()
    assert hermes.follow_bot_chat is first
    assert hermes.follow_bot_chat("authority", "bot", Policy(), {}).source == "gui"
    desktop.uninstall()
    assert hermes.follow_bot_chat is hermes.own


def test_an_earlier_load_that_goes_first_leaves_the_later_one_on_duty(hermes):
    desktop.install()
    again = _another_load()
    again.install()
    later = hermes.follow_bot_chat
    desktop.uninstall()
    assert hermes.follow_bot_chat is later
    # And it isn't handed back to once the later load goes too.
    again.uninstall()
    assert hermes.follow_bot_chat is hermes.own


def test_a_wrapper_around_a_function_hermes_replaced_isnt_handed_back(hermes):
    # notifier#1175: Hermes replaced its follow in place while the earlier load's wrapper stayed listed.
    desktop.install()
    replaced = lambda *args, **kwargs: args[2]
    hermes.follow_bot_chat = replaced
    again = _another_load()
    again.install()
    assert hermes.follow_bot_chat.__wrapped__ is replaced
    again.uninstall()
    assert hermes.follow_bot_chat is replaced, "not the earlier wrapper, which calls the old function"
    desktop.uninstall()


def test_two_loads_on_first_use_share_one_list(hermes, monkeypatch):
    # notifier#1175: the holder goes up with its lock and list already on it.
    monkeypatch.delitem(sys.modules, desktop._SHARED, raising=False)
    first = desktop._on_duty()
    assert _another_load()._on_duty()[1] is first[1] and first[0] is desktop._on_duty()[0]


def test_a_hermes_that_follows_a_bot_chat_another_way_is_left_alone(hermes, caplog):
    del hermes.follow_bot_chat
    assert desktop.install() is False
    assert "keeps no desktop tools" in caplog.text


def test_a_hermes_before_the_gateway_owned_sessions_has_nothing_to_wrap(monkeypatch):
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.delitem(sys.modules, "gateway.session_local_migration", raising=False)
    assert desktop.install() is False
