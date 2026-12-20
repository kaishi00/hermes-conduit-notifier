"""The delivery worker: transient relay failures are retried with the same
event id, and a relay 401 is recorded on the pairing for `status`."""

import os
import contextvars
import http.server
import importlib.util
import json
import pathlib
import subprocess
import sys
import threading
import time
import types
import urllib.error

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _private_copy(name, path):
    # A private copy: other test files replace functions on the shared modules.
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client = _private_copy("conduit_push._client_delivery_under_test", ROOT / "client.py")
cli = _private_copy("conduit_push._cli_delivery_under_test", ROOT / "cli.py")
api = _private_copy("conduit_plugin_api_delivery", ROOT / "dashboard" / "plugin_api.py")
e2e = client.e2e

KID = "0123456789abcdef0123456789abcdef"
BARE_403 = "bare 403"
CREDENTIAL = "inst.gw.secret"
SECRET = bytes(range(32))


class _Relay:
    """A local relay that answers /v1/events with the given statuses in turn
    (200 once they run out) and records the event ids it was sent. GET
    /v1/meta answers with ``meta`` in turn, the last one again once they run
    out: a status, or the capabilities it lists (200)."""

    def __init__(self, statuses, meta=None):
        self.statuses = list(statuses)
        self.event_ids = []
        self.delay = 0.0
        self.answer = {"accepted": True}  # what a 2xx says
        self.meta = list(meta or [404])
        self.meta_reads = []
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                # Whether the read came with this pairing's credential (never the header itself).
                relay.meta_reads.append(self.headers.get("Authorization") == f"Bearer {CREDENTIAL}")
                answer_with = relay.meta.pop(0) if len(relay.meta) > 1 else relay.meta[0]
                if isinstance(answer_with, list):
                    status, answer = 200, {"version": "0.21.0", "capabilities": answer_with}
                else:
                    status, answer = answer_with, {"error": "unauthorized" if answer_with == 401 else "nope"}
                data = json.dumps(answer).encode()
                self.send_response(status if self.path == "/v1/meta" else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                relay.event_ids.append(body.get("event_id"))
                time.sleep(relay.delay)
                status = relay.statuses.pop(0) if relay.statuses else 200
                if status == BARE_403:
                    # Something in front of the relay: no JSON error body.
                    status, answer = 403, b""
                else:
                    answer = json.dumps(relay.answer if status < 300 else {"error": "nope"}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def paired(tmp_path, monkeypatch):
    path = tmp_path / "conduit-push.json"
    monkeypatch.setattr(client, "state_path", lambda: path)
    monkeypatch.setattr(cli, "load_state", client.load_state)
    monkeypatch.setattr(api.core, "_pairing_state_path", lambda: path)
    # Retries without the real waits.
    monkeypatch.setattr(client, "RETRY_DELAYS", (0.01, 0.01, 0.01), raising=False)
    client._refusals.clear()
    client._relay_takes.clear()
    relays = []

    def pair(statuses, meta=None, **extra):
        relay = _Relay(statuses, meta)
        relays.append(relay)
        state = {"credential": "inst.gw.secret", "installation_id": "inst", "gateway_id": "gw",
                 "gateway_name": "box", "relay_url": relay.url}
        state.update(extra)
        client.save_state(state)
        return relay

    yield pair
    client._relay_takes.clear()
    for relay in relays:
        relay.close()


def _deliver(event):
    assert client.enqueue(event)
    client._events.join()


def _event():
    return {"event_id": "response:0123456789abcdef", "type": "response.ready", "title": "Hermes", "body": "Done."}


@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
@pytest.mark.parametrize("failures", [[503, 503], [429], [408, 502, 504]])
def test_a_transient_relay_failure_is_sent_again_with_the_same_event_id(paired, failures, encrypted):
    extra = {"e2e": {"kid": KID, "secret": e2e.b64u(SECRET)}} if encrypted else {}
    relay = paired(failures, **extra)

    _deliver(_event())

    assert len(relay.event_ids) == len(failures) + 1
    assert len(set(relay.event_ids)) == 1  # the relay dedupes the repeats


@pytest.mark.parametrize("status", [400, 403, 404, 413])
def test_a_definitive_refusal_is_not_sent_again(paired, status):
    relay = paired([status, status])

    _deliver(_event())

    assert len(relay.event_ids) == 1
    assert "relay_rejected_at" not in client.load_state()


def test_no_connection_is_retried_like_a_relay_failure(paired, monkeypatch):
    relay = paired([])
    real_request = client._request
    failures = [urllib.error.URLError(ConnectionRefusedError(61, "refused")), TimeoutError("timed out")]

    def flaky(url, **kwargs):
        if failures:
            raise failures.pop(0)
        return real_request(url, **kwargs)

    monkeypatch.setattr(client, "_request", flaky)
    _deliver(_event())

    assert len(relay.event_ids) == 1 and not failures


def test_retries_give_up_after_the_budget(paired, monkeypatch):
    relay = paired([503] * 10)
    monkeypatch.setattr(client, "RETRY_DELAYS", (1.0, 2.0, 4.0))
    monkeypatch.setattr(client, "RETRY_BUDGET", 2.5)
    now = [0.0]

    assert client._deliver(_event(), sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
                           clock=lambda: now[0]) is False

    # 1 s and then 2 s would go past 2.5 s: the first send and one retry.
    assert len(relay.event_ids) == 2


def test_the_budget_counts_the_waits_for_an_answer(paired, monkeypatch):
    # A relay that never answers: each send waits out its timeout, so the
    # retries stop near RETRY_BUDGET, not three 15 s timeouts plus the delays.
    paired([])
    monkeypatch.setattr(client, "RETRY_DELAYS", (1.0, 2.0, 4.0))
    now, timeouts = [0.0], []

    def blackholed(event, state, timeout=15.0):
        timeouts.append(timeout)
        now[0] += timeout
        raise TimeoutError("timed out")

    monkeypatch.setattr(client, "_send", blackholed)
    assert client._deliver(_event(), sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
                           clock=lambda: now[0]) is False
    assert timeouts == [15.0, 14.0]
    assert now[0] <= client.RETRY_BUDGET


def test_a_relay_401_is_recorded_for_status_and_keeps_the_pairing(paired, capsys):
    relay = paired([401], redact_content=True, redact_key="k" * 64)

    _deliver(_event())

    assert len(relay.event_ids) == 1  # a 401 is not retried
    state = client.load_state()
    assert state["relay_rejected_at"]
    assert state["credential"] == "inst.gw.secret" and state["redact_key"] == "k" * 64
    assert api.pairing.e2e_status()["relay_rejected"] is True
    assert cli.dispatch(types.SimpleNamespace(conduit_push_action="status")) == 0
    assert "relay refused this pairing's credential" in capsys.readouterr().out

    # The relay knows the gateway again (restored data): the mark goes once
    # the refusal's pause has run out.
    client._refusals[CREDENTIAL]["until"] = 0.0
    _deliver(_event())

    assert "relay_rejected_at" not in client.load_state()
    assert api.pairing.e2e_status()["relay_rejected"] is False
    assert cli.dispatch(types.SimpleNamespace(conduit_push_action="status")) == 0
    assert "relay refused" not in capsys.readouterr().out


def test_a_401_does_not_mark_a_pairing_made_meanwhile(paired, monkeypatch):
    paired([401])
    real_request = client._request

    def re_paired_during_the_send(url, **kwargs):
        # The phone pairs this profile again while the old credential's
        # delivery is on its way and gets refused.
        state = client.load_state()
        client.save_state({**state, "credential": "inst.gw2.new", "gateway_id": "gw2"})
        return real_request(url, **kwargs)

    monkeypatch.setattr(client, "_request", re_paired_during_the_send)
    _deliver(_event())

    state = client.load_state()
    assert state["credential"] == "inst.gw2.new"
    assert "relay_rejected_at" not in state


def test_a_profile_unpaired_between_retries_stops_retrying(paired, monkeypatch):
    relay = paired([503, 503])
    real_request = client._request

    def unpair_after_first(url, **kwargs):
        try:
            return real_request(url, **kwargs)
        finally:
            client.remove_state()

    monkeypatch.setattr(client, "_request", unpair_after_first)
    _deliver(_event())

    assert len(relay.event_ids) == 1


@pytest.mark.parametrize("status", [401, 403, BARE_403])
def test_a_refusal_parks_notifications_until_the_pause_runs_out(paired, status):
    relay = paired([status, status])
    now = [0.0]
    clock = lambda: now[0]

    assert client._deliver(_event(), clock=clock) is False
    # Refused the same way: the next events don't reach the relay at all.
    assert client._deliver(_event(), clock=clock) is False
    now[0] += client.REFUSED_FIRST_S - 1
    assert client._deliver(_event(), clock=clock) is False
    assert len(relay.event_ids) == 1

    # The first event after the pause is the probe; refused again, the pause doubles.
    now[0] += 1
    assert client._deliver(_event(), clock=clock) is False
    assert len(relay.event_ids) == 2
    now[0] += client.REFUSED_FIRST_S
    assert client._deliver(_event(), clock=clock) is False
    assert len(relay.event_ids) == 2

    # Accepted: the pause is over, the next event goes straight out.
    now[0] += client.REFUSED_FIRST_S
    assert client._deliver(_event(), clock=clock) is True
    assert client._deliver(_event(), clock=clock) is True
    assert len(relay.event_ids) == 4


def test_the_refusal_pause_doubles_up_to_its_cap(paired):
    relay = paired([401] * 20)
    now = [0.0]
    pauses = []
    for _ in range(10):
        client._deliver(_event(), clock=lambda: now[0])
        pauses.append(client._refusals[CREDENTIAL]["paused_for"])
        now[0] = client._refusals[CREDENTIAL]["until"]
    assert pauses[:3] == [client.REFUSED_FIRST_S, client.REFUSED_FIRST_S * 2, client.REFUSED_FIRST_S * 4]
    assert max(pauses) == pauses[-1] == client.REFUSED_MAX_S
    assert len(relay.event_ids) == 10


def test_pairing_again_is_not_held_by_the_old_pause(paired):
    relay = paired([401])
    client._deliver(_event(), clock=lambda: 0.0)
    state = client.load_state()
    client.save_state({**state, "credential": "inst.gw2.new", "gateway_id": "gw2"})

    assert client._deliver(_event(), clock=lambda: 1.0) is True
    assert len(relay.event_ids) == 2


def test_a_reload_starts_unpaused(paired):
    relay = paired([401])
    client._deliver(_event(), clock=lambda: 0.0)
    client.stop(timeout=0)
    client.start()

    assert client._deliver(_event(), clock=lambda: 1.0) is True
    assert len(relay.event_ids) == 2


def test_a_bare_403_says_the_host_is_blocked_not_to_pair_again(paired, capsys):
    paired([BARE_403])

    _deliver(_event())

    state = client.load_state()
    assert state["relay_blocked_at"] and "relay_rejected_at" not in state
    assert api.pairing.e2e_status()["relay_blocked"] is True and api.pairing.e2e_status()["relay_rejected"] is False
    assert cli.dispatch(types.SimpleNamespace(conduit_push_action="status")) == 0
    out = capsys.readouterr().out
    assert "empty 403" in out and "Pairing again won't help" in out and "ask whoever runs the relay" in out
    assert "pair again from Conduit" not in out

    client._refusals[CREDENTIAL]["until"] = 0.0
    _deliver(_event())

    assert "relay_blocked_at" not in client.load_state()
    assert api.pairing.e2e_status()["relay_blocked"] is False
    assert cli.dispatch(types.SimpleNamespace(conduit_push_action="status")) == 0
    assert "empty 403" not in capsys.readouterr().out


def test_the_relays_own_403_is_not_a_block(paired):
    paired([403])

    _deliver(_event())

    state = client.load_state()
    assert "relay_blocked_at" not in state and "relay_rejected_at" not in state


def test_the_test_command_names_a_block_in_front_of_the_relay(paired, capsys, monkeypatch):
    paired([BARE_403])
    monkeypatch.setattr(cli, "send_now", client.send_now)

    assert cli.dispatch(types.SimpleNamespace(conduit_push_action="test", corrupt=False)) == 1

    out = capsys.readouterr().out
    assert "in front of the relay" in out and "ask whoever runs the relay" in out


def test_each_pairing_keeps_its_own_pause(paired):
    relay = paired([401, 401, 401])
    first = client.load_state()
    second = {**first, "credential": "inst.gw2.other", "gateway_id": "gw2"}

    # Two profiles in one process are refused in turn: neither evicts the
    # other's pause, and each one's pause doubles on its own.
    client._deliver(_event(), clock=lambda: 0.0)
    client.save_state(second)
    client._deliver(_event(), clock=lambda: 1.0)
    client.save_state(first)
    assert client._deliver(_event(), clock=lambda: 2.0) is False
    assert len(relay.event_ids) == 2
    client._deliver(_event(), clock=lambda: client.REFUSED_FIRST_S)
    assert client._refusals[CREDENTIAL]["paused_for"] == client.REFUSED_FIRST_S * 2
    assert client._refusals["inst.gw2.other"]["paused_for"] == client.REFUSED_FIRST_S

    # An accepted delivery for one ends only its own pause.
    client._clear_refusal("inst.gw2.other")
    assert CREDENTIAL in client._refusals and "inst.gw2.other" not in client._refusals


def test_a_refusal_in_flight_across_a_reload_does_not_pause_it(paired, monkeypatch):
    relay = paired([401])
    real_request = client._request

    def reload_during_the_send(url, **kwargs):
        client.stop(timeout=0)
        client.start()
        return real_request(url, **kwargs)

    monkeypatch.setattr(client, "_request", reload_during_the_send)
    client._deliver(_event(), clock=lambda: 0.0)
    monkeypatch.setattr(client, "_request", real_request)

    assert client._refusals == {}
    assert client._deliver(_event(), clock=lambda: 1.0) is True
    assert len(relay.event_ids) == 2


@pytest.mark.parametrize("body, blocked", [(b"", True), (b"<html>Forbidden</html>", True),
                                            (b'{"error": "forb', False), (b'{"error":"token_proof_required"}', False)])
def test_only_an_empty_or_non_json_403_is_a_block(monkeypatch, body, blocked):
    import io

    def refuse(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(body))

    monkeypatch.setattr(client._opener, "open", refuse)
    with pytest.raises(client.RelayRejected) as caught:
        client.request_json("https://relay.example/v1/events", method="POST", payload={})
    assert caught.value.edge_blocked is blocked


def test_the_test_command_records_what_it_saw(paired, monkeypatch):
    paired([401, 200])
    monkeypatch.setattr(cli, "send_now", client.send_now)

    assert cli.dispatch(types.SimpleNamespace(conduit_push_action="test", corrupt=False)) == 1
    assert client.load_state()["relay_rejected_at"]
    assert cli.dispatch(types.SimpleNamespace(conduit_push_action="test", corrupt=False)) == 0
    assert "relay_rejected_at" not in client.load_state()


def test_a_bom_before_the_relays_json_is_not_a_block():
    assert client.looks_like_json_object(b'\xef\xbb\xbf{"error":"forbidden"}')
    assert api.pairing._looks_like_json_object(b' \xef\xbb\xbf{"error"')
    assert not client.looks_like_json_object(b"") and not api.pairing._looks_like_json_object(b"<html>")


def test_the_newest_kind_of_refusal_replaces_the_other(paired, capsys):
    paired([401, BARE_403, 401])

    client._deliver(_event(), clock=lambda: 0.0)
    assert client.load_state()["relay_rejected_at"]
    client._deliver(_event(), clock=lambda: 10_000.0)
    state = client.load_state()
    assert state["relay_blocked_at"] and "relay_rejected_at" not in state
    assert cli.dispatch(types.SimpleNamespace(conduit_push_action="status")) == 0
    assert "pair again from Conduit" not in capsys.readouterr().out
    client._deliver(_event(), clock=lambda: 20_000.0)
    state = client.load_state()
    assert state["relay_rejected_at"] and "relay_blocked_at" not in state


def test_cli_pair_names_a_block_in_front_of_the_relay(monkeypatch, capsys):
    def blocked(code, relay_url, name):
        raise client.RelayRejected(403, "request_rejected", from_relay=False)

    monkeypatch.setattr(cli, "claim_pairing", blocked)
    args = types.SimpleNamespace(conduit_push_action="pair", code="ABCD", relay_url=client.DEFAULT_RELAY_URL, name="")
    assert cli.dispatch(args) == 1
    assert "support@milim.dev" in capsys.readouterr().out


def test_one_write_swaps_the_refusal_marks(paired):
    paired([])
    state = client.load_state()
    client.save_state({**state, "relay_rejected_at": "2026-10-21T00:00:00Z"})
    client.record_relay_refusal(client.load_state(), client.RelayRejected(403, "", from_relay=False))
    state = client.load_state()
    assert state["relay_blocked_at"] and "relay_rejected_at" not in state


def test_enqueue_reports_a_paused_pairing_as_dropped(paired, monkeypatch):
    relay = paired([401])
    _deliver(_event())

    # The clarify middleware falls back at once instead of polling a decision
    # the relay will never park.
    assert client.enqueue(_event()) is False
    assert len(relay.event_ids) == 1
    client._refusals[CREDENTIAL]["until"] = 0.0
    assert client.enqueue(_event()) is True
    client._events.join()
    assert len(relay.event_ids) == 2


def test_an_accepted_test_ends_the_pause(paired):
    relay = paired([BARE_403])
    _deliver(_event())
    assert client._refusals

    client.send_now(_event())

    assert client._refusals == {}
    assert len(relay.event_ids) == 2


def test_an_edge_block_says_so_in_its_message():
    assert "in front of the Conduit relay" in str(client.RelayRejected(403, "", from_relay=False))
    assert "relay rejected the request: nope (403)" in str(client.RelayRejected(403, "nope"))


def test_a_bare_401_is_not_called_a_refused_credential(paired):
    paired([])
    client.record_relay_refusal(client.load_state(), client.RelayRejected(401, "", from_relay=False))
    state = client.load_state()
    assert "relay_rejected_at" not in state and "relay_blocked_at" not in state


def test_notifications_paused_follows_this_profiles_pairing(paired):
    paired([401])
    assert client.notifications_paused() is False
    _deliver(_event())
    assert client.notifications_paused() is True
    client._refusals[CREDENTIAL]["until"] = 0.0
    assert client.notifications_paused() is False


_EXITING_WORKER = """
import importlib.util, pathlib, sys, types
root, state = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
constants = types.ModuleType("hermes_constants")
constants.get_hermes_home = lambda: state.parent
sys.modules["hermes_constants"] = constants
package = types.ModuleType("conduit_push")
package.__path__ = [str(root)]
sys.modules["conduit_push"] = package
spec = importlib.util.spec_from_file_location("conduit_push.client", root / "client.py")
client = importlib.util.module_from_spec(spec)
sys.modules["conduit_push.client"] = client
spec.loader.exec_module(client)
client.state_path = lambda: state
client.EXIT_DRAIN_S = float(sys.argv[3])
if sys.argv[4] == "enabled-again":
    client.stop()
    client.start()
assert client.enqueue({"event_id": "response:0123456789abcdef", "type": "response.ready",
                       "title": "Hermes", "body": "Done."})
# Exits at once, as a cron job's worker does after its turn (#388).
raise SystemExit(0)
"""


def _exit_right_after_enqueue(paired, tmp_path, delay, drain=3.0, load="loaded"):
    relay = paired([])
    relay.delay = delay
    script = tmp_path / "worker.py"
    script.write_text(_EXITING_WORKER)
    subprocess.run([sys.executable, str(script), str(ROOT), str(tmp_path / "conduit-push.json"), str(drain), load],
                   check=True, timeout=30)
    return relay


@pytest.mark.parametrize("load", ["loaded", "enabled-again"])
def test_a_process_that_exits_right_after_queueing_still_sends_it(paired, tmp_path, load):
    relay = _exit_right_after_enqueue(paired, tmp_path, 0.5, load=load)
    assert relay.event_ids == ["response:0123456789abcdef"]


def test_the_wait_at_exit_is_bounded(paired, tmp_path):
    started = time.monotonic()
    relay = _exit_right_after_enqueue(paired, tmp_path, 4.0, drain=1.0)
    assert time.monotonic() - started < 3.5
    assert len(relay.event_ids) == 1  # it got there; the answer never came back in time


# --- Events a relay from before them refuses (room.invite) -------------------------


def _invite(n=1):
    return {"event_id": f"room-invite:{n:032x}", "type": "room.invite", "title": "Furina invited you to Zoo trip",
            "body": "Choose which of your agents join, or decline.",
            "room": {"link": "link1", "id": "conduit-0123abcd", "name": "Zoo trip", "from": "Furina"}}


@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
def test_a_room_invite_goes_to_a_relay_that_says_it_takes_them(paired, encrypted):
    extra = {"e2e": {"kid": KID, "secret": e2e.b64u(SECRET)}} if encrypted else {}
    relay = paired([], meta=[["decisions", "room-invites"]], **extra)

    _deliver(_invite(1))
    _deliver(_invite(2))

    assert len(relay.event_ids) == 2
    assert relay.meta_reads == [True], "read once, with this pairing's credential, then held"


def test_a_relay_that_doesnt_take_room_invites_isnt_sent_one(paired, caplog):
    relay = paired([], meta=[["decisions", "calls"]])

    with caplog.at_level("INFO"):
        _deliver(_invite())

    assert relay.event_ids == []
    assert "the relay doesn't take it yet" in caplog.text
    _deliver(_event())
    assert relay.event_ids == [_event()["event_id"]], "other events don't ask"
    assert relay.meta_reads == [True]


def test_a_relay_that_refuses_the_read_takes_none_and_nothing_is_paused_or_marked(paired):
    # A relay from before 0.21 answers a gateway's meta read 401.
    relay = paired([], meta=[401])

    _deliver(_invite(1))
    _deliver(_invite(2))

    assert relay.event_ids == []
    assert relay.meta_reads == [True], "a refused read is held as long as an answer"
    state = client.load_state()
    assert "relay_rejected_at" not in state and "relay_blocked_at" not in state
    assert not client.notifications_paused()
    _deliver(_event())
    assert relay.event_ids == [_event()["event_id"]]


@pytest.mark.parametrize("failure", [503, 429])
def test_a_read_that_fails_on_the_way_is_tried_again(paired, failure, caplog):
    relay = paired([], meta=[failure, ["room-invites"]])

    with caplog.at_level("INFO", logger="hermes.plugins.conduit_push"):
        _deliver(_invite())

    assert relay.meta_reads == [True, True]
    assert relay.event_ids == [_invite()["event_id"]]
    # The failed read was a round trip to the relay too: the trace counts it.
    assert "will be retried (try 1)" in caplog.text
    assert "try 2" in [r.getMessage() for r in caplog.records if "Conduit relay took" in r.getMessage()][0]


def _clear(n):
    return {"event_id": f"clear:{n}", "type": "notifications.clear",
            "clear": {"kind": "completion", "session_ids": ["private-chat"]}}


def test_older_relay_skips_clears_once_warns_and_recovers_after_upgrade(paired, caplog):
    relay = paired([], meta=[["room-invites"], ["notifications-clear"]])
    with caplog.at_level("INFO"):
        for n in range(3):
            assert not client._deliver(_clear(n), clock=lambda: 10.0)
    assert relay.event_ids == [] and relay.meta_reads == [True]
    assert caplog.text.count("notifications.clear") == 1
    assert "0.35" in caplog.text and "private-chat" not in caplog.text
    assert not client.notifications_paused()
    _deliver(_event())
    assert relay.event_ids == [_event()["event_id"]]
    assert client._deliver(_clear(4), clock=lambda: 311.0)
    assert relay.meta_reads == [True, True]
    assert relay.event_ids == [_event()["event_id"], "clear:4"]  # no stale replay


def test_clear_capability_is_per_pairing_and_transient_meta_errors_retry(paired):
    old = paired([], meta=[401])
    _deliver(_clear(1))
    new = paired([503, 202], meta=[503, ["notifications-clear"]])
    _deliver(_clear(2))
    assert old.meta_reads == [True] and old.event_ids == []
    assert new.meta_reads == [True, True] and new.event_ids == ["clear:2", "clear:2"]


def test_stale_positive_clear_capability_does_not_spam_or_disable_invites(paired, monkeypatch, caplog):
    relay = paired([], meta=[["room-invites", "notifications-clear"]])
    send = client._send
    refused = []

    def changed(event, state, timeout):
        if event["type"] == "notifications.clear":
            refused.append(event["event_id"])
            raise client.RelayRejected(400, "invalid_event_type")
        return send(event, state, timeout)

    monkeypatch.setattr(client, "_send", changed)
    with caplog.at_level("INFO"):
        _deliver(_clear(1))
        _deliver(_clear(2))
        _deliver(_invite(1))
    assert refused == ["clear:1"] and relay.meta_reads == [True]
    assert relay.event_ids == [_invite(1)["event_id"]]
    assert caplog.text.count("notifications.clear") == 1
    assert "invalid_event_type" in caplog.text
    assert "delivery failed" not in caplog.text


def test_late_ring_meta_read_cannot_restore_rejected_clear_support(paired, monkeypatch, caplog):
    paired([])
    state = client.load_state()
    reads = []

    def meta(*args, **kwargs):
        reads.append(True)
        # The delivery worker completes a second lookup and sees the rollback
        # while the ring thread is still waiting for its older answer.
        if len(reads) == 1:
            assert client.relay_takes(state, "notifications-clear", clock=lambda: 11.0)
            client._clear_unavailable(state, 12.0, "invalid_event_type")
        return {"capabilities": ["notifications-clear", "ring-computer-settle"]}

    monkeypatch.setattr(client, "request_json", meta)
    assert client.relay_takes(state, "ring-computer-settle", clock=lambda: 10.0)
    assert not client.relay_takes(state, "notifications-clear", clock=lambda: 13.0)
    client._clear_unavailable(state, 13.0, "capability not advertised")
    assert caplog.text.count("notifications.clear") == 1
    assert len(reads) == 2
    assert client.relay_takes(state, "notifications-clear", clock=lambda: 313.0)


def test_what_the_relay_takes_is_held_for_an_hour(paired):
    relay = paired([], meta=[["decisions"], ["decisions", "room-invites"]])
    state = client.load_state()

    assert client.relay_takes(state, "room-invites", clock=lambda: 1000.0) is False
    assert client.relay_takes(state, "room-invites", clock=lambda: 1000.0 + 3599) is False
    assert len(relay.meta_reads) == 1
    assert client.relay_takes(state, "room-invites", clock=lambda: 1000.0 + 3601) is True
    assert len(relay.meta_reads) == 2


def test_each_pairing_reads_what_its_relay_takes(paired):
    old = paired([], meta=[["decisions"]])
    _deliver(_invite(1))
    new = paired([], meta=[["room-invites"]], credential="inst.gw2.secret2", gateway_id="gw2")

    _deliver(_invite(2))

    assert old.event_ids == [] and len(new.meta_reads) == 1
    assert new.event_ids == [_invite(2)["event_id"]]


# --- Notifier issue 834 ----------------------------------------------------------


def test_an_event_queued_under_one_pairing_never_goes_out_under_the_next(paired, monkeypatch):
    relay = paired([503, 200])
    real_request = client._request

    def paired_again_after_first(url, **kwargs):
        try:
            return real_request(url, **kwargs)
        finally:
            state = client.load_state()
            if state["credential"] == "inst.gw.secret":
                client.save_state({**state, "credential": "inst2.gw2.secret", "installation_id": "inst2",
                                   "gateway_id": "gw2"})

    monkeypatch.setattr(client, "_request", paired_again_after_first)
    _deliver(_event())

    assert len(relay.event_ids) == 1, "the retry would have gone to the newly paired device"


def test_a_key_rotation_keeps_the_pairing_a_queued_event_goes_out_under(paired, monkeypatch):
    relay = paired([503, 200])
    real_request = client._request

    def rotated_after_first(url, **kwargs):
        try:
            return real_request(url, **kwargs)
        finally:
            client.update_state(lambda state: state.update(e2e={"kid": KID, "secret": e2e.b64u(SECRET)}))

    monkeypatch.setattr(client, "_request", rotated_after_first)
    _deliver(_event())

    assert len(relay.event_ids) == 2


def test_a_send_from_before_a_stop_never_retries_into_the_next_start(paired, monkeypatch):
    relay = paired([503, 200])

    def restarted(seconds):
        client.stop(timeout=0)
        client.start()

    try:
        assert client._deliver(_event(), sleep=restarted) is False
        assert len(relay.event_ids) == 1
    finally:
        client.start()


def test_a_stopped_plugin_never_accepts_an_event_or_leaves_one_queued(paired, monkeypatch):
    paired([200])

    def stopped_meanwhile():
        client._stopped.set()  # stop() lands between enqueue's check and its insertion
        return contextvars.copy_context()

    monkeypatch.setattr(client, "contextvars", types.SimpleNamespace(copy_context=stopped_meanwhile))
    try:
        assert client.enqueue(_event()) is False
        assert client._events.empty()
    finally:
        client.start()


def test_an_approval_goes_out_ahead_of_finished_turn_notices_queued_before_it(paired, monkeypatch):
    paired([200, 200, 200])
    sent = []
    monkeypatch.setattr(client, "_deliver", lambda event, **kwargs: sent.append(event["type"]) or True)
    # No worker left running by an earlier test: this one starts once all
    # three are queued.
    client.stop()
    client.start()
    start_worker, held = client._start_worker_locked, [True]
    monkeypatch.setattr(client, "_start_worker_locked", lambda: None if held[0] else start_worker())
    for kind in ("response.ready", "response.ready", "approval.needed"):
        assert client.enqueue({**_event(), "type": kind})
    held[0] = False
    client._start_worker()
    client._events.join()

    assert sent == ["approval.needed", "response.ready", "response.ready"]


@pytest.mark.parametrize("answer, level, words", [
    ({"accepted": True, "delivered": True}, "INFO", "delivered=True"),
    ({"accepted": True, "duplicate": True}, "INFO", "as a duplicate, no new push"),
    ({"accepted": True, "delivered": False}, "WARNING", "did not push it: the phone's delivery preferences"),
    # A relay that doesn't say whether it pushed: a plain "took", not delivered=None.
    ({"accepted": True}, "INFO", "took "),
])
def test_each_accepted_event_logs_what_the_relay_did_with_it(paired, caplog, answer, level, words):
    relay = paired([])
    relay.answer = answer

    with caplog.at_level("INFO", logger="hermes.plugins.conduit_push"):
        _deliver(_event())

    lines = [r for r in caplog.records if "Conduit relay took" in r.getMessage()]
    assert len(lines) == 1
    line = lines[0].getMessage()
    assert lines[0].levelname == level and words in line
    assert client._log_tag(_event()) in line and "try 1" in line and "s queued" in line
    assert "None" not in line
    # Never the content, nor the event id itself.
    assert "Done." not in caplog.text and "0123456789abcdef" not in caplog.text


def test_every_line_of_one_event_carries_the_same_tag_and_the_try(paired, caplog):
    paired([503, 503, 400])

    with caplog.at_level("INFO", logger="hermes.plugins.conduit_push"):
        _deliver(_event())

    tag = client._log_tag(_event())
    retries = [r.getMessage() for r in caplog.records if "will be retried" in r.getMessage()]
    assert [f"{tag} will be retried (try {n})" in line for n, line in enumerate(retries, 1)] == [True, True]
    failed = [r.getMessage() for r in caplog.records if "delivery failed" in r.getMessage()]
    assert len(failed) == 1 and f"{tag} after 3 tries" in failed[0] and "s sending" in failed[0]


def test_the_log_tag_is_the_type_and_a_digest_of_the_id():
    tag = client._log_tag(_event())
    assert tag.startswith("response.ready #") and len(tag.split("#")[1]) == 10
    assert client._log_tag({"type": "plugin.hello"}) == "plugin.hello"
