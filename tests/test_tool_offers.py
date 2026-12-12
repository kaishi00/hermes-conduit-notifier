"""Tools that only Conduit can act on are offered once a Conduit uses the profile (notifier#1476)."""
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
    monkeypatch.setattr(plugin.PresentStore, "has_device", lambda self: state["device"])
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


def test_a_store_that_cant_be_read_offers_nothing(monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("gone")

    monkeypatch.setattr(plugin.client, "load_state", broken)
    monkeypatch.setattr(plugin.PresentStore, "has_device", broken)
    assert plugin.conduit_here.available() is False


def test_pulse_add_is_offered_only_while_pulse_is_on(monkeypatch):
    store = {"enabled": False}
    monkeypatch.setattr(plugin.pulse, "open_store", lambda _root: types.SimpleNamespace(get=store.get))
    check = _registered()["conduit_pulse_add"]["check_fn"]
    assert check() is False
    store["enabled"] = True
    assert check() is True
    monkeypatch.setattr(plugin.pulse, "open_store", lambda _root: (_ for _ in ()).throw(OSError("gone")))
    assert check() is False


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
