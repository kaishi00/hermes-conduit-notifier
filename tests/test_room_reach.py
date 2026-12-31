"""A stalled connection to a member's machine is tried again, and a failure says where it stopped (room_reach)."""
import importlib.util
import sys
import types
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


class MachineUnreachable(ConnectionError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class AuthorityRefusal(RuntimeError):
    def __init__(self, reason, *, field=None, detail=None):
        super().__init__(reason)
        self.reason, self.field, self.detail = reason, field, detail


def _load(name="conduit_room_reach"):
    spec = importlib.util.spec_from_file_location(name, ROOT / "room_reach.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hermes(monkeypatch):
    """Hermes' way to a saved machine, each step replaceable through ``link.steps``."""
    link = types.ModuleType("tui_gateway.hosted_room_machine_link")
    link.waits = []
    link.steps = {"resolve": lambda: types.SimpleNamespace(headers={"Authorization": "Bearer x"}),
                  "socket": lambda: "ws", "answer": lambda: {"grant": "g"}, "open": lambda: "response"}

    def resolve(connection_id, *, rejected="", timeout=20.0):
        return link.steps["resolve"]()

    def _socket(connection_id, target, background, timeout):
        link.waits.append(timeout)
        return link.steps["socket"]()

    def _answer(ws, method, params, timeout):
        return link.steps["answer"]()

    def open_direct(request, *, timeout):
        return link.steps["open"]()

    link.resolve, link._socket, link._answer, link.open_direct = resolve, _socket, _answer, open_direct

    def rpc(timeout=20.0):
        target = link.resolve("m")
        try:
            return link._answer(link._socket("m", target, False, timeout), "groups.peer.invite", {}, timeout)
        except Exception as exc:
            raise MachineUnreachable("unreachable") from exc

    routes = types.ModuleType("tui_gateway.hosted_room_saved_routes")

    class SavedRoutes:
        def seat(self, *, room_id, member_id, connection_id):
            try:
                return rpc()
            except MachineUnreachable as exc:
                raise AuthorityRefusal(exc.reason) from exc

    routes.SavedRoutes = SavedRoutes
    controls = types.ModuleType("gateway.session_group_controls")

    def _revoke_routes_first(service, room_id):
        try:
            link.open_direct("revoke", timeout=5)
        except Exception as exc:
            raise AuthorityRefusal("peer_unreachable") from exc

    controls._revoke_routes_first = _revoke_routes_first
    for package in ("tui_gateway", "gateway"):
        parent = types.ModuleType(package)
        parent.__path__ = []
        monkeypatch.setitem(sys.modules, package, parent)
    for module in (link, routes, controls):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return types.SimpleNamespace(link=link, routes=routes, controls=controls,
                                 seat=lambda: SavedRoutes().seat(room_id="r", member_id="m", connection_id="m"))


@pytest.fixture
def reach(hermes):
    module = _load()
    module.time = types.SimpleNamespace(monotonic=lambda: 100.0)  # a busy machine changes no words
    assert module.install()
    yield module
    module.uninstall()


def _raises(*errors):
    """A step that raises each of *errors* in turn, then works."""
    left = list(errors)

    def step():
        if left:
            raise left.pop(0)
        return "ws"
    return step


def _refusal(call):
    with pytest.raises(AuthorityRefusal) as caught:
        call()
    return caught.value


def test_a_stalled_socket_is_opened_again_with_the_full_time(hermes, reach):
    hermes.link.steps["socket"] = _raises(TimeoutError("stalled"))
    assert hermes.seat() == {"grant": "g"}
    assert hermes.link.waits == [reach.FIRST_TRY_SECONDS, 20.0]


def test_a_socket_that_stalls_twice_says_so_and_that_the_sign_in_works(hermes, reach):
    hermes.link.steps["socket"] = _raises(TimeoutError(), TimeoutError())
    refusal = _refusal(hermes.seat)
    assert refusal.reason == "The live connection (/api/ws) didn't open in 0.0 s (2 tries). " \
                             "The saved address and sign-in work."
    assert (refusal.field, refusal.detail) == ("socket", refusal.reason)


def test_without_a_sign_in_a_stalled_socket_vouches_for_nothing(hermes, reach):
    hermes.link.steps["resolve"] = lambda: types.SimpleNamespace(headers={"X-Session": "t"})
    hermes.link.steps["socket"] = _raises(TimeoutError(), TimeoutError())
    assert "sign-in" not in _refusal(hermes.seat).reason


def test_a_socket_that_failed_at_once_is_not_tried_again(hermes, reach):
    hermes.link.steps["socket"] = _raises(ConnectionRefusedError())
    refusal = _refusal(hermes.seat)
    assert refusal.field == "address"
    assert refusal.reason.startswith("The saved address couldn't be connected to")
    assert len(hermes.link.waits) == 1


def test_a_short_wait_is_left_as_it_is(hermes, reach):
    hermes.link.steps["socket"] = _raises(TimeoutError())
    with pytest.raises(TimeoutError):
        hermes.link._socket("m", hermes.link.resolve("m"), False, 5.0)
    assert hermes.link.waits == [5.0]


def test_a_sign_in_check_that_got_no_answer_is_the_address(hermes, reach):
    slow = type("ConnectTimeout", (Exception,), {"__module__": "httpx"})
    hermes.link.steps["socket"] = _raises(slow())
    assert _refusal(hermes.seat).field == "address"


def test_a_refused_socket_gives_its_status(hermes, reach):
    refused = Exception("no")
    refused.response = types.SimpleNamespace(status_code=502)
    hermes.link.steps["socket"] = _raises(refused)
    assert "refused with HTTP 502" in _refusal(hermes.seat).reason


def test_a_call_that_got_no_answer_is_sent_once_and_named(hermes, reach):
    sent = []

    def answer():
        sent.append(1)
        raise TimeoutError()
    hermes.link.steps["answer"] = answer
    refusal = _refusal(hermes.seat)
    assert refusal.field == "call"
    assert refusal.reason == "The live connection opened, but groups.peer.invite got no answer in 0.0 s."
    assert sent == [1]


@pytest.mark.parametrize("late", [True, False])
def test_a_lookup_that_failed_is_named(hermes, reach, late):
    def resolve():
        if not late:
            raise MachineUnreachable("unreachable")
        try:
            raise TimeoutError()
        except TimeoutError:
            raise MachineUnreachable("unreachable") from None
    hermes.link.steps["resolve"] = resolve
    refusal = _refusal(hermes.seat)
    assert refusal.field == "lookup"
    assert ("wasn't ready after" if late else "failed after") in refusal.reason


def test_a_reason_of_hermes_own_stands(hermes, reach):
    hermes.link.steps["resolve"] = _raises(MachineUnreachable("sign_in_required"))
    refusal = _refusal(hermes.seat)
    assert (refusal.reason, refusal.detail) == ("sign_in_required", None)


def test_a_disband_keeps_its_code_and_says_where_it_stopped(hermes, reach):
    hermes.link.steps["open"] = _raises(urllib.error.URLError("down"))
    refusal = _refusal(lambda: hermes.controls._revoke_routes_first(None, "r"))
    assert (refusal.reason, refusal.field) == ("peer_unreachable", "request")
    assert refusal.detail.startswith("The saved address didn't answer")


def test_a_disband_the_machine_answered_gives_its_status(hermes, reach):
    hermes.link.steps["open"] = _raises(urllib.error.HTTPError("u", 500, "no", {}, None))
    assert "with HTTP 500" in _refusal(lambda: hermes.controls._revoke_routes_first(None, "r")).detail


def test_a_disband_whose_answer_never_finished_says_so(hermes, reach):
    def revoke(service, room_id):
        raise AuthorityRefusal("peer_unreachable") from TimeoutError()
    refusal = _refusal(lambda: reach._refused(revoke, said_as_reason=False)(None, "r"))
    assert (refusal.reason, refusal.field) == ("peer_unreachable", "request")
    assert "no usable answer" in refusal.detail


def test_a_disband_that_needs_a_sign_in_says_so(hermes, reach):
    hermes.link.steps["resolve"] = _raises(MachineUnreachable("sign_in_required"))
    hermes.link.steps["open"] = lambda: hermes.link.resolve("m")
    refusal = _refusal(lambda: hermes.controls._revoke_routes_first(None, "r"))
    assert (refusal.field, refusal.detail) == ("lookup", "The saved connection can't be used (sign_in_required).")


def test_a_list_of_connections_that_cant_be_read_blames_no_sign_in(hermes, reach):
    def resolve():
        raise MachineUnreachable("unreachable") from OSError("locked")
    hermes.link.steps["resolve"] = resolve
    assert _refusal(hermes.seat).reason.startswith("The list of saved connections couldn't be read")


def test_a_refused_ticket_is_not_the_live_connection(hermes, reach):
    refused = type("OAuthSignInError", (RuntimeError,), {"__module__": "hermes_cli.gateway_connections_oauth"})
    hermes.link.steps["socket"] = _raises(refused("503"))
    refusal = _refusal(hermes.seat)
    assert refusal.field == "ticket" and "no ticket" in refusal.reason


def test_every_sentence_fits_a_refusal(hermes, reach):
    target = types.SimpleNamespace(headers={"Authorization": "x"})
    refused = Exception()
    refused.response = types.SimpleNamespace(status_code=502)
    httpx = type("ReadTimeout", (Exception,), {"__module__": "httpx"})()
    notes = [reach._socket_failure(exc, target, "120 s", 2)
             for exc in (TimeoutError(), OSError(), refused, httpx, ValueError())]
    notes += [("lookup", reach._lookup_failure(MachineUnreachable(reason), "120 s"))
              for reason in ("unreachable", "ssh_auth\n" * 40)]
    hermes.link.steps["answer"] = _raises(TimeoutError())
    with pytest.raises(TimeoutError) as caught:
        hermes.link._answer("ws", "groups.capabilities", {}, 20.0)
    notes.append(reach.noted(caught.value))
    for step, sentence in notes:
        assert len(step) <= 80 and len(sentence) <= 160 and "\n" not in sentence


def test_a_target_without_headers_still_names_the_step(reach):
    step, sentence = reach._socket_failure(TimeoutError(), types.SimpleNamespace(headers=None), "20 s", 2)
    assert step == "socket" and "sign-in" not in sentence


def test_uninstall_gives_hermes_its_own_back(hermes):
    own = {name: getattr(hermes.link, name) for name in ("resolve", "_socket", "_answer", "open_direct")}
    seat, revoke = hermes.routes.SavedRoutes.seat, hermes.controls._revoke_routes_first
    first, second = _load("conduit_room_reach_first"), _load("conduit_room_reach_second")
    assert first.install() and second.install() and second.install()
    second.uninstall()
    hermes.link.steps["socket"] = _raises(TimeoutError())
    assert hermes.seat() == {"grant": "g"}, "the other load's guards take over"
    first.uninstall()
    assert all(getattr(hermes.link, name) is step for name, step in own.items())
    assert hermes.routes.SavedRoutes.seat is seat and hermes.controls._revoke_routes_first is revoke


def test_an_older_hermes_is_left_alone(monkeypatch):
    for name in ("tui_gateway", "gateway"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    module = _load()
    assert module.install() is False
    module.uninstall()
