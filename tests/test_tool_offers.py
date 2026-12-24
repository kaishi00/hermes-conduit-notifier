"""Tools that only Conduit can act on are offered once a Conduit uses the profile (notifier#1476)."""
import importlib
import sqlite3
import sys
import types

import pytest

from test_turn_surface import plugin

GATED = {"conduit_chat_done": plugin.chat_done_tool, "conduit_page_publish": plugin.page_tool,
         "conduit_page_list": plugin.page_tool, "conduit_page_read": plugin.page_tool,
         "conduit_page_data": plugin.page_tool, "conduit_react": plugin.reactions}


def _registered():
    tools = {}
    ctx = types.SimpleNamespace(register_tool=lambda **tool: tools.update({tool["name"]: tool}))
    for module in {id(module): module for module in GATED.values()}.values():
        module.register(ctx, is_child=lambda _session: False)
    plugin.pulse_asks.register(ctx, is_child=lambda _session: False)
    return tools


@pytest.fixture
def conduit(monkeypatch):
    state = {"paired": False, "device": False}
    monkeypatch.setattr(plugin.client, "load_state", lambda: {"relay": "x"} if state["paired"] else None)
    monkeypatch.setattr(plugin.PresentStore, "used_recently", lambda self: state["device"])
    return state


def test_every_gated_tool_has_a_check(conduit):
    tools = _registered()
    for name in (*GATED, "conduit_pulse_add"):
        assert callable(tools[name].get("check_fn")), name


@pytest.mark.parametrize("paired, device, offered", [(False, False, False), (True, False, True),
                                                     (False, True, True), (True, True, True)])
def test_conduit_tools_follow_the_pairing_or_a_desktop_that_exchanged(conduit, paired, device, offered):
    conduit.update(paired=paired, device=device)
    tools = _registered()
    for name in GATED:
        assert tools[name]["check_fn"]() is offered, name


def test_a_desktop_that_exchanged_on_an_unpaired_profile_gets_the_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # Another file's stand-in for Hermes may still be loaded, naming its own home.
    monkeypatch.setitem(sys.modules, "hermes_constants", types.SimpleNamespace(get_hermes_home=lambda: tmp_path))
    monkeypatch.setattr(plugin.client, "load_state", lambda: None)
    assert plugin.conduit_here.available() is False
    plugin.PresentStore(tmp_path).exchange({"installation_id": "desktop-install-1", "device": "Conduit for desktop",
                                            "features": ["chat-cards"]})
    assert plugin.conduit_here.available() is True
    tools = _registered()
    assert all(tools[name]["check_fn"]() for name in GATED)


def test_a_store_that_cant_be_read_offers_nothing(monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("gone")

    monkeypatch.setattr(plugin.client, "load_state", broken)
    monkeypatch.setattr(plugin.PresentStore, "used_recently", broken)
    assert plugin.conduit_here.available() is False


def test_pulse_add_is_offered_only_while_pulse_is_on(monkeypatch, tmp_path):
    pulse_store = importlib.import_module(plugin.pulse_asks.__package__ + ".pulse_store")
    monkeypatch.setattr(plugin.pulse_asks, "pulse_home", lambda *_args: (tmp_path, None))
    check = _registered()["conduit_pulse_add"]["check_fn"]
    db = tmp_path / pulse_store.DB_NAME
    assert check() is False and not db.exists(), "a host that never turned Pulse on keeps no store"
    store = plugin.pulse.open_store(tmp_path)
    assert check() is False
    store.set("enabled", True)
    assert check() is True
    store.set("enabled", False)
    assert check() is False
    store.set("enabled", True)
    monkeypatch.setattr(pulse_store, "enabled_read_only", lambda *_a, **_k: (_ for _ in ()).throw(OSError("busy")))
    assert check() is True, "a read that fails isn't taken for off: the tool's answer says what happened"


def test_a_pulse_store_that_isnt_a_database_is_off(tmp_path):
    pulse_store = importlib.import_module(plugin.pulse_asks.__package__ + ".pulse_store")
    db = tmp_path / pulse_store.DB_NAME
    db.write_bytes(b"")
    assert pulse_store.enabled_read_only(db) is False, "empty: never set up"
    db.write_bytes(b"not a database at all, just some bytes" * 4)
    assert pulse_store.enabled_read_only(db) is False, "cut short or overwritten: reading again won't say on"
    db.unlink()
    sqlite3.connect(db).execute("CREATE TABLE other (x)").connection.commit()
    assert pulse_store.enabled_read_only(db) is False, "no settings table: Pulse's default"


def test_work_tools_need_conduit_or_work_under_way(conduit, monkeypatch):
    work = plugin.work_tool
    monkeypatch.setattr(work, "available", lambda: True)
    monkeypatch.setattr(work, "has_registry", lambda: False)
    assert work.offered() is False
    conduit["device"] = True
    assert work.offered() is True
    conduit["device"] = False
    monkeypatch.setattr(work, "has_registry", lambda: True)
    assert work.offered() is True
    monkeypatch.setattr(work, "available", lambda: False)
    assert work.offered() is False
