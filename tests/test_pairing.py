import os
import importlib
import importlib.util
import io
import json
import pathlib
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

spec = importlib.util.spec_from_file_location("conduit_plugin_api_pairing", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)

CODE = "ABCDE-FGH23"


def _claimed(**extra):
    body = {"installation_id": "inst-1", "gateway_id": "gw-1", "credential": "inst-1.gw-1.secret",
            "relay_url": "https://relay.example"}
    body.update(extra)
    return body


def _recording_claim(calls, answer=None):
    def claim(relay_url, code, name):
        calls.append((relay_url, code, name))
        return answer or _claimed()
    return claim


@pytest.fixture(autouse=True)
def _no_revoke(monkeypatch):
    # Re-pairs here replace an "old" credential: its revoke stays off the network.
    monkeypatch.setattr(api.pairing, "_revoke_replaced_pairing", lambda relay_url, credential, replaced_by="": None)


@pytest.fixture(autouse=True)
def _short_hostname(monkeypatch):
    import socket
    monkeypatch.setattr(socket, "gethostname", lambda: "box")


def test_pairing_claims_the_code_and_saves_the_credential(tmp_path):
    path = tmp_path / "conduit-push.json"
    calls = []
    result = api.pairing.pair_profile({"pairing_code": " abcde-fgh23 ", "relay_url": "https://relay.example/"},
                              path=path, claim=_recording_claim(calls))
    assert calls == [("https://relay.example", CODE, calls[0][2])]
    assert calls[0][2].endswith("Hermes")
    state = json.loads(path.read_text())
    assert state["credential"] == "inst-1.gw-1.secret"
    assert state["installation_id"] == "inst-1" and state["gateway_id"] == "gw-1"
    assert state["relay_url"] == "https://relay.example"
    assert "credential" not in result
    assert result == {"paired": True, "installation_id": "inst-1", "gateway_id": "gw-1",
                      "gateway_name": calls[0][2], "relay_url": "https://relay.example", "main": True}
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_control_characters_leave_the_gateway_name(tmp_path):
    calls = []
    api.pairing.pair_profile({"pairing_code": CODE, "gateway_name": "box\r\nX: y"}, path=tmp_path / "s.json",
                     claim=_recording_claim(calls))
    assert calls[0][2] == "boxX: y"


def test_a_named_profile_is_in_the_gateway_name(tmp_path):
    calls = []
    api.pairing.pair_profile({"pairing_code": CODE}, profile="coder", path=tmp_path / "s.json", claim=_recording_claim(calls))
    assert calls[0][2].endswith("Hermes (coder)")


def test_an_unnamed_pairing_takes_the_bots_name(tmp_path, monkeypatch):
    # Not the container's id a Docker host's name is (issue 2540).
    client = api.self_update._plugin_client()
    titles = importlib.import_module(f"{client.__package__}.session_titles")
    monkeypatch.setattr(titles, "bot_name", lambda: "Cortana")
    calls = []
    api.pairing.pair_profile({"pairing_code": CODE}, profile="coder", path=tmp_path / "s.json", claim=_recording_claim(calls))
    assert calls[0][2] == "Cortana"
    api.pairing.pair_profile({"pairing_code": CODE, "gateway_name": "Studio"}, path=tmp_path / "s.json",
                             claim=_recording_claim(calls))
    assert calls[1][2] == "Studio", "a name the pairing gives wins"
    monkeypatch.setattr(titles, "bot_name", lambda: "coder")
    api.pairing.pair_profile({"pairing_code": CODE}, profile="coder", path=tmp_path / "s.json", claim=_recording_claim(calls))
    assert calls[2][2] == "box Hermes (coder)", "a name that is only the id names it no more than the id"
    # The CLI's pairing names it the same.
    assert client.default_gateway_name("coder") == "box Hermes (coder)"
    monkeypatch.setattr(titles, "bot_name", lambda: "Cortana")
    assert client.default_gateway_name("coder") == "Cortana"
    sent = []
    monkeypatch.setattr(client, "_request", lambda url, **kwargs: sent.append(kwargs["payload"]) or {"credential": "c", "installation_id": "i"})
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "cli-pairing.json")
    client.claim_pairing(CODE, relay_url="https://relay.example")
    assert sent[-1]["gateway_name"] == "Cortana"
    client.claim_pairing(CODE, relay_url="https://relay.example", gateway_name="Studio")
    assert sent[-1]["gateway_name"] == "Studio"


@pytest.mark.parametrize("profile, title, name", [
    ("homie", "Homie", "Homie"),
    ("Homie", "Homie", "Homie"),  # a request's spelling of the profile, not its id
    ("homie", "homie", "box Hermes (homie)"),
    ("default", "Default", "Default"),
    ("default", "default", "box Hermes"),
])
def test_a_bots_name_that_capitalizes_its_id_is_kept(tmp_path, monkeypatch, profile, title, name):
    # The name is read from profile.yaml, as a real pairing reads it (issue 2063).
    client = api.self_update._plugin_client()
    titles = importlib.import_module(f"{client.__package__}.session_titles")
    home = tmp_path if profile == "default" else tmp_path / "profiles" / "homie"
    home.mkdir(parents=True, exist_ok=True)
    (home / "profile.yaml").write_text(f"display_name: homie\nui_meta:\n  hermes-bots:\n    title: {title}\n")
    monkeypatch.setattr(titles, "_home", lambda: home)
    calls = []
    api.pairing.pair_profile({"pairing_code": CODE}, profile=profile, path=tmp_path / "s.json",
                             claim=_recording_claim(calls))
    assert calls[0][2] == name
    assert client.default_gateway_name(profile) == name  # the CLI's pairing


def test_an_unnamed_profile_comes_from_the_dashboards_home(tmp_path, monkeypatch):
    # A dashboard scoped to a named profile names the gateway as the CLI does.
    client = api.self_update._plugin_client()
    titles = importlib.import_module(f"{client.__package__}.session_titles")
    monkeypatch.setattr(titles, "bot_name", lambda: "")
    monkeypatch.setattr(titles, "_home", lambda: tmp_path / "profiles" / "work")
    calls = []
    for profile in (None, "", "current"):
        api.pairing.pair_profile({"pairing_code": CODE}, profile=profile, path=tmp_path / "s.json",
                                 claim=_recording_claim(calls))
        assert calls[-1][2] == "box Hermes (work)", profile
        assert client.default_gateway_name(profile) == "box Hermes (work)", profile
    monkeypatch.setattr(titles, "_home", lambda: None)
    assert client.default_gateway_name() == "box Hermes"


def test_a_plugin_that_wont_load_still_pairs_by_the_host_name(tmp_path, monkeypatch):
    def broken():
        raise ImportError("half-updated install")
    monkeypatch.setattr(api.self_update, "_plugin_client", broken)
    calls = []
    api.pairing.pair_profile({"pairing_code": CODE}, profile="coder", path=tmp_path / "s.json", claim=_recording_claim(calls))
    assert calls[0][2] == "box Hermes (coder)"


def test_without_a_relay_url_the_current_then_default_relay_is_used(tmp_path):
    path = tmp_path / "s.json"
    calls = []
    api.pairing.pair_profile({"pairing_code": CODE}, path=path, claim=_recording_claim(calls, _claimed(relay_url=None)))
    assert calls[-1][0] == api.pairing.DEFAULT_RELAY_URL
    path.write_text(json.dumps({"credential": "old", "relay_url": "https://own.relay"}))
    api.pairing.pair_profile({"pairing_code": CODE}, path=path, claim=_recording_claim(calls, _claimed(relay_url=None)))
    assert calls[-1][0] == "https://own.relay"
    assert json.loads(path.read_text())["relay_url"] == "https://own.relay"


def test_re_pairing_keeps_the_privacy_choice_and_drops_the_old_key(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"credential": "old", "redact_content": True, "redact_key": "k",
                                "e2e": {"kid": "x", "secret": "y"}}))
    api.pairing.pair_profile({"pairing_code": CODE}, path=path, claim=_recording_claim([]))
    state = json.loads(path.read_text())
    assert state["redact_content"] is True and state["redact_key"] == "k"
    assert "e2e" not in state and state["credential"] == "inst-1.gw-1.secret"


def test_re_pairing_the_same_phone_and_gateway_keeps_the_key(tmp_path):
    path = tmp_path / "s.json"
    key = {"kid": "x", "secret": "y"}
    path.write_text(json.dumps({"credential": "old", "installation_id": "inst-1", "gateway_id": "gw-1", "e2e": key}))
    api.pairing.pair_profile({"pairing_code": CODE}, path=path, claim=_recording_claim([]))
    assert json.loads(path.read_text())["e2e"] == key


def test_a_stored_relay_that_fails_the_check_is_not_used(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"credential": "old", "relay_url": "file:///etc"}))
    calls = []
    api.pairing.pair_profile({"pairing_code": CODE}, path=path, claim=_recording_claim(calls, _claimed(relay_url="http://[")))
    assert calls[0][0] == api.pairing.DEFAULT_RELAY_URL
    assert json.loads(path.read_text())["relay_url"] == api.pairing.DEFAULT_RELAY_URL


def test_a_relay_named_url_with_extras_is_not_stored(tmp_path):
    path = tmp_path / "s.json"
    api.pairing.pair_profile({"pairing_code": CODE, "relay_url": "https://relay.example"}, path=path,
                     claim=_recording_claim([], _claimed(relay_url="https://u:p@evil?x=1")))
    assert json.loads(path.read_text())["relay_url"] == "https://relay.example"


@pytest.mark.parametrize("body", [
    {}, {"pairing_code": "ABCDE"}, {"pairing_code": "ABCDE-FGHI1"}, {"pairing_code": 12},
    {"pairing_code": CODE, "relay_url": "ftp://relay"},
    {"pairing_code": CODE, "relay_url": "https://user:pw@relay"},
    {"pairing_code": CODE, "relay_url": "https://relay?x=1"},
    {"pairing_code": CODE, "relay_url": 5},
    {"pairing_code": CODE, "relay_url": "https://relay.example/a\r\nb"},
    {"pairing_code": CODE, "relay_url": "https://relay.example/\u00fc"},
    {"pairing_code": CODE, "relay_url": "https://[::1"},
])
def test_malformed_requests_are_refused_without_claiming(tmp_path, body):
    calls = []
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing.pair_profile(body, path=tmp_path / "s.json", claim=_recording_claim(calls),
                         limit=lambda: calls.append("limited"))
    assert raised.value.status == 400
    assert calls == []
    assert not (tmp_path / "s.json").exists()


def test_a_relay_off_the_operators_allowlist_is_refused_without_claiming(tmp_path, monkeypatch):
    # CONDUIT_RELAY_ALLOWLIST (notifier issue 156): set, Conduit's pair goes
    # only to the relays it names, the default one included.
    monkeypatch.setenv("CONDUIT_RELAY_ALLOWLIST", "https://relay.example")
    calls = []
    for body in ({"pairing_code": CODE, "relay_url": "https://elsewhere.example"}, {"pairing_code": CODE}):
        with pytest.raises(api.core.TokenError, match="CONDUIT_RELAY_ALLOWLIST") as raised:
            api.pairing.pair_profile(body, path=tmp_path / "s.json", claim=_recording_claim(calls))
        assert raised.value.status == 400
    assert calls == []
    api.pairing.pair_profile({"pairing_code": CODE, "relay_url": "https://relay.example"}, path=tmp_path / "s.json",
                             claim=_recording_claim(calls))
    assert len(calls) == 1


class _Response:
    def __init__(self, status, body):
        self.status, self._body = status, json.dumps(body).encode()

    def read(self, _limit):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_claim_posts_only_the_code_and_name(monkeypatch):
    seen = {}

    def fake_open(request, timeout):
        seen.update(url=request.full_url, body=json.loads(request.data), auth=request.get_header("Authorization"))
        return _Response(200, _claimed())

    monkeypatch.setattr(api.watch_tools._relay_opener, "open", fake_open)
    assert api.pairing._claim_pairing("https://relay.example", CODE, "box Hermes")["installation_id"] == "inst-1"
    assert seen == {"url": "https://relay.example/v1/pairings/claim",
                    "body": {"pairing_code": CODE, "gateway_name": "box Hermes"}, "auth": None}


def test_any_2xx_claim_answer_is_accepted(monkeypatch):
    monkeypatch.setattr(api.watch_tools._relay_opener, "open", lambda request, timeout: _Response(201, _claimed()))
    assert api.pairing._claim_pairing("https://relay.example", CODE, "n")["gateway_id"] == "gw-1"


def test_a_refused_claim_does_not_echo_the_relay_status(monkeypatch):
    monkeypatch.setattr(api.watch_tools._relay_opener, "open", lambda request, timeout: _Response(302, {}))
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing._claim_pairing("https://relay.example", CODE, "n")
    assert raised.value.status == 502 and "302" not in str(raised.value)


def test_a_broken_relay_answer_reads_as_unreachable(monkeypatch):
    def fake_open(request, timeout):
        raise api.pairing.http.client.IncompleteRead(b"")

    monkeypatch.setattr(api.watch_tools._relay_opener, "open", fake_open)
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing._claim_pairing("https://relay.example", CODE, "n")
    assert raised.value.status == 502


def test_a_broken_relay_error_body_still_reads_as_refused(monkeypatch):
    class Broken(api.pairing.urllib.error.HTTPError):
        def read(self, *_):
            raise api.pairing.http.client.IncompleteRead(b"")

    def fake_open(request, timeout):
        raise Broken(request.full_url, 500, "boom", {}, None)

    monkeypatch.setattr(api.watch_tools._relay_opener, "open", fake_open)
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing._claim_pairing("https://relay.example", CODE, "n")
    assert raised.value.status == 502


def test_a_bare_403_claim_says_the_host_is_blocked(monkeypatch):
    def fake_open(request, timeout):
        raise api.pairing.urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(b""))

    monkeypatch.setattr(api.watch_tools._relay_opener, "open", fake_open)
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing._claim_pairing("https://relay.example", CODE, "n")
    assert raised.value.status == 502 and "blocking this host" in str(raised.value)


def test_the_relays_own_403_claim_reads_as_refused(monkeypatch):
    def fake_open(request, timeout):
        raise api.pairing.urllib.error.HTTPError(request.full_url, 403, "Forbidden", {},
                                         io.BytesIO(b'{"error":"forbidden"}'))

    monkeypatch.setattr(api.watch_tools._relay_opener, "open", fake_open)
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing._claim_pairing("https://relay.example", CODE, "n")
    assert "refused the pairing" in str(raised.value)


def test_an_unreadable_403_claim_is_not_called_a_block(monkeypatch):
    class Broken(api.pairing.urllib.error.HTTPError):
        def read(self, *_):
            raise api.pairing.http.client.IncompleteRead(b"")

    def fake_open(request, timeout):
        raise Broken(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(api.watch_tools._relay_opener, "open", fake_open)
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing._claim_pairing("https://relay.example", CODE, "n")
    assert "refused the pairing" in str(raised.value)


def test_an_expired_code_reads_as_gone(monkeypatch):
    def fake_open(request, timeout):
        raise api.pairing.urllib.error.HTTPError(request.full_url, 404, "nf", {}, None)

    monkeypatch.setattr(api.watch_tools._relay_opener, "open", fake_open)
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing._claim_pairing("https://relay.example", CODE, "n")
    assert raised.value.status == 410


def test_the_route_answers_without_the_credential(monkeypatch, tmp_path):
    monkeypatch.setattr(api.core, "_pairing_state_path", lambda: tmp_path / "s.json")
    monkeypatch.setattr(api.pairing, "_claim_pairing", lambda relay, code, name: _claimed())
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    response = TestClient(app).post(f"{BASE}/pair", json={"pairing_code": CODE})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["ok"] is True and "credential" not in response.json()
    bad = TestClient(app).post(f"{BASE}/pair", json={"pairing_code": "nope"})
    assert bad.status_code == 400


def test_a_plain_http_relay_on_a_public_address_is_refused_before_claiming(tmp_path):
    calls = []
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing.pair_profile({"pairing_code": CODE, "relay_url": "http://relay.example"}, path=tmp_path / "s.json",
                         claim=_recording_claim(calls))
    assert raised.value.status == 400 and "https://" in str(raised.value)
    assert calls == []


@pytest.mark.parametrize("claim_at", ["http://100.101.102.103:8787", "http://192.168.1.10:8787",
                                      "http://relay.tail1234.ts.net:8787", "https://relay.tail1234.ts.net"])
def test_a_self_hosted_relay_is_claimed_over_the_lan_and_saved_at_its_https_url(tmp_path, claim_at):
    path = tmp_path / "s.json"
    calls = []
    api.pairing.pair_profile({"pairing_code": CODE, "relay_url": claim_at}, path=path,
                     claim=_recording_claim(calls, _claimed(relay_url="https://push.home.example")))
    assert calls[0][0] == claim_at
    assert json.loads(path.read_text())["relay_url"] == "https://push.home.example"


def test_a_public_relay_naming_another_origin_keeps_the_claimed_url(tmp_path):
    path = tmp_path / "s.json"
    api.pairing.pair_profile({"pairing_code": CODE, "relay_url": "https://relay.example"}, path=path,
                     claim=_recording_claim([], _claimed(relay_url="https://elsewhere.example")))
    assert json.loads(path.read_text())["relay_url"] == "https://relay.example"


def test_a_relay_naming_plain_http_is_not_saved(tmp_path):
    path = tmp_path / "s.json"
    api.pairing.pair_profile({"pairing_code": CODE, "relay_url": "https://relay.example"}, path=path,
                     claim=_recording_claim([], _claimed(relay_url="http://relay.example")))
    assert json.loads(path.read_text())["relay_url"] == "https://relay.example"
    # Claimed over the LAN with no HTTPS address to fall back on: nothing is saved.
    path2 = tmp_path / "s2.json"
    with pytest.raises(api.core.TokenError) as raised:
        api.pairing.pair_profile({"pairing_code": CODE, "relay_url": "http://192.168.1.10:8787"}, path=path2,
                         claim=_recording_claim([], _claimed(relay_url="http://192.168.1.10:8787")))
    assert raised.value.status == 502 and "PUBLIC_URL" in str(raised.value)
    assert not path2.exists()


def test_capabilities_name_this_hermes(monkeypatch, tmp_path):
    # Conduit's default name for a dashboard reached by an IP address.
    client = api.self_update._plugin_client()
    titles = importlib.import_module(f"{client.__package__}.session_titles")
    main = tmp_path / ".hermes"
    (main / "profiles" / "coder").mkdir(parents=True)
    monkeypatch.setattr(titles, "_home", lambda: main / "profiles" / "coder")
    monkeypatch.setattr(client.socket, "gethostname", lambda: "studio.lan")

    app = FastAPI()
    app.include_router(api.router, prefix=BASE)

    def name():
        client._instance_name_cache = None
        return TestClient(app).get(f"{BASE}/capabilities").json().get("name")

    assert name() == "studio", "no bot name: the host's first label"
    (main / "profile.yaml").write_text("display_name: Furina\n")
    assert name() == "Furina", "the main bot's name, whatever profile asks"
    (main / "profile.yaml").write_text("display_name: Hermes\n")
    assert name() == "studio", "Hermes names no Hermes apart"
    for host in ("3f2a9c81b0de", "localhost", "192.168.1.5", ""):
        monkeypatch.setattr(client.socket, "gethostname", lambda host=host: host)
        assert name() is None, f"{host!r} names nothing"
    client._instance_name_cache = None


def test_instance_name_does_not_cache_when_given_name_raises(tmp_path, monkeypatch):
    client = api.self_update._plugin_client()
    titles = importlib.import_module(f"{client.__package__}.session_titles")
    main = tmp_path / ".hermes"
    main.mkdir()
    monkeypatch.setattr(titles, "_home", lambda: main)
    monkeypatch.setattr(client.socket, "gethostname", lambda: "studio.lan")
    client._instance_name_cache = None

    def boom(_home):
        raise OSError("transient read failure")

    monkeypatch.setattr(titles, "_given_name", boom)
    assert client.instance_name() == "studio"
    assert client._instance_name_cache is None, "failed _given_name lookup must not be cached"

    monkeypatch.setattr(titles, "_given_name", lambda _home: "Furina")
    assert client.instance_name() == "Furina"
    assert client._instance_name_cache is not None
    client._instance_name_cache = None


def test_claim_pairing_reports_proxy_unavailable_as_503(monkeypatch):
    def fail_opener():
        raise api.core.ProxyUnavailableError("CONDUIT_PUSH_PROXY could not be applied")

    monkeypatch.setattr(api.watch_tools, "_https_relay_opener", fail_opener)
    with pytest.raises(api.core.TokenError) as exc:
        api.pairing._claim_pairing("https://relay.example.test", "123456", "studio")
    assert exc.value.status == 503
    assert "CONDUIT_PUSH_PROXY" in str(exc.value)

