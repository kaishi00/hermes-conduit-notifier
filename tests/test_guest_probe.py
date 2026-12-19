"""`hermes conduit-push guests probe`: a throwaway guest's turns through the real mailbox (guest access, stage 1)."""
import argparse
import json
import pathlib
import secrets
import sys
import time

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
        # Each envelope's mailbox leg, timed by its n: no longer than the whole turn.
        assert 0 <= row["deliver_p50_s"] <= row["deliver_p95_s"] <= row["total_s"]
        assert type(row["multi_envelope_fetches"]) is int and row["multi_envelope_fetches"] >= 0
        # The guest saw the first token after the host made it.
        assert row["first_token_guest_s"] >= row["send_to_lane_s"] + row["first_token_host_s"]
        assert row["chars"] == len(REPLY) and row["stream_matches_done"] is True
        assert row["failed"] is None
    assert set(report["median"]) == set(probe_module.TIMINGS)
    assert report["median"]["batches"] >= 1
    # Each turn: the guest's send, the lane's batches and its done.
    # The mailbox limits each sender on its own: the lane's batches and done, the guest's sends.
    assert report["lane_sends_per_min_peak"] == sum(row["batches"] + 1 for row in report["turns"])
    assert report["guest_sends_per_min_peak"] == len(report["turns"])
    assert report["mailbox_sends_per_min_peak"] == report["lane_sends_per_min_peak"]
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


def test_the_guest_acks_once_a_turn_and_reads_on_from_the_cursor(hermes_root, api, monkeypatch):
    _script_turns(api, 2)
    lane_inbox = lane_module.GuestLane(hermes_root).identity().inbox
    guest_acks, guest_reads = [], []
    ack, fetch = mailbox_module.Mailbox.ack, mailbox_module.Mailbox.fetch

    def noting_ack(self, *args, **kwargs):
        if self.identity.inbox != lane_inbox:
            guest_acks.append(kwargs.get("through"))
        return ack(self, *args, **kwargs)

    def noting_fetch(self, after=0, limit=50, wait=0):
        if self.identity.inbox != lane_inbox:
            guest_reads.append(after)
        return fetch(self, after=after, limit=limit, wait=wait)

    monkeypatch.setattr(mailbox_module.Mailbox, "ack", noting_ack)
    monkeypatch.setattr(mailbox_module.Mailbox, "fetch", noting_fetch)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.1, turns=2)

    assert report["failed"] is None
    assert len(guest_acks) == 2 and guest_acks[0] < guest_acks[1]
    assert guest_reads == sorted(guest_reads) and guest_reads[-1] > 0


def test_a_long_turn_acks_before_its_close(hermes_root, api, monkeypatch):
    # A turn past the mailbox's 500 pending a sender must not wait for its close to ack.
    monkeypatch.setattr(probe_module, "ACK_EVERY", 2)
    _script_turns(api, 1)
    lane_inbox = lane_module.GuestLane(hermes_root).identity().inbox
    guest_acks = []
    ack = mailbox_module.Mailbox.ack

    def noting_ack(self, *args, **kwargs):
        if self.identity.inbox != lane_inbox:
            guest_acks.append(kwargs.get("through"))
        return ack(self, *args, **kwargs)

    monkeypatch.setattr(mailbox_module.Mailbox, "ack", noting_ack)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.05, turns=1)

    [row] = report["turns"]
    assert report["failed"] is None and row["batches"] >= 2
    assert len(guest_acks) >= 2 and guest_acks == sorted(guest_acks)


def test_a_pump_still_sending_after_its_close_arrived_stays_a_timeout(hermes_root, api, monkeypatch):
    # The close is in, but the pump never finishes: its counters aren't final, so the turn says so.
    _script_turns(api, 1)
    joins = []

    def never_joins(self, timeout):
        joins.append(timeout)
        return False

    monkeypatch.setattr(probe_module.guest_stream.StreamPump, "join", never_joins)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.05, turns=1)

    assert probe_module.CLOSE_GRACE_S in joins
    assert report["turns"][0]["failed"] == "pump_timeout" and report["failed"] == "pump_timeout"


def test_the_lane_read_waits_out_a_proxys_bad_gateway(monkeypatch):
    clock = [0.0]
    answers = [mailbox_module.MailboxError("bad_answer", "down", status=502), []]

    class Lane:
        def read_once(self, wait):
            clock[0] += 1
            answer = answers.pop(0) if answers else []
            if isinstance(answer, Exception):
                raise answer
            return answer

    run = probe_module._Run.__new__(probe_module._Run)
    run.lane, run.clock, run.guest_id = Lane(), lambda: clock[0], "guest"
    monkeypatch.setattr(probe_module, "READ_TIMEOUT_S", 5.0)
    monkeypatch.setattr(probe_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    assert run._lane_read("turn-0001") is None  # waited it out to the deadline, didn't raise


def test_a_pump_that_finishes_while_the_guest_reads_isnt_a_timeout(hermes_root, api, monkeypatch):
    _script_turns(api, 1)
    join = probe_module.guest_stream.StreamPump.join
    calls = []

    def late_join(self, timeout):
        calls.append(timeout)
        return False if len(calls) == 1 else join(self, 10)

    monkeypatch.setattr(probe_module.guest_stream.StreamPump, "join", late_join)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.05, turns=1)

    assert report["failed"] is None and report["turns"][0]["stream_matches_done"] is True


def test_a_pump_still_sending_keeps_its_reason_when_nothing_closes(hermes_root, api, monkeypatch):
    _script_turns(api, 1)
    monkeypatch.setattr(probe_module.guest_stream.StreamPump, "join", lambda self, timeout: False)
    monkeypatch.setattr(probe_module._GuestReader, "wait_for_close", lambda self, turn_id, timeout: [])

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.05, turns=1)

    assert report["turns"][0]["failed"] == "pump_timeout"


def test_the_guest_first_token_is_the_first_batch_with_text(hermes_root, api):
    frames = [_frame("run.started", {"run_id": "run_1"}),
              _frame("tool.started", {"message_id": "msg_1", "tool_name": "web_search"}), 0.4,
              _frame("tool.completed", {"message_id": "msg_1", "tool_name": "web_search"}), 0.4]
    for part in REPLY_PARTS:
        frames += [_frame("assistant.delta", {"message_id": "msg_1", "delta": part}), 0.05]
    frames += [_frame("assistant.completed", {"message_id": "msg_1", "content": REPLY}),
               _frame("run.completed", {"usage": {}}), _frame("done", {})]
    api.answers += [{"status": 201, "json": {"session": {"id": "api_probe_1"}}}, frames, {"json": {"ok": True}}]

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.1, turns=1)

    [row] = report["turns"]
    assert row["failed"] is None and row["batches"] >= 3
    # Not the tool batches' arrival, which came 0.8 s before any text.
    assert row["first_token_guest_s"] >= row["send_to_lane_s"] + row["first_token_host_s"]
    assert row["first_token_host_s"] >= 0.8


def test_a_failed_pump_doesnt_wait_for_a_close(hermes_root, api, monkeypatch):
    _script_turns(api, 1)
    send = lane_module.GuestLane.send

    def refusing_the_close(self, peer, kind, message_id, body):
        if kind != protocol.STREAM:
            raise mailbox_module.MailboxError("forbidden", "refused", status=403)
        return send(self, peer, kind, message_id, body)

    monkeypatch.setattr(lane_module.GuestLane, "send", refusing_the_close)
    monkeypatch.setattr(probe_module, "READ_TIMEOUT_S", 30.0)
    started = time.monotonic()

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.1, turns=1)

    assert time.monotonic() - started < 15
    [row] = report["turns"]
    assert row["failed"] == "send_failed" and report["failed"] == "send_failed"
    # The batches it did send arrived and were timed.
    assert row["batches"] >= 1 and row["deliver_p50_s"] is not None and row["chars"] == len(REPLY)
    assert _lane_senders(hermes_root) == []


def test_the_guests_message_is_sent_again_with_the_same_id_when_refused(hermes_root, api, monkeypatch):
    _script_turns(api, 1)
    send = mailbox_module.send
    keys = []

    def busy_once(*args, **kwargs):
        keys.append(kwargs.get("idempotency_key"))
        if len(keys) == 1:
            raise mailbox_module.MailboxError("rate_limited", "busy", status=429, retry_after=0.1)
        return send(*args, **kwargs)

    monkeypatch.setattr(mailbox_module, "send", busy_once)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.1, turns=1)

    assert report["failed"] is None
    guest_keys = [key for key in keys if key and key.startswith("s.")]
    assert len(guest_keys) == 2 and guest_keys[0] == guest_keys[1]
    assert report["guest_sends_per_min_peak"] == 2  # both attempts count toward the mailbox's rate


def test_a_reader_the_mailbox_refuses_says_so(hermes_root, api, monkeypatch):
    _script_turns(api, 1)
    lane_inbox = lane_module.GuestLane(hermes_root).identity().inbox
    fetch = mailbox_module.Mailbox.fetch

    def refusing_the_guest(self, *args, **kwargs):
        if self.identity.inbox != lane_inbox:
            raise mailbox_module.MailboxError("forbidden", "refused", status=403)
        return fetch(self, *args, **kwargs)

    monkeypatch.setattr(mailbox_module.Mailbox, "fetch", refusing_the_guest)

    report = probe_module.probe(hermes_root, profile="laifu", message=MESSAGE, interval_s=0.1, turns=1)

    assert report["turns"][0]["failed"] == "mailbox_forbidden"


def test_the_lane_read_ends_at_its_deadline(hermes_root, monkeypatch):
    waits = []
    clock = [0.0]

    class Lane:
        def read_once(self, wait):
            waits.append(wait)
            clock[0] += wait
            return []

    run = probe_module._Run.__new__(probe_module._Run)
    run.lane, run.clock, run.guest_id = Lane(), lambda: clock[0], "guest"
    monkeypatch.setattr(probe_module, "READ_TIMEOUT_S", 60.0)

    assert run._lane_read("turn-0001") is None
    assert sum(waits) == 60 and waits[-1] == 10


def test_the_lane_read_rides_out_a_busy_mailbox_within_its_deadline(monkeypatch):
    clock = [0.0]
    slept = []
    calls = []

    class Lane:
        def read_once(self, wait):
            calls.append(wait)
            clock[0] += 1
            raise mailbox_module.MailboxError("rate_limited", "busy", status=429, retry_after=30.0)

    def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    run = probe_module._Run.__new__(probe_module._Run)
    run.lane, run.clock, run.guest_id = Lane(), lambda: clock[0], "guest"
    monkeypatch.setattr(probe_module, "READ_TIMEOUT_S", 60.0)
    monkeypatch.setattr(probe_module.time, "sleep", sleep)

    assert run._lane_read("turn-0001") is None
    assert clock[0] <= 61 and all(seconds <= 59 for seconds in slept)


def test_clock_off_has_a_hint():
    assert "clock" in probe_module._HINTS["mailbox_clock_off"]


def test_the_lane_read_waits_out_a_retryable_bad_answer_but_stops_at_a_permanent_one(tmp_path, monkeypatch):
    clock = [0.0]
    lane = lane_module.GuestLane(tmp_path / "owner")

    class Mailbox:
        url = "http://127.0.0.1:1"
        answers = [mailbox_module.MailboxError("bad_answer", "down", status=503)]

        def fetch(self, after=0, limit=50, wait=0):
            clock[0] += 1
            if self.answers:
                raise self.answers.pop(0)
            return [], 0

    lane._mailbox = Mailbox()
    run = probe_module._Run.__new__(probe_module._Run)
    run.lane, run.clock, run.guest_id = lane, lambda: clock[0], "guest"
    monkeypatch.setattr(probe_module, "READ_TIMEOUT_S", 5.0)
    monkeypatch.setattr(probe_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    assert run._lane_read("turn-0001") is None  # a 503 passed by waiting

    Mailbox.answers = [mailbox_module.MailboxError("bad_answer", "odd", status=500)]
    with pytest.raises(lane_module.GuestLaneError) as refused:
        run._lane_read("turn-0001")
    assert refused.value.code == "mailbox_bad_answer"


def test_the_lane_read_names_a_skewed_clock(monkeypatch):
    class Lane:
        def read_once(self, wait):
            raise mailbox_module.MailboxError("clock_off", "skewed", status=401)

    run = probe_module._Run.__new__(probe_module._Run)
    run.lane, run.clock, run.guest_id = Lane(), lambda: 0.0, "guest"

    with pytest.raises(mailbox_module.MailboxError) as refused:
        run._lane_read("turn-0001")
    assert refused.value.code == "clock_off"


@pytest.mark.parametrize("interval", [float("nan"), float("inf"), float("-inf"), 0, -0.5, True, "0.25", None])
def test_probe_refuses_an_interval_that_isnt_a_positive_finite_number(tmp_path, interval):
    with pytest.raises(ValueError):
        probe_module.probe(tmp_path, profile="laifu", message=MESSAGE, interval_s=interval, turns=1)


@pytest.mark.parametrize("interval", ["nan", "inf", "-inf", "0", "-1", "soon"])
def test_cli_refuses_an_interval_that_isnt_a_positive_finite_number(interval, capsys):
    cli = _load("conduit_push.cli", ROOT / "cli.py")
    parser = argparse.ArgumentParser(prog="hermes conduit-push")
    cli.register_cli(parser)

    with pytest.raises(SystemExit):
        parser.parse_args(["guests", "probe", "--interval", interval])
    assert "--interval" in capsys.readouterr().err
    assert parser.parse_args(["guests", "probe", "--interval", "0.1"]).interval == 0.1


def test_probe_of_a_profile_that_isnt_there(hermes_root, api):
    report = probe_module.probe(hermes_root, profile="nobody", message=MESSAGE)

    assert report["failed"] == "no_profile"
    assert report["guest_sends_per_min_peak"] == report["lane_sends_per_min_peak"] == 0
    assert set(report["median"]) == set(probe_module.TIMINGS)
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
    assert probe_module.DEFAULT_MESSAGE == "Count from one to sixty in words, one per line."


def test_cli_guests_probe_runs_in_the_active_profile(hermes_root, api, monkeypatch, capsys):
    # `hermes conduit-push guests probe --profile laifu`: Hermes takes the --profile and makes laifu active.
    cli = _load("conduit_push.cli", ROOT / "cli.py")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: hermes_root / "profiles" / "laifu")
    monkeypatch.setattr(cli, "_profile_name", lambda: "laifu")
    _script_turns(api, 1)

    code = cli.dispatch(argparse.Namespace(conduit_push_action="guests", guests_action="probe", profile=None,
                                           message=None, interval=0.1, turns=1, json=True))

    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["profile"] == "laifu" and report["failed"] is None


def test_cli_guests_probe_exits_1_when_it_fails(hermes_root, api, monkeypatch, capsys):
    cli = _load("conduit_push.cli", ROOT / "cli.py")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: hermes_root)
    # The default profile has no API server key of its own here.
    code = cli.dispatch(argparse.Namespace(conduit_push_action="guests", guests_action="probe", profile=None,
                                           message=MESSAGE, interval=0.25, turns=3, json=False))

    assert code == 1
    assert "The probe stopped: api_server_off" in capsys.readouterr().out
    assert api.requests == []


def test_the_guests_probe_is_hidden_from_help():
    # Stage 2 shows `guests list|revoke`; the probe stays out of the help.
    cli = _load("conduit_push.cli", ROOT / "cli.py")
    parser = argparse.ArgumentParser(prog="hermes conduit-push")
    cli.register_cli(parser)

    guests = parser._subparsers._group_actions[0].choices["guests"]
    assert "probe" not in guests.format_help() and "guests probe" not in parser.format_help()
    args = parser.parse_args(["guests", "probe", "--profile", "laifu", "--turns", "2", "--json"])
    assert (args.guests_action, args.profile, args.turns, args.json) == ("probe", "laifu", 2, True)
