"""Pulse tests never reach the user's own Pulse database (notifier #1326).

Pytest's tmp_path sits inside the Hermes home when --basetemp or TMPDIR is under it, and Hermes' root rule then
maps any home in tmp_path to the native ~/.hermes. These tests make that so on purpose, with a stand-in native
home, whatever the machine's tmp dir is."""

import os
import pathlib
import sys

import pytest

from test_pulse import _load, ROOT
from test_pulse_asks import asked_item, asks
from test_pulse_followup import live  # noqa: F401 — the fixture

room_identity = _load("conduit_push.room_identity", ROOT / "room_identity.py")


@pytest.fixture
def native(tmp_path_factory, monkeypatch):
    """A stand-in native home, with Hermes' rule for it: any home inside it has it as its root."""
    home = tmp_path_factory.mktemp("native-user") / ".hermes"
    home.mkdir()

    def root_of(*, home=None):
        path = pathlib.Path(home if home is not None else os.environ["HERMES_HOME"])
        try:
            path.resolve().relative_to(native_home.resolve())
        except ValueError:
            return path.parent.parent if path.parent.name == "profiles" else path
        return native_home

    native_home = home
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_default_hermes_root", root_of, raising=False)
    return home


@pytest.fixture
def tmp_path(native):  # depending on `native` is deliberate: it arms the trap before `live` patches get_default_hermes_root
    """The test's tmp dir, inside the native home, as with --basetemp=~/.hermes/cache/scratch."""
    path = native / "cache" / "scratch" / "test"
    path.mkdir(parents=True)
    return path


def test_the_stand_in_native_home_does_catch_a_home_inside_it(native, tmp_path):
    assert room_identity.root_home(tmp_path) == native


def test_an_ask_lands_in_the_tests_own_store_not_the_native_homes(live, native):
    item_id = asked_item(live)
    assert live.store.item(item_id)["chat_id"] == "work"
    assert not (native / "conduit-pulse.db").exists()
    assert asks.pulse_home(live.home) == (live.home, "")
