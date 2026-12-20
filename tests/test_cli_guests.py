"""`hermes conduit-push guests list|revoke` (guest access, stage 2): the owner's
guests from the command line. A revoke goes through the dashboard's guest loop
when one runs, so its turns stop there; otherwise it runs here."""
import argparse
import json
import sys
import threading
import time

import pytest

from test_guest_loop import ROOT, FakeLane, _load, peer  # noqa: F401 - loads the plugin's guest modules too

cli = _load("conduit_push.cli", ROOT / "cli.py")
handlers = sys.modules["conduit_push.guest_handlers"]
loop_module = sys.modules["conduit_push.guest_loop"]
records_module = sys.modules["conduit_push.guest_records"]
ledger_module = sys.modules["conduit_push.guest_ledger"]


class _Lane(FakeLane):
    def __init__(self):
        super().__init__()
        self.peers = {}
        self.forgotten = []

    def peer(self, peer_id):
        return self.peers.get(peer_id)

    def forget(self, peer_id):
        self.forgotten.append(peer_id)
        self.peers.pop(peer_id, None)


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    for profile in ("laifu", "kumo"):
        (root / "profiles" / profile).mkdir(parents=True)
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: root)
    monkeypatch.setattr(cli, "_guests_root", lambda: root)
    return root


@pytest.fixture
def records(root):
    return records_module.GuestRecords(root, profile_names=lambda: {"laifu", "kumo"})


def add_guest(records, device_id, name):
    invite, secret = records.invite(name, "shared", ("laifu",))
    return records.join(invite.id, secret, records_module.Device(id=device_id, name="Pixel", joined_at=0, last_seen=0))


def _args(action, target="", **more):
    return argparse.Namespace(conduit_push_action="guests", guests_action=action, target=target,
                              json=more.pop("json", False), delete_chats=more.pop("delete_chats", False), **more)


@pytest.fixture
def revokes(monkeypatch):
    """Each revoke: whether it ran in a live loop (the dashboard's) or one made for the work."""
    seen = []
    real = handlers.revoke

    def spy(root, guest_id, *, delete_chats=False, loop=None):
        seen.append({"guest": guest_id, "delete_chats": delete_chats, "loop": loop})
        if loop is None:
            loop = loop_module.GuestLoop(root, home=root, lane=_Lane(), profile_names=lambda: {"laifu", "kumo"})
        return real(root, guest_id, delete_chats=delete_chats, loop=loop)

    monkeypatch.setattr(handlers, "revoke", spy)
    return seen


def test_cli_list_and_revoke_by_name(root, records, revokes, capsys):
    mei = add_guest(records, "dev-a", "Mei")
    add_guest(records, "dev-b", "Ben")

    assert cli.dispatch(_args("list")) == 0
    printed = capsys.readouterr().out
    assert "Mei" in printed and "Ben" in printed and mei.id in printed and "laifu" in printed
    assert "can run commands" not in printed
    records.update(mei.id, commands=True)
    assert cli.dispatch(_args("list")) == 0
    lines = capsys.readouterr().out.splitlines()
    mei_line = lines[[i for i, line in enumerate(lines) if mei.id in line][0] + 1]
    assert mei_line.endswith("; can run commands") and sum("can run commands" in line for line in lines) == 1
    # A guest being revoked can't use it any more, so it isn't shown.
    records.revoke(mei.id)
    assert cli.dispatch(_args("list")) == 0
    assert "can run commands" not in capsys.readouterr().out
    # The revoke below finishes it. Edits must not race a pending revoke.
    with pytest.raises(records_module.GuestRecordError) as refused:
        records.update(mei.id, commands=False)
    assert refused.value.code == "revoked"

    assert cli.dispatch(_args("list", json=True)) == 0
    listed = json.loads(capsys.readouterr().out)
    assert sorted(g["name"] for g in listed["guests"]) == ["Ben", "Mei"] and listed["private_sessions"] == []

    assert cli.dispatch(_args("revoke", "mei")) == 0
    assert "Mei" in capsys.readouterr().out
    assert [g.name for g in records.all()] == ["Ben"]
    # No dashboard ran the guest lane: the revoke ran here.
    assert [r["loop"] for r in revokes] == [None]


def test_cli_revoke_by_id_and_unknown_and_ambiguous_names(root, records, revokes, capsys):
    first = add_guest(records, "dev-a", "Mei")
    add_guest(records, "dev-b", "Mei")

    assert cli.dispatch(_args("revoke", "Mei")) == 2
    assert first.id in capsys.readouterr().out
    assert cli.dispatch(_args("revoke", "Nobody")) == 1
    assert cli.dispatch(_args("revoke", "")) == 2
    assert revokes == []

    assert cli.dispatch(_args("revoke", first.id, delete_chats=True)) == 0
    assert [r["delete_chats"] for r in revokes] == [True]
    assert len(records.all()) == 1


def test_cli_revoke_goes_through_the_dashboards_loop_when_it_runs(root, records, revokes, capsys):
    guest = add_guest(records, "dev-a", "Mei")
    dashboard = loop_module.GuestLoop(root, home=root, lane=_Lane(), profile_names=lambda: {"laifu", "kumo"})
    assert dashboard.lease()  # the dashboard holds the guest lane
    try:
        answer = {}
        cli_thread = threading.Thread(target=lambda: answer.update(
            code=cli.dispatch(_args("revoke", "Mei", delete_chats=True))))
        cli_thread.start()
        deadline = time.monotonic() + 10
        while not loop_module.revoke_asked(root) and time.monotonic() < deadline:
            time.sleep(0.02)
        # Marked revoked before it's handed over: nothing the guest sends after is served.
        assert not records.get(guest.id).active
        assert dashboard.take_requests() == 1
        assert dashboard.wait_idle(10)
        cli_thread.join(10)

        assert answer["code"] == 0
        assert records.all() == []
        assert [(r["loop"], r["delete_chats"]) for r in revokes] == [(dashboard, True)]
        assert "Mei" in capsys.readouterr().out
        assert not loop_module.revoke_asked(root)
    finally:
        dashboard.stop()


def test_cli_revoke_runs_here_when_the_dashboard_stops_before_taking_it(root, records, revokes, monkeypatch, capsys):
    add_guest(records, "dev-a", "Mei")
    dashboard = loop_module.GuestLoop(root, home=root, lane=_Lane(), profile_names=lambda: {"laifu", "kumo"})
    assert dashboard.lease()
    monkeypatch.setattr(cli, "GUEST_REVOKE_WAIT_S", 0.5)
    stopper = threading.Timer(0.2, dashboard.stop)
    stopper.start()
    try:
        assert cli.dispatch(_args("revoke", "Mei")) == 0
    finally:
        stopper.join()
        dashboard.stop()

    assert records.all() == []
    assert [r["loop"] for r in revokes] == [None]
    assert not loop_module.revoke_asked(root)


def test_a_dashboard_revoke_that_fails_says_so(root, records, monkeypatch, capsys):
    guest = add_guest(records, "dev-a", "Mei")
    dashboard = loop_module.GuestLoop(root, home=root, lane=_Lane(), profile_names=lambda: {"laifu", "kumo"})
    assert dashboard.lease()

    def failing(root, guest_id, *, delete_chats=False, loop=None):
        raise records_module.GuestRecordError("unreadable", "boom")

    monkeypatch.setattr(handlers, "revoke", failing)
    try:
        answer = {}
        cli_thread = threading.Thread(target=lambda: answer.update(code=cli.dispatch(_args("revoke", "Mei"))))
        cli_thread.start()
        deadline = time.monotonic() + 10
        while not loop_module.revoke_asked(root) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert dashboard.take_requests() == 1
        assert dashboard.wait_idle(10)
        cli_thread.join(10)
    finally:
        dashboard.stop()

    assert answer["code"] == 1
    out = capsys.readouterr().out
    assert "unreadable" in out
    # Still revoked: nothing they send is served, and the next start finishes it.
    assert not records.get(guest.id).active


def test_the_guests_command_shows_list_and_revoke_and_hides_probe():
    parser = argparse.ArgumentParser(prog="hermes conduit-push")
    cli.register_cli(parser)

    assert "guests" in parser.format_help()
    guests = parser._subparsers._group_actions[0].choices["guests"]
    text = guests.format_help()
    assert "list" in text and "revoke" in text and "probe" not in text and "--interval" not in text
    args = parser.parse_args(["guests", "revoke", "Mei", "--delete-chats"])
    assert (args.guests_action, args.target, args.delete_chats) == ("revoke", "Mei", True)
    args = parser.parse_args(["guests", "probe", "--profile", "laifu", "--turns", "2", "--json"])
    assert (args.guests_action, args.profile, args.turns, args.json) == ("probe", "laifu", 2, True)


def test_cli_on_a_host_with_no_guests_creates_no_ledger_file(root, capsys):
    assert cli.dispatch(_args("list")) == 0
    assert cli.dispatch(_args("list", json=True)) == 0
    assert cli.dispatch(_args("revoke", "Nobody")) == 1
    capsys.readouterr()
    assert not (root / "conduit-guests" / ledger_module.FILE_NAME).exists()


def test_guests_list_shows_notifications_per_device(root, records, revokes, capsys):
    mei = add_guest(records, "dev-a", "Mei")
    records.set_push(mei.id, "dev-a", {"installation_id": "i", "gateway_id": "g", "credential": "secret-cred",
                                       "relay_url": "https://push.milim.dev", "e2e": {"kid": "k" * 32, "secret": "s"}})
    assert cli.dispatch(_args("list")) == 0
    printed = capsys.readouterr().out
    assert "Pixel (notifications on)" in printed and "secret-cred" not in printed
    assert cli.dispatch(_args("list", json=True)) == 0
    raw = capsys.readouterr().out
    assert json.loads(raw)["guests"][0]["devices"][0]["notifications"] is True and "secret-cred" not in raw
