"""`hermes conduit-push guests probe`: a throwaway guest's turns through the real mailbox (guest access, stage 1)."""
import argparse
import json
import pathlib
import secrets
import sys

import pytest

from test_guest_turns import FakeApi, KEY, _frame, _hermes, _load

ROOT = pathlib.Path(__file__).resolve().parents[1]

sealing = _load("conduit_push.sealing", ROOT / "sealing.py")
identity_module = _load("conduit_push.room_identity", ROOT / "room_identity.py")
_load("conduit_push.room_envelope", ROOT / "room_envelope.py")
mailbox_module = _load("conduit_push.room_mailbox", ROOT / "room_mailbox.py")
protocol = _load("conduit_push.guest_protocol", ROOT / "guest_protocol.py")
links_module = _load("conduit_push.room_links", ROOT / "room_links.py")
lane_module = _load("conduit_push.guest_lane", ROOT / "guest_lane.py")
setup = _load("conduit_push.room_setup", ROOT / "room_setup.py")
probe_module = _load("conduit_push.guest_probe", ROOT / "guest_probe.py")

# Made at run time, so a test can look for it in what was printed.
MESSAGE = "Probe question " + secrets.token_hex(8)
# Words no line the probe prints has, so a test can look for each.
REPLY_PARTS = ["Sunny ", "spells ", "midweek. ", "Breezy", " westerlies. ", "Mild nights."]
REPLY = "".join(REPLY_PARTS)


def _turn_frames():
    frames = [_frame("run.started", {"run_id": "run_1"})]
    for part in REPLY_PARTS:
        frames += [_frame("assistant.delta", {"message_id": "msg_1", "delta": part}), 0.05]
    frames += [_frame("assistant.completed", {"message_id": "msg_1", "content": REPLY}),
               _frame("run.completed", {"usage": {"input_tokens": 9, "output_tokens": 14, "total_tokens": 23}}),
               _frame("done", {})]
    return frames


@pytest.fixture
def api():
    fake = FakeApi()
    yield fake
    fake.close()


@pytest.fixture
def hermes_root(tmp_path, api, mailbox_url, monkeypatch):
    root = tmp_path / "hermes"
    (root / "profiles" / "laifu").mkdir(parents=True)
    port = api.server.server_address[1]
    (root / ".env").write_text(f"API_SERVER_PORT={port}\n", encoding="utf-8")
    (root / "profiles" / "laifu" / ".env").write_text(f"API_SERVER_KEY={KEY}\n", encoding="utf-8")
    hermes = _hermes(root)
    monkeypatch.setattr(setup.Hermes, "load", classmethod(lambda cls, **kwargs: hermes))
    monkeypatch.setenv(links_module.ENV_URL, mailbox_url)
    return root


@pytest.fixture
def guest_texts(monkeypatch):
    """The reply as each turn's guest read it."""
    seen = []
    original = probe_module._stream_text

    def spy(arrivals):
        text = original(arrivals)
        seen.append(text)
        return text

    monkeypatch.setattr(probe_module, "_stream_text", spy)
    return seen


def _script_turns(api, count):
    api.answers.append({"status": 201, "json": {"session": {"id": "api_probe_1"}}})
    for _ in range(count):
        api.answers.append(_turn_frames())
    api.answers.append({"json": {"ok": True}})


def _lane_senders(root):
    return lane_module.GuestLane(root).mailbox().senders()


def test_probe_runs_turns_end_to_end_and_reports_timings(hermes_root, api, guest_texts):
    _script_turns(api, 2)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.1, turns=2)

    assert report["failed"] is None
    assert len(report["turns"]) == 2
    for row in report["turns"]:
        for key in probe_module.TIMINGS:
            assert key in row
        for key in ("send_to_lane_s", "first_token_host_s", "first_token_guest_s", "total_s"):
            assert row[key] is not None and row[key] >= 0
        assert row["batches"] >= 1 and row["bytes"] > 0 and row["retries"] == 0
        assert row["chars"] == len(REPLY) and row["stream_matches_done"] is True
        assert row["failed"] is None
    assert set(report["median"]) == set(probe_module.TIMINGS)
    assert report["median"]["batches"] >= 1
    # Each turn: the guest's send, the lane's batches and its done.
    sends = sum(row["batches"] + 2 for row in report["turns"])
    assert report["mailbox_sends_per_min_peak"] == sends
    assert report["mailbox_sends_per_min_limit"] == 600
    assert guest_texts == [REPLY, REPLY]

    # The turns ran in the guest's chat, as the guest, with the message; then the chat went.
    methods = [(request["method"], request["path"]) for request in api.requests]
    assert methods == [("POST", "/p/laifu/api/sessions"),
                       ("POST", "/p/laifu/api/sessions/api_probe_1/chat/stream"),
                       ("POST", "/p/laifu/api/sessions/api_probe_1/chat/stream"),
                       ("DELETE", "/p/laifu/api/sessions/api_probe_1")]
    assert all(request["auth"] == f"Bearer {KEY}" for request in api.requests)
    turn = api.requests[1]["body"]
    assert turn["message"] == MESSAGE and turn["author"]["id"].startswith("guest:probe-")
    guest_id = turn["author"]["id"][len("guest:"):]
    assert len(guest_id) == len("probe-") + 8
    # Cleaned up: the guest is forgotten and its sender gone.
    assert _lane_senders(hermes_root) == []
    assert lane_module._PeerStore(hermes_root).read() == {}


def test_probe_cleans_up_on_failure(hermes_root, api, monkeypatch):
    api.answers.append(401)
    inboxes = []
    register = mailbox_module.Mailbox.register

    def noting(self):
        inboxes.append(self)
        return register(self)

    monkeypatch.setattr(mailbox_module.Mailbox, "register", noting)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, turns=2)

    assert report["failed"] == "api_key_refused"
    assert report["turns"] == []
    assert _lane_senders(hermes_root) == []
    assert lane_module._PeerStore(hermes_root).read() == {}
    guest = next(box for box in inboxes if box.identity.inbox != lane_module.GuestLane(hermes_root).identity().inbox)
    with pytest.raises(mailbox_module.MailboxError) as gone:
        guest.info()
    assert gone.value.code in ("not_found", "unauthorized")


def test_probe_with_the_api_server_off(hermes_root, api):
    api.close()

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, turns=1)

    assert report["failed"] == "api_server_off"
    assert _lane_senders(hermes_root) == []


def test_probe_reports_a_turn_that_fails_mid_stream(hermes_root, api, guest_texts):
    api.answers.append({"status": 201, "json": {"session": {"id": "api_probe_1"}}})
    api.answers.append(_turn_frames()[:5])  # cut off after two deltas
    api.answers.append({"json": {"ok": True}})

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.1, turns=3)

    assert report["failed"] == "stream_lost"
    assert len(report["turns"]) == 1 and report["turns"][0]["failed"] == "stream_lost"
    assert guest_texts == [REPLY_PARTS[0] + REPLY_PARTS[1]]
    assert api.requests[-1]["method"] == "DELETE"
    assert _lane_senders(hermes_root) == []


def test_probe_of_a_profile_that_isnt_there(hermes_root, api):
    report = probe_module.probe(hermes_root, profile="nobody", message=MESSAGE)

    assert report["failed"] == "no_profile"
    assert api.requests == []


def test_probe_prints_no_message_text(hermes_root, api, capsys):
    _script_turns(api, 1)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.1, turns=1)

    printed = capsys.readouterr().out
    assert report["failed"] is None
    assert "Turn 1:" in printed and "Median of 1 turn:" in printed and "600" in printed
    for text in [MESSAGE, KEY, *[part.strip() for part in REPLY_PARTS]]:
        assert text not in printed
        assert text not in json.dumps(report)


def test_cli_guests_probe_prints_json(hermes_root, api, monkeypatch, capsys):
    cli = _load("conduit_push.cli", ROOT / "cli.py")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: hermes_root / "profiles" / "laifu")
    _script_turns(api, 1)

    code = cli.dispatch(argparse.Namespace(conduit_push_action="guests", guests_action="probe", profile="laifu",
                                           message=None, interval=0.1, turns=1, json=True))

    printed = capsys.readouterr().out
    assert code == 0
    report = json.loads(printed)
    assert report["failed"] is None and len(report["turns"]) == 1
    assert api.requests[1]["body"]["message"] == probe_module.DEFAULT_MESSAGE


def test_cli_guests_probe_exits_1_when_it_fails(hermes_root, api, monkeypatch, capsys):
    cli = _load("conduit_push.cli", ROOT / "cli.py")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: hermes_root)
    # The default profile has no API server key of its own here.
    code = cli.dispatch(argparse.Namespace(conduit_push_action="guests", guests_action="probe", profile=None,
                                           message=MESSAGE, interval=0.25, turns=3, json=False))

    assert code == 1
    assert "The probe stopped: api_server_off" in capsys.readouterr().out
    assert api.requests == []


def test_the_guests_command_is_hidden_from_help():
    cli = _load("conduit_push.cli", ROOT / "cli.py")
    parser = argparse.ArgumentParser(prog="hermes conduit-push")
    cli.register_cli(parser)

    assert "guests" not in parser.format_help()
    args = parser.parse_args(["guests", "probe", "--profile", "laifu", "--turns", "2", "--json"])
    assert (args.guests_action, args.profile, args.turns, args.json) == ("probe", "laifu", 2, True)
