"""Watch jobs: a Conduit Watch call's Hermes jobs, run through Hermes' session API in this process."""

import asyncio
import base64
import contextlib
import importlib.util
import json
import pathlib
import sys
import threading
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
RELAY = "https://relay.example"
GRANT_ID = "J" * 22


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_watch_jobs", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class FakeHermes:
    """tui_gateway.server as the dashboard loads it: dispatch() and _sessions."""

    def __init__(self):
        self._sessions = {}
        self.calls = []
        self.fail = {}
        self.slow = set()
        self.resolved = 1
        self.on_create = None
        # The profile session.create says the chat landed on, when set.
        self.created_profile = None
        # Canned results by method: a dict, or a function of the params.
        self.results = {}
        self.lock = threading.Lock()

    def dispatch(self, req, transport=None):
        method, params = req["method"], req["params"]
        with self.lock:
            self.calls.append((method, dict(params)))
        if method in self.fail:
            return {"jsonrpc": "2.0", "id": req["id"], "error": {"code": 4000, "message": self.fail[method]}}
        if method == "session.create":
            n = sum(1 for m, _ in self.calls if m == "session.create")
            sid = f"rt-{n}"
            self._sessions[sid] = {"transport": transport}
            if self.on_create:
                self.on_create()
            result = {"session_id": sid, "stored_session_id": f"st-{n}"}
            if self.created_profile:
                result["profile"] = self.created_profile
        elif method == "session.close":
            result = {"closed": self._sessions.pop(params["session_id"], None) is not None}
        elif method == "approval.respond":
            result = {"resolved": self.resolved}
        elif method == "session.interrupt":
            result = {"status": "interrupted"}
        elif method in self.results:
            canned = self.results[method]
            result = canned(params) if callable(canned) else canned
        else:
            result = {"status": "started"}
        response = {"jsonrpc": "2.0", "id": req["id"], "result": result}
        if method in self.slow:
            # A long handler: answered from Hermes' worker pool.
            threading.Timer(0.05, transport.write, args=(response,)).start()
            return None
        return response

    def methods(self, name):
        return [params for method, params in self.calls if method == name]

    def emit(self, sid, kind, payload=None):
        transport = self._sessions[sid]["transport"]
        params = {"type": kind, "session_id": sid}
        if payload is not None:
            params["payload"] = payload
        transport.write({"jsonrpc": "2.0", "method": "event", "params": params})

    def ask_approval(self, sid, request_id="appr-1", server_id="srq-1", command="rm -rf build"):
        self._sessions[sid]["transport"].write({
            "jsonrpc": "2.0", "id": server_id, "method": "approval",
            "params": {"session_id": sid, "request_id": request_id, "command": command,
                       "description": "Delete the build folder", "choices": ["once", "session", "always", "deny"]},
        })


class FakeDB:
    def __init__(self, meta):
        self.meta = meta

    def get_meta(self, key):
        return self.meta.get(key)

    def set_meta(self, key, value):
        self.meta[key] = value

    def get_session(self, sid):
        return {"id": sid}

    def close(self):
        pass


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(api.watch_tools, "_watch_grants", api.watch_tools._WatchGrants())
    monkeypatch.setattr(api.watch_tools, "_watch_grant_limiter", api.core._MintLimiter(1000, 60.0))
    meta = {}
    monkeypatch.setattr(api.voice_calls, "_open_voice_db", lambda needs=None: FakeDB(meta))
    monkeypatch.setattr(api.voice_calls, "_voice_lock", lambda: threading.Lock())
    monkeypatch.setattr(api.watch_jobs, "_watch_job_numbers", api.watch_jobs.itertools.count(1))
    return meta


@pytest.fixture
def tags(fresh):
    return lambda: json.loads(fresh.get(api.voice_calls.VOICE_TAGS_KEY) or "{}")


def make_jobs(server=None, max_jobs=5, options=None, profile=None):
    grant = api.watch_tools._WatchGrant(grant_id=GRANT_ID, profile=profile, tools=api.watch_jobs.WATCH_JOB_TOOLS + api.watch_jobs.WATCH_JOB_CALLS,
                            secret=bytes(range(32)), relay_url=RELAY, credential="install-1.gateway-1.secret",
                            expires_at=time.monotonic() + 600, max_calls=api.watch_jobs.WATCH_JOB_GRANT_MAX_CALLS)
    grant.jobs = api.watch_jobs._WatchJobs(grant, max_jobs=max_jobs, options=options or {}, server=server or FakeHermes())
    return grant


def start(grant, instructions="Check the build logs"):
    return api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": instructions})


def news(grant, wait_s=0):
    return api.watch_jobs.run_watch_job_call(grant, "job_news", {"wait_s": wait_s})


def write_pairing(tmp_path):
    path = tmp_path / "conduit-push.json"
    path.write_text(json.dumps({"credential": "install-1.gateway-1.secret", "installation_id": "install-1",
                                "gateway_id": "gateway-1", "relay_url": RELAY}), encoding="utf-8")
    return path


class FakeRelay:
    def __init__(self):
        self.requests = []

    def __call__(self, url, method, credential, payload, timeout):
        self.requests.append({"url": url, "method": method, "payload": payload})
        if method == "POST" and url.endswith("/v1/watch-tools/grants"):
            return 201, {"grant_id": GRANT_ID, "expires_at": "2026-10-07T12:00:00.000Z"}
        return 200, {"status": "delivered"}


# --- Granting jobs -----------------------------------------------------------

def test_a_grant_with_jobs_carries_them_with_the_users_cap_and_more_calls(tmp_path):
    relay, started, server = FakeRelay(), [], FakeHermes()
    grant = api.watch_tools.open_watch_grant(
        {"tools": ["web_search", "recall_memory", "start_job", "list_jobs", "cancel_job"], "max_jobs": 2,
         "job_options": {"model": "gpt-5.5", "provider": "openai", "reasoning_effort": "low", "cwd": "/"}},
        profile="coder", path=write_pairing(tmp_path), relay=relay, start=started.append,
        session_api=lambda: server)
    assert grant["tools"] == ["web_search", "recall_memory", "start_job", "list_jobs", "cancel_job",
                              "job_news", "answer_approval", "interrupt_job"]
    assert (grant["max_calls"], grant["max_jobs"]) == (120, 2)
    assert relay.requests[0]["payload"]["max_calls"] == 120
    [live] = started
    assert live.max_calls == 120
    assert (live.jobs.max_jobs, live.jobs.server) == (2, server)
    assert live.jobs.options == {"model": "gpt-5.5", "provider": "openai", "reasoning_effort": "low"}


def test_a_provider_goes_only_with_its_model():
    assert api.watch_jobs._clean_job_options({"provider": "openai", "reasoning_effort": "high"}) == {"reasoning_effort": "high"}
    assert api.watch_jobs._clean_job_options({"model": " ", "provider": "openai"}) == {}
    assert api.watch_jobs._clean_job_options({"model": "x" * 121}) == {}
    assert api.watch_jobs._clean_job_options("gpt") == {}


@pytest.mark.parametrize("body, api_available", [
    ({"tools": ["web_search", "start_job"], "max_jobs": 0}, True),
    ({"tools": ["web_search", "start_job"]}, False),
])
def test_without_jobs_allowed_or_runnable_the_grant_is_lookups_only(tmp_path, body, api_available):
    relay, started = FakeRelay(), []
    grant = api.watch_tools.open_watch_grant(body, profile=None, path=write_pairing(tmp_path), relay=relay,
                                 start=started.append, session_api=lambda: FakeHermes() if api_available else None)
    assert (grant["tools"], grant["max_calls"], grant["max_jobs"]) == (["web_search"], 60, 0)
    assert started[0].jobs is None


@pytest.mark.parametrize("value, expected", [(None, 5), (0, 0), (7, 7), (50, 20)])
def test_the_job_cap_defaults_to_five_and_is_capped_at_twenty(value, expected):
    assert api.watch_tools._watch_max_jobs(value) == expected


@pytest.mark.parametrize("value", [-1, "5", True, 2.5])
def test_a_job_cap_that_isnt_a_whole_number_is_refused(tmp_path, value):
    with pytest.raises(api.core.TokenError) as err:
        api.watch_tools.open_watch_grant({"tools": ["start_job"], "max_jobs": value}, profile=None, path=write_pairing(tmp_path),
                             relay=FakeRelay(), start=lambda g: None, session_api=FakeHermes)
    assert err.value.status == 400


def test_only_a_session_api_the_dashboard_loaded_counts(monkeypatch):
    monkeypatch.delitem(sys.modules, "tui_gateway.server", raising=False)
    assert api.watch_jobs._hermes_session_api() is None
    module = types.ModuleType("tui_gateway.server")
    monkeypatch.setitem(sys.modules, "tui_gateway.server", module)
    assert api.watch_jobs._hermes_session_api() is None
    module.dispatch = lambda req, transport=None: None
    module._sessions = {}
    assert api.watch_jobs._hermes_session_api() is module


# --- Starting ------------------------------------------------------------------

def test_a_job_is_an_ordinary_hermes_chat_on_the_grants_profile_filed_as_a_voice_job(tags, monkeypatch):
    scoped = []
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: scoped.append(profile) or contextlib.nullcontext())
    grant = make_jobs(options={"model": "gpt-5.5"}, profile="coder")
    server = grant.jobs.server
    answer = start(grant, "Quick: summarise   today's\nbuild failures")
    assert answer == {"ok": True, "status": "started", "job_id": "watch-1", "title": "summarise today's build failures",
                      "session_id": "st-1",
                      "message": "The job is running. Its result will arrive later as a message; don't wait for it."}
    [create] = server.methods("session.create")
    assert create == {"cols": 96, "source": "desktop", "title": "summarise today's build failures", "model": "gpt-5.5",
                      "profile": "coder"}
    [submit] = server.methods("prompt.submit")
    assert submit["session_id"] == "rt-1"
    assert submit["text"].startswith("[Background job started from a Conduit voice conversation.")
    assert submit["text"].endswith("]\n\nsummarise   today's\nbuild failures")
    assert server._sessions["rt-1"]["transport"] is grant.jobs.transport
    assert tags() == {"st-1": {"kind": "job"}}
    assert scoped == ["coder"]


def test_a_job_is_kept_in_its_bots_work_registry_before_its_turn(monkeypatch, tmp_path):
    kept = []
    tool = types.SimpleNamespace(copy_for=lambda home: None,
                                 adopt=lambda home, sid, title, via, goal: kept.append((home, sid, title, via, goal)))
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: tool)
    monkeypatch.setattr(api.core, "_profile_dir", lambda name: tmp_path / "profiles" / name)
    grant = make_jobs(profile="coder")
    grant.jobs.server.on_create = lambda: kept.append("created")
    start(grant, "Check the build logs")
    assert kept[0] == "created"
    assert kept[1] == (tmp_path / "profiles" / "coder", "st-1", "Check the build logs", "watch", "Check the build logs")
    # Whatever happens there, the job runs.
    tool.adopt = lambda *args, **kwargs: 1 / 0
    assert start(grant, "And the tests")["status"] == "started"



def test_a_kept_job_whose_prompt_failed_is_settled_in_its_registry(monkeypatch, tmp_path):
    failed = []
    tool = types.SimpleNamespace(copy_for=lambda home: None, adopt=lambda *args, **kwargs: None,
                                 call_start_failed=lambda home, sid, error: failed.append((home, sid, error)))
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: tool)
    monkeypatch.setattr(api.core, "_profile_dir", lambda name: tmp_path / "profiles" / name)
    grant = make_jobs(profile="coder")
    grant.jobs.server.fail["prompt.submit"] = "model not configured"
    assert start(grant, "Check the build logs")["status"] == "not_started"
    assert failed and failed[0][:2] == (tmp_path / "profiles" / "coder", "st-1")


def test_a_job_title_mirrors_the_phones():
    assert api.watch_jobs.watch_job_title("  a   b ") == "a b"
    long = "word " * 20
    assert api.watch_jobs.watch_job_title(long) == ("word " * 12).strip() + "…"
    assert api.watch_jobs.watch_job_title("x" * 70) == "x" * 60 + "…"


@pytest.mark.parametrize("args, detail", [
    ({}, "instructions is required"),
    ({"instructions": "quick:  "}, "instructions is required"),
    ({"instructions": "x" * 3001}, "The task is too long for a Watch job"),
    # Bytes, as the sealed call counts them.
    ({"instructions": "結" * 1001}, "The task is too long for a Watch job"),
])
def test_a_job_the_watch_shouldnt_send_is_refused_without_ending_the_grant(args, detail):
    grant = make_jobs()
    answer = api.watch_jobs.run_watch_job_call(grant, "start_job", args)
    assert answer["ok"] is False and answer["detail"] == detail
    # 403 and 410 tell the Watch its grant is over; these don't.
    assert answer["status"] not in (403, 410)
    assert grant.jobs.server.calls == []


# --- Jobs on the user's other profiles ("for Fam, …") ---------------------------

def test_a_grant_keeps_the_other_profiles_its_jobs_may_run_on(tmp_path):
    started = []
    grant = api.watch_tools.open_watch_grant(
        {"tools": ["start_job"], "job_profiles": ["Fam", "coder", "fam", "current", "writer"]}, profile="Coder",
        path=write_pairing(tmp_path), relay=FakeRelay(), start=started.append, session_api=FakeHermes)
    # The grant's own profile ("current" too) needs no naming; a name counts once.
    assert grant["job_profiles"] == ["Fam", "writer"]
    assert started[0].jobs.profiles == ("Fam", "writer")


def test_a_grant_without_jobs_names_no_profiles(tmp_path):
    # Unread there, as job_options: even a malformed list.
    grant = api.watch_tools.open_watch_grant({"tools": ["web_search"], "job_profiles": ["../fam"]}, profile=None,
                                 path=write_pairing(tmp_path), relay=FakeRelay(), start=lambda g: None,
                                 session_api=FakeHermes)
    assert "job_profiles" not in grant


@pytest.mark.parametrize("value", ["fam", [""], ["../fam"], ["fam", 3], ["x" * 65], ["fam\n"], ["p"] * 33])
def test_job_profiles_that_arent_profile_names_are_refused(tmp_path, value):
    with pytest.raises(api.core.TokenError) as err:
        api.watch_tools.open_watch_grant({"tools": ["start_job"], "job_profiles": value}, profile=None,
                             path=write_pairing(tmp_path), relay=FakeRelay(), start=lambda g: None,
                             session_api=FakeHermes)
    assert err.value.status == 400


def test_a_job_for_a_listed_profile_runs_there_on_its_own_model(tags, monkeypatch):
    scoped = []
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: scoped.append(profile) or contextlib.nullcontext())
    grant = make_jobs(options={"model": "gpt-5.5"}, profile="coder")
    grant.jobs.profiles = ("Fam",)
    server = grant.jobs.server
    answer = api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": "check the router", "profile": "fam"})
    assert answer["status"] == "started" and answer["profile"] == "Fam"
    assert answer["message"].startswith("The job is running on Fam.")
    [create] = server.methods("session.create")
    assert create == {"cols": 96, "source": "desktop", "title": "check the router", "profile": "Fam"}
    assert scoped == ["Fam"]
    assert tags() == {"st-1": {"kind": "job"}}
    assert api.watch_jobs.run_watch_job_call(grant, "list_jobs", {})["job_1"].endswith("; profile=Fam")
    server.emit("rt-1", "message.complete", {"text": "Router is fine", "status": "complete"})
    [item] = news(grant)["news"]
    assert (item["status"], item["profile"]) == ("finished", "Fam")


def test_naming_the_calls_own_profile_runs_the_job_as_usual():
    grant = make_jobs(options={"model": "gpt-5.5"}, profile="coder")
    answer = api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": "check the router", "profile": "Coder"})
    assert answer["status"] == "started" and "profile" not in answer
    [create] = grant.jobs.server.methods("session.create")
    assert (create["profile"], create["model"]) == ("coder", "gpt-5.5")


def test_a_profile_the_phone_didnt_list_is_never_guessed_at():
    grant = make_jobs(max_jobs=1)
    grant.jobs.profiles = ("Fam",)
    answer = api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": "do it", "profile": "work"})
    assert answer == {"ok": True, "status": "not_started",
                      "message": "I don't know a profile or bot called work, so I didn't start the job."}
    assert grant.jobs.server.calls == []
    # It spent none of the call's jobs.
    assert start(grant)["status"] == "started"


def test_a_hermes_that_names_no_profile_is_trusted_with_the_one_asked_for():
    # As the phone's createSession: only a profile Hermes names is checked.
    grant = make_jobs()
    grant.jobs.profiles = ("Fam",)
    answer = api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": "do it", "profile": "Fam"})
    assert answer["status"] == "started" and answer["profile"] == "Fam"


def test_a_job_hermes_lands_on_another_profile_is_refused_and_closed():
    server = FakeHermes()
    server.created_profile = "default"
    grant = make_jobs(server=server)
    grant.jobs.profiles = ("Fam",)
    answer = api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": "do it", "profile": "Fam"})
    assert answer["status"] == "not_started"
    assert answer["message"] == "The job couldn't start: it landed on default instead of Fam"
    assert server.methods("prompt.submit") == []
    assert server.methods("session.close") == [{"session_id": "rt-1"}]


def test_a_call_starts_no_more_jobs_than_the_user_allows():
    grant = make_jobs(max_jobs=2)
    server = grant.jobs.server
    start(grant)
    server.emit("rt-1", "message.complete", {"text": "done", "status": "complete"})
    start(grant)
    answer = start(grant)
    assert answer["status"] == "not_started"
    assert answer["message"].startswith("This call has started 2 jobs, the most the user allows per call.")
    assert len(server.methods("session.create")) == 2


def test_a_renewed_grants_jobs_never_reuse_the_last_grants_ids():
    first, second = make_jobs(), make_jobs()
    assert start(first)["job_id"] == "watch-1"
    assert start(second)["job_id"] == "watch-2"
    assert api.watch_jobs.run_watch_job_call(second, "cancel_job", {"job_id": "watch-1"}) == {
        "ok": True, "message": "There are no background jobs to cancel."}
    assert first.jobs.jobs["watch-1"].status != "cancelled"


class RenewingRelay(FakeRelay):
    """Gives each grant its own id, as the relay does."""

    def __init__(self):
        super().__init__()
        self.ids = iter(c * 22 for c in "ABCDEFGH")

    def __call__(self, url, method, credential, payload, timeout):
        if method == "POST" and url.endswith("/v1/watch-tools/grants"):
            self.requests.append({"url": url, "method": method, "payload": payload})
            return 201, {"grant_id": next(self.ids), "expires_at": "2026-10-07T12:00:00.000Z"}
        return super().__call__(url, method, credential, payload, timeout)


def open_jobs_grant(tmp_path, server, relay, profile="coder", started=None, ticket_home=None, **extra):
    started = [] if started is None else started
    answer = api.watch_tools.open_watch_grant({"tools": ["web_search", "start_job"], "max_jobs": 3, **extra}, profile=profile,
                                  ticket_home=ticket_home, path=write_pairing(tmp_path), relay=relay,
                                  start=started.append, session_api=lambda: server)
    return answer, api.watch_tools._watch_grants.get(answer["grant_id"])


def test_a_renewal_carries_the_last_grants_jobs_and_their_news(tmp_path):
    server, relay = FakeHermes(), RenewingRelay()
    first, old = open_jobs_grant(tmp_path, server, relay)
    assert "jobs_carried_from" not in first
    assert start(old)["job_id"] == "watch-1"
    server.ask_approval("rt-1")
    assert news(old)["news"][0]["status"] == "needs_approval"
    renewed, new = open_jobs_grant(tmp_path, server, relay, carry_jobs_from=old.grant_id, max_jobs=4)
    assert renewed["jobs_carried_from"] == old.grant_id
    assert new.jobs is old.jobs and new.jobs.grant is new
    assert new.jobs.max_jobs == 4
    # The approval already told isn't told again; the new grant answers it,
    # lists the job, and hears it finish.
    assert news(new)["news"] == []
    assert api.watch_jobs.run_watch_job_call(new, "answer_approval", {"job_id": "watch-1", "request_id": "appr-1",
                                                            "choice": "once"})["status"] == "approved"
    assert "watch-1" in api.watch_jobs.run_watch_job_call(new, "list_jobs", {})["job_1"]
    # The old grant closing (the Watch lets it go) leaves the jobs running.
    assert api.watch_tools._close_watch_grant_here(old)
    assert not new.jobs.ended
    server.emit("rt-1", "message.complete", {"text": "All green", "status": "complete"})
    [item] = news(new)["news"]
    assert (item["job_id"], item["status"], item["result"]) == ("watch-1", "finished", "All green")
    # The cap counts across the call: one started, three more.
    for _ in range(2):
        start(new)
    assert start(new)["status"] == "started"
    assert start(new)["message"].startswith("This call has started 4 jobs")
    assert api.watch_tools._close_watch_grant_here(new)
    assert new.jobs.ended


@pytest.mark.parametrize("case", ["other profile", "closed", "unknown", "already carried", "no jobs"])
def test_only_an_open_grant_of_the_same_profile_with_its_own_jobs_is_carried(tmp_path, case):
    server, relay = FakeHermes(), RenewingRelay()
    _, old = open_jobs_grant(tmp_path, server, relay)
    start(old)
    carry = old.grant_id
    profile = "coder"
    if case == "other profile":
        profile = "writer"
    elif case == "closed":
        api.watch_tools._close_watch_grant_here(old)
    elif case == "unknown":
        carry = "Z" * 22
    elif case == "already carried":
        open_jobs_grant(tmp_path, server, relay, carry_jobs_from=old.grant_id)
    elif case == "no jobs":
        old.jobs = None
    renewed, new = open_jobs_grant(tmp_path, server, relay, profile=profile, carry_jobs_from=carry)
    assert "jobs_carried_from" not in renewed
    assert new.jobs is not None and new.jobs.jobs == {}
    if case == "other profile":
        assert old.jobs.grant is old


def test_a_renewal_without_a_cap_options_or_profiles_keeps_the_calls(tmp_path):
    server, relay = FakeHermes(), RenewingRelay()
    _, old = open_jobs_grant(tmp_path, server, relay, job_options={"reasoning_effort": "low"}, job_profiles=["fam"])
    renewed = api.watch_tools.open_watch_grant({"tools": ["start_job"], "carry_jobs_from": old.grant_id}, profile="coder",
                                   path=write_pairing(tmp_path), relay=relay, start=lambda g: None,
                                   session_api=lambda: server)
    assert (renewed["jobs_carried_from"], renewed["max_jobs"], renewed["job_profiles"]) == (old.grant_id, 3, ["fam"])
    assert (old.jobs.max_jobs, old.jobs.options) == (3, {"reasoning_effort": "low"})


def test_a_renewal_naming_profiles_replaces_the_calls(tmp_path):
    server, relay = FakeHermes(), RenewingRelay()
    _, old = open_jobs_grant(tmp_path, server, relay, job_profiles=["fam"])
    renewed, new = open_jobs_grant(tmp_path, server, relay, carry_jobs_from=old.grant_id, job_profiles=["work"])
    assert renewed["job_profiles"] == ["work"]
    assert new.jobs.profiles == ("work",)


# --- A native ticket's grant stays on the ticket's home ------------------------

def fake_profile_dirs(monkeypatch, root):
    """hermes_cli.profiles.get_profile_dir over ``root``, as Hermes resolves names."""
    module = types.ModuleType("hermes_cli.profiles")
    def get_profile_dir(name):
        canon = name.strip().lower()
        if canon == "nope":
            raise ValueError("no such profile")
        return root if canon == "default" else root / "profiles" / canon
    module.get_profile_dir = get_profile_dir
    package = sys.modules.get("hermes_cli") or types.ModuleType("hermes_cli")
    monkeypatch.setitem(sys.modules, "hermes_cli", package)
    monkeypatch.setitem(sys.modules, "hermes_cli.profiles", module)
    monkeypatch.setattr(package, "profiles", module, raising=False)
    for name in ("coder", "fam"):
        (root / "profiles" / name).mkdir(parents=True, exist_ok=True)
    # The request is scoped to coder (_run_scoped).
    constants = sys.modules.get("hermes_constants") or types.ModuleType("hermes_constants")
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.setattr(constants, "get_hermes_home", lambda: root / "profiles" / "coder", raising=False)
    return root / "profiles" / "coder"


def test_a_ticket_names_only_profiles_on_its_own_home(tmp_path, monkeypatch):
    coder = fake_profile_dirs(monkeypatch, tmp_path / "hermes")
    assert api.watch_jobs._clean_job_profiles(["Fam", "default"], own="coder", ticket_home=str(coder)) == ()
    assert api.watch_jobs._clean_job_profiles(["Fam"], own="coder", ticket_home="") == ()
    # An alias of the ticket's own home stays.
    assert api.watch_jobs._clean_job_profiles(["CODER2"], own="writer", ticket_home=str(tmp_path / "hermes" / "profiles" / "coder2")) == ("CODER2",)
    assert api.watch_jobs._clean_job_profiles(["Fam"], own="coder") == ("Fam",)
    # A name this Hermes can't place is on no home.
    assert api.watch_jobs._clean_job_profiles(["nope"], own="coder", ticket_home=str(coder)) == ()


@pytest.mark.parametrize("stamp, home", [(None, ""), ("coder", ""), ({}, ""), ({"profile_id": 3}, ""),
                                          ({"profile_id": "/h/coder"}, "/h/coder"), ({"profile_id": "Fam"}, "fam"),
                                          ({"profile_id": "nope"}, "")])
def test_a_ticket_stamp_this_plugin_cant_read_names_nothing(tmp_path, monkeypatch, stamp, home):
    fake_profile_dirs(monkeypatch, tmp_path / "hermes")
    if home == "fam":
        # A profile name, placed as Hermes places it.
        home = str(tmp_path / "hermes" / "profiles" / "fam")
    request = types.SimpleNamespace(state=types.SimpleNamespace(native_http_principal=stamp))
    assert api.core._native_ticket_home(request) == home
    assert api.core._native_ticket_home(types.SimpleNamespace(state=types.SimpleNamespace())) is None


@pytest.mark.parametrize("ticket", ["fam", ""])
@pytest.mark.parametrize("tools", [["web_search", "start_job"], ["web_search", "find_chat", "recall_memory"]])
def test_a_ticket_cant_open_a_grant_for_a_profile_that_isnt_its_home(tmp_path, monkeypatch, ticket, tools):
    fake_profile_dirs(monkeypatch, tmp_path / "hermes")
    home = str(tmp_path / "hermes" / "profiles" / ticket) if ticket else ""
    with pytest.raises(api.core.TokenError) as err:
        api.watch_tools.open_watch_grant({"tools": tools, "max_jobs": 3}, profile="coder", ticket_home=home,
                             path=write_pairing(tmp_path), relay=FakeRelay(), start=lambda g: None,
                             session_api=FakeHermes)
    assert err.value.status == 403


def test_a_tickets_own_home_is_its_request_profile_not_the_ambient_one(tmp_path, monkeypatch):
    fake_profile_dirs(monkeypatch, tmp_path / "hermes")
    fam = str(tmp_path / "hermes" / "profiles" / "fam")
    # The ambient home is coder's; the request names Fam, the ticket's home.
    grant = api.watch_tools.open_watch_grant({"tools": ["web_search"]}, profile="Fam", ticket_home=fam,
                                 path=write_pairing(tmp_path), relay=FakeRelay(), start=lambda g: None,
                                 session_api=FakeHermes)
    assert grant["tools"] == ["web_search"]
    # No profile named: the ambient (launch) home, coder's, isn't Fam.
    with pytest.raises(api.core.TokenError):
        api.watch_tools.open_watch_grant({"tools": ["web_search"]}, profile=None, ticket_home=fam,
                             path=write_pairing(tmp_path), relay=FakeRelay(), start=lambda g: None,
                             session_api=FakeHermes)


def test_a_ticket_revokes_only_its_own_homes_grants(tmp_path, monkeypatch):
    coder = fake_profile_dirs(monkeypatch, tmp_path / "hermes")
    _, grant = open_jobs_grant(tmp_path, FakeHermes(), RenewingRelay())
    told = []
    with pytest.raises(api.core.TokenError) as err:
        api.watch_tools.revoke_watch_grant({"grant_id": grant.grant_id}, profile="coder",
                               ticket_home=str(tmp_path / "hermes" / "profiles" / "fam"), tell_relay=lambda *a: told.append(a))
    assert err.value.status == 403 and not grant.closed.is_set()
    assert api.watch_tools.revoke_watch_grant({"grant_id": grant.grant_id}, profile="coder", ticket_home=str(coder),
                                  tell_relay=lambda *a: told.append(a)) == {"revoked": True}


def test_a_tickets_renewal_doesnt_carry_an_owner_grants_other_homes(tmp_path, monkeypatch):
    coder = fake_profile_dirs(monkeypatch, tmp_path / "hermes")
    server, relay = FakeHermes(), RenewingRelay()
    # The owner's grant may run jobs on Fam.
    _, old = open_jobs_grant(tmp_path, server, relay, job_profiles=["fam"])
    start(old)
    renewed = api.watch_tools.open_watch_grant({"tools": ["start_job"], "carry_jobs_from": old.grant_id}, profile="coder",
                                   ticket_home=str(coder), path=write_pairing(tmp_path), relay=relay,
                                   start=lambda g: None, session_api=lambda: server)
    new = api.watch_tools._watch_grants.get(renewed["grant_id"])
    assert "jobs_carried_from" not in renewed and renewed["job_profiles"] == []
    assert new.jobs is not old.jobs and new.jobs.jobs == {} and new.jobs.profiles == ()
    assert old.jobs.grant is old and old.jobs.profiles == ("fam",)


def test_a_tickets_renewal_doesnt_carry_a_job_already_running_on_another_home(tmp_path, monkeypatch):
    coder = fake_profile_dirs(monkeypatch, tmp_path / "hermes")
    server, relay = FakeHermes(), RenewingRelay()
    _, old = open_jobs_grant(tmp_path, server, relay)
    start(old)
    # A job an earlier renewal's profiles let it run on Fam.
    next(iter(old.jobs.jobs.values())).profile = "fam"
    renewed, _ = open_jobs_grant(tmp_path, server, relay, carry_jobs_from=old.grant_id, job_profiles=[],
                                 ticket_home=str(coder))
    assert "jobs_carried_from" not in renewed


def test_a_tickets_renewal_carries_jobs_on_its_own_home(tmp_path, monkeypatch):
    coder = fake_profile_dirs(monkeypatch, tmp_path / "hermes")
    server, relay = FakeHermes(), RenewingRelay()
    _, old = open_jobs_grant(tmp_path, server, relay, ticket_home=str(coder))
    start(old)
    renewed, new = open_jobs_grant(tmp_path, server, relay, carry_jobs_from=old.grant_id, ticket_home=str(coder))
    assert renewed["jobs_carried_from"] == old.grant_id and new.jobs is old.jobs


@pytest.mark.parametrize("value", [7, "", "not a grant id", ["A" * 22]])
def test_carry_jobs_from_must_be_a_grant_id(tmp_path, value):
    with pytest.raises(api.core.TokenError) as err:
        open_jobs_grant(tmp_path, FakeHermes(), RenewingRelay(), carry_jobs_from=value)
    assert err.value.status == 400


def test_a_renewal_that_cant_start_answering_gives_the_jobs_back(tmp_path):
    server, relay = FakeHermes(), RenewingRelay()
    _, old = open_jobs_grant(tmp_path, server, relay)
    start(old)
    jobs = old.jobs

    def broken(grant):
        raise RuntimeError("no thread to spare")

    with pytest.raises(api.core.TokenError):
        api.watch_tools.open_watch_grant({"tools": ["start_job"], "carry_jobs_from": old.grant_id}, profile="coder",
                             path=write_pairing(tmp_path), relay=relay, start=broken, session_api=lambda: server)
    assert jobs.grant is old and not jobs.ended
    assert news(old)["running"] == 1


def test_three_jobs_run_at_once():
    grant = make_jobs(max_jobs=10)
    for _ in range(3):
        assert start(grant)["status"] == "started"
    answer = start(grant)
    assert answer == {"ok": True, "status": "not_started",
                      "message": "You already have 3 background jobs running. Cancel them before starting another."}
    # The refused start didn't spend one of the call's jobs.
    assert grant.jobs.started == 3


def test_a_grant_carries_only_the_job_tools_asked_for(tmp_path):
    grant = api.watch_tools.open_watch_grant({"tools": ["list_jobs"]}, profile=None, path=write_pairing(tmp_path),
                                 relay=FakeRelay(), start=lambda g: None, session_api=FakeHermes)
    # Corrections come with the tools that start or stop jobs, not with a list.
    assert grant["tools"] == ["list_jobs", "job_news", "answer_approval"]


def test_a_job_hermes_refuses_to_start_is_reported_and_its_session_closed():
    grant = make_jobs()
    server = grant.jobs.server
    server.fail["prompt.submit"] = "model not configured"
    answer = start(grant)
    assert answer == {"ok": True, "status": "not_started", "title": "Check the build logs",
                      "message": "The job couldn't start: model not configured"}
    assert server.methods("session.close") == [{"session_id": "rt-1"}]
    # Told in the answer: no news later.
    assert news(grant)["news"] == []
    # Nothing ran, so it didn't spend one of the call's jobs.
    assert grant.jobs.started == 0


def test_a_job_cancelled_while_it_starts_never_gets_its_prompt():
    grant = make_jobs()
    server = grant.jobs.server
    server.on_create = lambda: api.watch_jobs.run_watch_job_call(grant, "cancel_job", {})
    answer = start(grant)
    assert answer["status"] == "not_started"
    assert answer["message"] == "Check the build logs was cancelled before it started."
    assert server.methods("prompt.submit") == []
    assert server.methods("session.close") == [{"session_id": "rt-1"}]


def test_a_slow_hermes_method_is_answered_through_the_transport():
    grant = make_jobs()
    grant.jobs.server.slow.add("session.create")
    assert start(grant)["status"] == "started"


def test_a_method_hermes_never_answers_times_out(monkeypatch):
    grant = make_jobs()
    server = grant.jobs.server
    server.dispatch = lambda req, transport=None: None
    with pytest.raises(api.watch_jobs.WatchJobError, match="session.create timed out"):
        grant.jobs.rpc("session.create", {}, timeout=0.05)
    assert grant.jobs._waiters == {}


# --- News ----------------------------------------------------------------------

def test_a_finished_jobs_result_is_news_once():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.emit("rt-1", "message.complete", {"text": "  All green.  ", "status": "complete"})
    assert news(grant) == {"ok": True, "news": [{"job_id": "watch-1", "title": "Check the build logs",
                                                 "status": "finished", "session_id": "st-1", "result": "All green."}],
                           "running": 0, "more": False, "approvals": []}
    assert news(grant)["news"] == []


def test_job_news_waits_for_a_job_to_settle():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    threading.Timer(0.2, server.emit, args=("rt-1", "message.complete", {"text": "Done", "status": "complete"})).start()
    began = time.monotonic()
    answer = news(grant, wait_s=10)
    assert [item["result"] for item in answer["news"]] == ["Done"]
    assert 0.1 < time.monotonic() - began < 5


def test_job_news_returns_at_once_when_nothing_runs_and_at_its_wait_otherwise():
    grant = make_jobs()
    began = time.monotonic()
    assert news(grant, wait_s=10) == {"ok": True, "news": [], "running": 0, "more": False, "approvals": []}
    start(grant)
    assert news(grant, wait_s=0) == {"ok": True, "news": [], "running": 1, "more": False, "approvals": []}
    assert time.monotonic() - began < 1


def test_a_failed_or_interrupted_turn_settles_the_job():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    start(grant, "Second")
    server.emit("rt-1", "message.complete", {"text": "", "status": "error", "error": "provider overloaded"})
    server.emit("rt-2", "message.complete", {"text": "partial", "status": "interrupted"})
    items = {item["job_id"]: item for item in news(grant)["news"]}
    assert (items["watch-1"]["status"], items["watch-1"]["error"]) == ("failed", "provider overloaded")
    assert items["watch-2"]["status"] == "cancelled" and "result" not in items["watch-2"]


def test_a_session_error_fails_its_job():
    grant = make_jobs()
    start(grant)
    grant.jobs.server.emit("rt-1", "error", {"message": "agent init failed"})
    [item] = news(grant)["news"]
    assert (item["status"], item["error"]) == ("failed", "agent init failed")


def test_events_of_other_sessions_are_ignored():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server._sessions["rt-9"] = {"transport": grant.jobs.transport}
    server.emit("rt-9", "message.complete", {"text": "not ours", "status": "complete"})
    grant.jobs.transport.write("garbage")
    grant.jobs.transport.write({"method": "event", "params": "garbage"})
    assert news(grant)["news"] == []


def test_more_news_than_one_answer_holds_waits_for_the_next_call():
    grant = make_jobs()
    server = grant.jobs.server
    for i in range(3):
        start(grant, f"Job {i}")
        server.emit(f"rt-{i + 1}", "message.complete", {"text": "結果" * 3_000, "status": "complete"})
    first = news(grant)
    assert first["more"] is True and 1 <= len(first["news"]) < 3
    second = news(grant)
    told = first["news"] + second["news"] + (news(grant)["news"] if second["more"] else [])
    assert sorted(item["job_id"] for item in told) == ["watch-1", "watch-2", "watch-3"]
    # Each result was cut to fit, and each answer fits the relay's bound sealed.
    for item in told:
        assert item["result"].endswith("\n[…]")
        assert len(item["result"].encode()) <= api.watch_jobs.WATCH_JOB_RESULT_BYTES
    for answer in (first, second):
        sealed = api.watch_tools.seal_watch_tool(grant.result_key, "result", GRANT_ID, b64u(bytes(16)), answer)
        assert len(sealed["ct"]) <= api.watch_tools.WATCH_MAX_RESULT_CT_CHARS


def test_any_mix_of_long_results_and_approvals_fits_the_relays_bound_sealed():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant, "Job 1")
    # Quotes and control characters take two to six bytes each as JSON.
    server.emit("rt-1", "message.complete", {"text": '"\x01' * 3_000, "status": "complete"})
    for n in (2, 3, 4):
        start(grant, f"Job {n}")
        server._sessions[f"rt-{n}"]["transport"].write({
            "jsonrpc": "2.0", "id": f"srq-{n}", "method": "approval",
            "params": {"session_id": f"rt-{n}", "request_id": "\x02" * 200, "command": "\x03" * 3_000,
                       "description": "\x04" * 900, "choices": ["once", "deny"]},
        })
    told, answers = [], 0
    while True:
        answer = news(grant)
        answers += 1
        sealed = api.watch_tools.seal_watch_tool(grant.result_key, "result", GRANT_ID, b64u(bytes(16)), answer)
        assert len(sealed["ct"]) <= api.watch_tools.WATCH_MAX_RESULT_CT_CHARS
        told += answer["news"]
        if not answer["more"]:
            break
        assert answers < 5
    assert sorted(item["job_id"] for item in told) == ["watch-1", "watch-2", "watch-3", "watch-4"]
    assert all(item["status"] == "needs_approval" for item in told if item["job_id"] != "watch-1")
    assert all("approval" in item for item in told if item["job_id"] != "watch-1")
    assert next(item for item in told if item["job_id"] == "watch-1")["result"].endswith("\n[…]")


def test_more_counts_approval_requests_not_yet_told(monkeypatch):
    grant = make_jobs()
    server = grant.jobs.server
    for n in (1, 2):
        start(grant, f"Job {n}")
        server.ask_approval(f"rt-{n}", request_id=f"appr-{n}", server_id=f"srq-{n}")
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_ANSWER_BYTES", 450)
    first = news(grant)
    assert (len(first["news"]), first["more"]) == (1, True)
    second = news(grant)
    assert (len(second["news"]), second["more"]) == (1, False)


def test_an_item_too_large_for_any_answer_still_tells_its_status(monkeypatch):
    grant = make_jobs()
    start(grant)
    grant.jobs.server.emit("rt-1", "message.complete", {"text": "done " * 100, "status": "complete"})
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_ANSWER_BYTES", 200)
    answer = news(grant)
    assert answer["news"] == [{"job_id": "watch-1", "title": "Check the build logs", "status": "finished"}]
    assert answer["more"] is False


def test_an_approval_request_without_ids_is_still_told_once():
    grant = make_jobs()
    start(grant)
    grant.jobs.server.ask_approval("rt-1", request_id="", server_id="")
    [item] = news(grant)["news"]
    assert item["status"] == "needs_approval" and item["approval"]["request_id"] == ""
    assert news(grant)["news"] == []


@pytest.mark.parametrize("wait_s, expected", [(True, 15.0), (2.5, 2.5), (10 ** 400, 15.0), (-1, 15.0), ("3", 15.0)])
def test_job_news_reads_its_wait_as_a_number_of_seconds(monkeypatch, wait_s, expected):
    grant = make_jobs()
    waits = []
    monkeypatch.setattr(api.watch_jobs.time, "monotonic", lambda: 0.0)

    class Changed:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wait(self, timeout):
            waits.append(timeout)
            grant.jobs.ended = True

    start(grant)
    monkeypatch.setattr(grant.jobs, "changed", Changed())
    grant.jobs.news({"wait_s": wait_s})
    assert waits == [min(expected, 1.0)]


def test_a_long_ascii_result_is_cut_at_the_phones_length():
    text = "a" * 7_000
    assert api.watch_jobs._clip_job_result(text) == "a" * 6_000 + "\n[…]"
    assert api.watch_jobs._clip_job_result("short") == "short"
    # Cut by length and by size, it's marked once.
    assert api.watch_jobs._clip_job_result("😀" * 7_000).count("[…]") == 1


@pytest.mark.parametrize("limit", range(2, 14))
def test_a_clip_never_takes_more_than_its_limit(limit):
    clipped = api.watch_jobs._json_clip("abcdefghijklmnop", limit)
    assert api.watch_jobs._json_bytes(clipped) <= limit
    assert clipped.endswith("\n[…]") or limit < 9


def test_a_start_that_breaks_unexpectedly_says_why(monkeypatch):
    grant = make_jobs()

    def broken(job, instructions):
        raise RuntimeError("boom")

    monkeypatch.setattr(grant.jobs, "_start_session", broken)
    answer = start(grant)
    assert (answer["status"], answer["message"]) == ("not_started", "The job couldn't start: RuntimeError")


# --- Approvals -------------------------------------------------------------------

def test_an_event_form_approval_request_is_job_news():
    grant = make_jobs()
    start(grant)
    grant.jobs.server.emit("rt-1", "approval.request",
                           {"request_id": "appr-event", "command": "rm -rf build",
                            "description": "Delete the build folder"})
    [item] = news(grant)["news"]
    assert item["status"] == "needs_approval"
    assert item["approval"]["request_id"] == "appr-event"


def test_an_approval_request_is_news_once_and_approving_it_answers_hermes():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.ask_approval("rt-1")
    [item] = news(grant)["news"]
    assert item["status"] == "needs_approval"
    fingerprint = item["approval"].pop("fingerprint")
    assert item["approval"] == {"request_id": "appr-1", "command": "rm -rf build",
                                "description": "Delete the build folder", "cut": False}
    # Told once, but listed as open on every answer until it settles.
    again = news(grant)
    assert again["news"] == [] and again["approvals"] == [{"job_id": "watch-1", "request_id": "appr-1",
                                                           "fingerprint": fingerprint}]
    answer = api.watch_jobs.run_watch_job_call(grant, "answer_approval",
                                    {"job_id": "watch-1", "request_id": "appr-1", "choice": "once"})
    assert answer == {"ok": True, "status": "approved", "job_id": "watch-1"}
    assert news(grant)["approvals"] == []
    assert server.methods("approval.respond") == [{"session_id": "rt-1", "choice": "once", "request_id": "appr-1"}]
    assert grant.jobs.jobs["watch-1"].status == "running"
    # A second request is news again.
    server.ask_approval("rt-1", request_id="appr-2", server_id="srq-2")
    assert news(grant)["news"][0]["approval"]["request_id"] == "appr-2"


def answer(grant, choice="once", **args):
    return api.watch_jobs.run_watch_job_call(grant, "answer_approval", {"job_id": "watch-1", "choice": choice, **args})


def test_an_approval_without_an_id_is_answered_only_for_the_command_the_watch_showed():
    # hermes-conduit-notifier#232 N7-3: with no request_id Hermes answers its
    # oldest pending request, so the Watch's card names the command it showed.
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.emit("rt-1", "approval.request", {"command": "ls build", "description": "List the build folder"})
    [shown] = news(grant)["news"]
    assert shown["approval"]["request_id"] == ""
    # Another request takes its place before the answer arrives.
    server.emit("rt-1", "approval.request", {"command": "rm -rf ~", "description": "Delete everything"})
    changed = answer(grant, request_id="", fingerprint=shown["approval"]["fingerprint"])
    assert changed["status"] == "changed"
    assert server.methods("approval.respond") == []
    # The new request is news, with its own fingerprint.
    [current] = news(grant)["news"]
    assert current["approval"]["command"] == "rm -rf ~"
    assert current["approval"]["fingerprint"] != shown["approval"]["fingerprint"]
    assert answer(grant, "deny", request_id="", fingerprint=current["approval"]["fingerprint"])["status"] == "denied"
    assert server.methods("approval.respond") == [{"session_id": "rt-1", "choice": "deny"}]


def test_an_approval_without_an_id_needs_the_watchs_fingerprint():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.ask_approval("rt-1", request_id="", server_id="srq-1")
    news(grant)
    refused = answer(grant, request_id="")
    assert (refused["ok"], refused["status"]) == (False, 400)
    assert server.methods("approval.respond") == []


def test_a_same_command_asked_again_under_a_new_server_request_is_news_again():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.ask_approval("rt-1", request_id="", server_id="srq-1")
    [first] = news(grant)["news"]
    server.ask_approval("rt-1", request_id="", server_id="srq-2")
    [second] = news(grant)["news"]
    assert first["approval"]["fingerprint"] != second["approval"]["fingerprint"]
    assert answer(grant, request_id="", fingerprint=first["approval"]["fingerprint"])["status"] == "changed"
    assert answer(grant, request_id="", fingerprint=second["approval"]["fingerprint"])["status"] == "approved"


def test_a_request_changed_under_the_same_id_is_news_again():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.ask_approval("rt-1", request_id="appr-1", server_id="srq-1")
    assert [item["approval"]["command"] for item in news(grant)["news"]] == ["rm -rf build"]
    server.ask_approval("rt-1", request_id="appr-1", server_id="srq-1", command="rm -rf ~")
    assert [item["approval"]["command"] for item in news(grant)["news"]] == ["rm -rf ~"]


def test_a_second_answer_while_one_is_on_its_way_isnt_sent():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.emit("rt-1", "approval.request", {"command": "ls build", "description": "List"})
    [item] = news(grant)["news"]
    fingerprint = item["approval"]["fingerprint"]
    seconds = []
    rpc = grant.jobs.rpc

    def answering(method, params, *rest, **kw):
        if method == "approval.respond":
            seconds.append(answer(grant, "once", request_id="", fingerprint=fingerprint))
        return rpc(method, params, *rest, **kw)

    grant.jobs.rpc = answering
    assert answer(grant, "deny", request_id="", fingerprint=fingerprint)["status"] == "denied"
    assert [second["status"] for second in seconds] == ["not_pending"]
    assert server.methods("approval.respond") == [{"session_id": "rt-1", "choice": "deny"}]
    assert grant.jobs.jobs["watch-1"].approval_answering is False


def test_two_long_commands_cut_alike_have_different_fingerprints():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.emit("rt-1", "approval.request", {"command": "x" * 2_100 + "a", "description": "Run it"})
    [first] = news(grant)["news"]
    server.emit("rt-1", "approval.request", {"command": "x" * 2_100 + "b", "description": "Run it"})
    [second] = news(grant)["news"]
    assert first["approval"]["command"] == second["approval"]["command"]
    assert first["approval"]["fingerprint"] != second["approval"]["fingerprint"]
    assert answer(grant, "deny", request_id="", fingerprint=first["approval"]["fingerprint"])["status"] == "changed"


def test_an_approval_with_an_id_keeps_working_without_a_fingerprint():
    grant = make_jobs()
    start(grant)
    grant.jobs.server.ask_approval("rt-1")
    [item] = news(grant)["news"]
    assert answer(grant, request_id="appr-1")["status"] == "approved"
    grant.jobs.server.ask_approval("rt-1", request_id="appr-2", server_id="srq-2")
    news(grant)
    # A fingerprint that no longer matches still holds the answer back.
    assert answer(grant, request_id="appr-2", fingerprint=item["approval"]["fingerprint"])["status"] == "changed"


@pytest.mark.parametrize("command", ["x" * 2_001, "😀" * 2_000])
def test_a_command_not_shown_whole_can_only_be_denied(command):
    grant = make_jobs()
    start(grant)
    server = grant.jobs.server
    server.ask_approval("rt-1", command=command)
    [item] = news(grant)["news"]
    assert item["approval"]["cut"] is True
    assert item["approval"]["command"] != command
    assert api.watch_jobs._json_bytes(item["approval"]["command"]) <= api.watch_jobs.WATCH_JOB_COMMAND_BYTES
    answer = api.watch_jobs.run_watch_job_call(grant, "answer_approval",
                                    {"job_id": "watch-1", "request_id": "appr-1", "choice": "once"})
    assert (answer["ok"], answer["status"]) == (False, 400)
    assert server.methods("approval.respond") == []
    denied = api.watch_jobs.run_watch_job_call(grant, "answer_approval",
                                    {"job_id": "watch-1", "request_id": "appr-1", "choice": "deny"})
    assert denied["status"] == "denied"


@pytest.mark.parametrize("command", ["", "   ", None, ["rm", "-rf", "build"]])
def test_an_approval_with_no_command_to_show_can_only_be_denied(command):
    grant = make_jobs()
    start(grant)
    server = grant.jobs.server
    server.ask_approval("rt-1", command=command)
    [item] = news(grant)["news"]
    assert item["approval"]["cut"] is True
    answer = api.watch_jobs.run_watch_job_call(grant, "answer_approval",
                                    {"job_id": "watch-1", "request_id": "appr-1", "choice": "once"})
    assert (answer["ok"], answer["status"]) == (False, 400)
    assert server.methods("approval.respond") == []


@pytest.mark.parametrize("choice", ["session", "always", "", "yes"])
def test_the_watch_can_only_approve_once_or_deny(choice):
    grant = make_jobs()
    start(grant)
    grant.jobs.server.ask_approval("rt-1")
    answer = api.watch_jobs.run_watch_job_call(grant, "answer_approval",
                                    {"job_id": "watch-1", "request_id": "appr-1", "choice": choice})
    assert (answer["ok"], answer["status"]) == (False, 400)
    assert grant.jobs.server.methods("approval.respond") == []


def test_an_answer_for_a_replaced_or_settled_request_isnt_sent():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.ask_approval("rt-1", request_id="appr-2")
    for args in ({"job_id": "watch-1", "request_id": "appr-1", "choice": "once"},
                 {"job_id": "watch-1", "choice": "once"},
                 {"job_id": "watch-7", "request_id": "appr-2", "choice": "once"}):
        assert api.watch_jobs.run_watch_job_call(grant, "answer_approval", args)["status"] == "not_pending"
    assert server.methods("approval.respond") == []


def test_an_approval_answered_elsewhere_or_timed_out_is_withdrawn():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    start(grant, "Second")
    server.ask_approval("rt-1", server_id="srq-1")
    server.ask_approval("rt-2", request_id="appr-9", server_id="srq-9")
    server.emit("rt-1", "request.cancel", {"id": "srq-other", "method": "approval", "reason": "resolved"})
    assert grant.jobs.jobs["watch-1"].status == "needs_approval"
    server.emit("rt-1", "request.cancel", {"id": "srq-1", "method": "approval", "reason": "timeout"})
    server.emit("rt-2", "approval.cancelled", {"session_id": "rt-2", "stored_session_id": "st-2", "reason": "interrupt",
                                               "cancelled_count": 1, "request_ids": ["appr-9"]})
    assert [job.status for job in grant.jobs.jobs.values()] == ["running", "running"]
    assert news(grant)["news"] == []


@pytest.mark.parametrize("resolved", [0, None, "1"])
def test_hermes_resolving_nothing_reads_as_not_pending(resolved):
    grant = make_jobs()
    server = grant.jobs.server
    server.resolved = resolved
    start(grant)
    server.ask_approval("rt-1")
    answer = api.watch_jobs.run_watch_job_call(grant, "answer_approval",
                                    {"job_id": "watch-1", "request_id": "appr-1", "choice": "deny"})
    assert answer["status"] == "not_pending"


# --- Listing and cancelling -----------------------------------------------------

def test_list_jobs_mirrors_the_phones_answer():
    grant = make_jobs()
    server = grant.jobs.server
    assert api.watch_jobs.run_watch_job_call(grant, "list_jobs", {}) == {"ok": True, "summary": "No background jobs are running."}
    start(grant)
    start(grant, "Second")
    server.emit("rt-2", "message.complete", {"text": "ok", "status": "complete"})
    assert api.watch_jobs.run_watch_job_call(grant, "list_jobs", {}) == {
        "ok": True,
        "summary": "Check the build logs is still running. Second has finished.",
        "job_1": "id=watch-1; title=Check the build logs; status=running",
        "job_2": "id=watch-2; title=Second; status=finished",
    }
    news(grant)
    assert "job_2" not in api.watch_jobs.run_watch_job_call(grant, "list_jobs", {})


def test_cancel_interrupts_the_running_jobs_and_says_so_once():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    start(grant, "Second")
    answer = api.watch_jobs.run_watch_job_call(grant, "cancel_job", {})
    assert answer == {"ok": True, "message": "Cancelled 2 background jobs."}
    assert server.methods("session.interrupt") == [{"session_id": "rt-1"}, {"session_id": "rt-2"}]
    server.emit("rt-1", "message.complete", {"text": "", "status": "interrupted"})
    assert news(grant)["news"] == []
    assert api.watch_jobs.run_watch_job_call(grant, "cancel_job", {}) == {"ok": True,
                                                               "message": "There are no background jobs to cancel."}


def test_cancelling_one_job_by_id():
    grant = make_jobs()
    start(grant)
    start(grant, "Second")
    assert api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-2"}) == {"ok": True,
                                                                                 "message": "Second was cancelled."}
    assert [job.status for job in grant.jobs.jobs.values()] == ["running", "cancelled"]


def test_a_cancel_hermes_refuses_leaves_the_job_followed():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.ask_approval("rt-1")
    server.fail["session.interrupt"] = "no such session"
    answer = api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-1"})
    assert answer == {"ok": True, "message": "Couldn't cancel Check the build logs. It may still be running."}
    job = grant.jobs.jobs["watch-1"]
    assert (job.status, job.approval["request_id"], job.outcome_told) == ("needs_approval", "appr-1", False)


def test_a_long_result_is_kept_only_as_long_as_news_can_tell_it():
    grant = make_jobs()
    start(grant)
    grant.jobs.server.emit("rt-1", "message.complete", {"text": "a" * 50_000, "status": "complete"})
    assert len(grant.jobs.jobs["watch-1"].result) == api.watch_jobs.WATCH_JOB_RESULT_CHARS + 1
    [item] = news(grant)["news"]
    assert item["result"] == "a" * api.watch_jobs.WATCH_JOB_RESULT_CHARS + "\n[…]"


def test_a_turn_that_ends_while_its_cancel_is_refused_is_told():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.fail["session.interrupt"] = "no such session"
    dispatch = server.dispatch

    def ending(req, transport=None):
        if req["method"] == "session.interrupt":
            server.emit("rt-1", "message.complete", {"text": "All green", "status": "complete"})
        return dispatch(req, transport)

    server.dispatch = ending
    answer = api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-1"})
    assert answer == {"ok": True, "message": "Couldn't cancel Check the build logs. It may still be running."}
    [item] = news(grant)["news"]
    assert (item["job_id"], item["status"], item["result"]) == ("watch-1", "finished", "All green")
    job = grant.jobs.jobs["watch-1"]
    assert (job.cancelling, job.held_end) == (False, None)


def test_a_cancelled_turns_own_end_reads_as_the_cancel():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    dispatch = server.dispatch

    def ending(req, transport=None):
        if req["method"] == "session.interrupt":
            server.emit("rt-1", "message.complete", {"text": "", "status": "interrupted"})
        return dispatch(req, transport)

    server.dispatch = ending
    assert api.watch_jobs.run_watch_job_call(grant, "cancel_job", {})["message"] == "Cancelled 1 background jobs."
    job = grant.jobs.jobs["watch-1"]
    assert (job.status, job.cancelling, job.held_end) == ("cancelled", False, None)
    assert news(grant)["news"] == []


# --- Ending ----------------------------------------------------------------------

def wait_for(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_when_the_grant_ends_settled_jobs_close_now_and_running_ones_once_they_finish():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    start(grant, "Second")
    server.emit("rt-1", "message.complete", {"text": "done", "status": "complete"})
    assert api.watch_tools._close_watch_grant_here(grant)
    wait_for(lambda: server.methods("session.close") == [{"session_id": "rt-1"}])
    assert not grant.jobs.transport._closed
    # The running job keeps running, and can't be told to the Watch any more.
    assert api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": "more"})["status"] == 410
    server.emit("rt-2", "message.complete", {"text": "late", "status": "complete"})
    wait_for(lambda: {"session_id": "rt-2"} in server.methods("session.close"))
    wait_for(lambda: grant.jobs.transport._closed)


def test_a_session_the_app_joined_is_left_to_the_app():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server._sessions["rt-1"]["transport"] = object()  # Conduit opened the chat: a fan-out now
    grant.jobs.transport.write({"jsonrpc": "2.0", "method": "event", "params": {
        "type": "message.complete", "session_id": "rt-1", "payload": {"text": "done", "status": "complete"}}})
    grant.jobs.end()
    wait_for(lambda: grant.jobs.transport._closed)
    assert server.methods("session.close") == []


def test_job_news_stops_waiting_when_the_grant_ends():
    grant = make_jobs()
    start(grant)
    threading.Timer(0.2, api.watch_tools._close_watch_grant_here, args=(grant,)).start()
    began = time.monotonic()
    assert news(grant, wait_s=10)["news"] == []
    assert time.monotonic() - began < 5


def test_job_news_through_a_carried_grant_stops_waiting_when_that_grant_ends(tmp_path):
    server, relay = FakeHermes(), RenewingRelay()
    _, old = open_jobs_grant(tmp_path, server, relay)
    start(old)
    _, new = open_jobs_grant(tmp_path, server, relay, carry_jobs_from=old.grant_id)
    assert new.jobs is old.jobs
    threading.Timer(0.2, api.watch_tools._close_watch_grant_here, args=(old,)).start()
    began = time.monotonic()
    assert news(old, wait_s=10)["news"] == []
    assert time.monotonic() - began < 5
    assert not new.jobs.ended


# --- Through the relay --------------------------------------------------------------

def test_a_sealed_start_job_runs_and_its_answer_goes_back_sealed():
    grant = make_jobs()
    relay = FakeRelay()
    rid = b64u(bytes(16))
    call = {"rid": rid, **api.watch_tools.seal_watch_tool(grant.call_key, "call", GRANT_ID, rid,
                                               {"tool": "start_job", "args": {"instructions": "Check the build logs"}})}
    assert api.watch_tools.answer_watch_call(grant, call, relay=relay) == "answered"
    [post] = relay.requests
    answer = api.watch_tools.open_watch_tool(grant.result_key, "result", GRANT_ID, rid, post["payload"], max_bytes=64 * 1024)
    assert (answer["status"], answer["job_id"]) == ("started", "watch-1")


def sealed(grant, tool, args, n):
    rid = b64u(bytes([n]) * 16)
    return rid, {"rid": rid, **api.watch_tools.seal_watch_tool(grant.call_key, "call", GRANT_ID, rid, {"tool": tool, "args": args})}


@pytest.mark.parametrize("delivery", ["refused", "raised"])
def test_job_news_that_never_reaches_the_watch_is_sent_again(delivery):
    grant = make_jobs()
    start(grant)
    grant.jobs.server.emit("rt-1", "message.complete", {"text": "All green.", "status": "complete"})

    def lost(url, method, credential, payload, timeout):
        if delivery == "raised":
            raise OSError("relay unreachable")
        return 404, {"error": "unknown_call"}

    _, call = sealed(grant, "job_news", {"wait_s": 0}, 1)
    assert api.watch_tools.answer_watch_call(grant, call, relay=lost) == "gone"
    relay = FakeRelay()
    rid, call = sealed(grant, "job_news", {"wait_s": 0}, 2)
    assert api.watch_tools.answer_watch_call(grant, call, relay=relay) == "answered"
    answer = api.watch_tools.open_watch_tool(grant.result_key, "result", GRANT_ID, rid, relay.requests[0]["payload"],
                                 max_bytes=64 * 1024)
    assert [(item["job_id"], item["result"]) for item in answer["news"]] == [("watch-1", "All green.")]
    # Delivered once, it isn't sent again.
    assert news(grant)["news"] == []


def test_a_start_hermes_is_slow_to_take_is_answered_accepted_and_followed(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_START_ANSWER_S", 0.05)
    grant = make_jobs()
    server = grant.jobs.server
    release = threading.Event()
    server.on_create = lambda: release.wait(5)
    answer = start(grant)
    assert answer == {"ok": True, "status": "accepted", "job_id": "watch-1", "title": "Check the build logs",
                      "message": "The job is starting. Its result will arrive later as a message; don't wait for it."}
    release.set()
    deadline = time.monotonic() + 5
    while grant.jobs.jobs["watch-1"].status == "starting" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert grant.jobs.jobs["watch-1"].status == "running"
    assert news(grant)["news"] == []
    server.emit("rt-1", "message.complete", {"text": "All green.", "status": "complete"})
    assert [item["status"] for item in news(grant)["news"]] == ["finished"]


def test_a_slow_start_that_fails_is_told_as_news(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_START_ANSWER_S", 0.05)
    grant = make_jobs()
    server = grant.jobs.server
    release = threading.Event()
    server.on_create = lambda: release.wait(5)
    server.fail["prompt.submit"] = "model not configured"
    assert start(grant)["status"] == "accepted"
    release.set()
    [item] = news(grant, wait_s=5)["news"]
    assert (item["job_id"], item["status"], item["error"]) == ("watch-1", "failed", "model not configured")
    # The job is failed (and its news out) a moment before the start's thread
    # hands the call's job back, so wait for it as the test above waits.
    deadline = time.monotonic() + 5
    while grant.jobs.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert grant.jobs.started == 0


def test_a_failed_start_whose_answer_is_lost_is_told_as_news():
    grant = make_jobs()
    grant.jobs.server.fail["session.create"] = "no provider"
    _, call = sealed(grant, "start_job", {"instructions": "Check the build logs"}, 3)
    assert api.watch_tools.answer_watch_call(grant, call, relay=lambda *a: (404, {})) == "gone"
    [item] = news(grant)["news"]
    assert (item["status"], item["error"]) == ("failed", "no provider")


def test_a_start_cancelled_first_whose_answer_is_lost_is_told_as_news():
    grant = make_jobs()
    grant.jobs.server.on_create = lambda: api.watch_jobs.run_watch_job_call(grant, "cancel_job", {})
    _, call = sealed(grant, "start_job", {"instructions": "Check the build logs"}, 5)
    assert api.watch_tools.answer_watch_call(grant, call, relay=lambda *a: (404, {})) == "gone"
    [item] = news(grant)["news"]
    assert (item["job_id"], item["status"]) == ("watch-1", "cancelled")
    assert grant.jobs.started == 0


def test_a_cancel_whose_answer_is_lost_is_told_as_news():
    grant = make_jobs()
    start(grant)
    _, call = sealed(grant, "cancel_job", {"job_id": "watch-1"}, 4)
    assert api.watch_tools.answer_watch_call(grant, call, relay=lambda *a: (404, {})) == "gone"
    [item] = news(grant)["news"]
    assert (item["job_id"], item["status"]) == ("watch-1", "cancelled")
    assert news(grant)["news"] == []


# --- Start receipts -------------------------------------------------------------

def sealed_call(grant, tool, args, n):
    rid = b64u(bytes([n]) * 16)
    call = {"rid": rid, **api.watch_tools.seal_watch_tool(
        grant.call_key, "call", grant.grant_id, rid, {"tool": tool, "args": args})}
    return rid, call


def sealed_answer(grant, call, rid, relay=None):
    relay = relay or FakeRelay()
    assert api.watch_tools.answer_watch_call(grant, call, relay=relay) == "answered"
    posts = [r for r in relay.requests if r["method"] == "POST" and r["url"].endswith(f"/results/{rid}")]
    assert len(posts) == 1
    return api.watch_tools.open_watch_tool(grant.result_key, "result", grant.grant_id, rid,
                                           posts[0]["payload"], max_bytes=64 * 1024)


def make_separate_grant(tools, grant_id="K" * 22, secret=bytes(range(1, 33)), max_calls=120):
    grant = api.watch_tools._WatchGrant(grant_id=grant_id, profile=None, tools=tools,
                                        secret=secret, relay_url=RELAY,
                                        credential="install-1.gateway-1.secret",
                                        expires_at=time.monotonic() + 600, max_calls=max_calls)
    grant.jobs = api.watch_jobs._WatchJobs(grant, max_jobs=5, options={}, server=FakeHermes())
    return grant


def test_watch_memory_off_preserves_audio_and_original_grant_start_receipts(tmp_path, monkeypatch):
    scope = "12345678-1234-4234-8234-123456789abc"
    path = write_pairing(tmp_path)
    monkeypatch.setattr(api.core, "_pairing_state_path", lambda: path)
    monkeypatch.setattr(api.watch_audio, "_watch_audio_client_available", lambda: True)
    monkeypatch.setattr(api.watch_audio, "_watch_audio_grant_engines", lambda *a: ["gpt_live"])
    server, started = FakeHermes(), []
    api.watch_tools.open_watch_grant(
        {"tools": ["start_job", "list_jobs", "cancel_job"], "max_jobs": 1, "audio": True,
         "memory_scope": scope, "memory_recall": False}, profile=None,
        relay=lambda *a: (201, {"grant_id": GRANT_ID, "audio": True}), start=started.append,
        start_audio=lambda grant: None, session_api=lambda: server)
    [grant] = started
    rid, request = sealed_call(grant, "start_job", {"instructions": "Check one build"}, 41)
    assert api.watch_tools.answer_watch_call(grant, request, relay=lambda *a: (404, {})) == "gone"
    for n, op in enumerate(("check", "revoke", "check"), 42):
        check_rid, operation = sealed_call(grant, "watch_memory", {"memory_scope": scope, "op": op}, n)
        assert sealed_answer(grant, operation, check_rid)["ok"] is (n != 44)
    assert not grant.closed.is_set() and not grant.audio.stop_requested.is_set()
    lookup_rid, lookup = sealed_call(grant, "list_jobs", {"start_rid": rid}, 45)
    receipt = sealed_answer(grant, lookup, lookup_rid)
    assert (receipt["status"], receipt["start_rid"], receipt["job_id"]) == ("started", rid, "watch-1")
    assert grant.jobs.started == 1 and len(server.methods("prompt.submit")) == 1


def test_a_sealed_list_jobs_looks_up_a_recorded_start_receipt_and_starts_nothing():
    grant = make_jobs()
    rid, call = sealed_call(grant, "start_job", {"instructions": "Check the build logs"}, 21)
    assert sealed_answer(grant, call, rid)["status"] == "started"
    lookup_rid, lookup = sealed_call(grant, "list_jobs", {"start_rid": rid}, 22)
    answer = sealed_answer(grant, lookup, lookup_rid)
    assert answer == {"ok": True, "start_rid": rid, "status": "started",
                      "job_id": "watch-1", "title": "Check the build logs"}
    # Read only: the lookup neither starts work nor changes the job list.
    assert (grant.jobs.started, list(grant.jobs.jobs), len(grant.jobs.server.methods("session.create"))) == (
        1, ["watch-1"], 1)
    assert api.watch_jobs.run_watch_job_call(grant, "list_jobs", {})["job_1"].startswith("id=watch-1; ")


def test_a_sealed_list_jobs_reports_unknown_for_missing_or_invalid_rids():
    grant = make_jobs()
    rid, call = sealed_call(grant, "start_job", {"instructions": "Check the build logs"}, 23)
    assert sealed_answer(grant, call, rid)["status"] == "started"
    missing = b64u(bytes([24]) * 16)
    lookup_rid, lookup = sealed_call(grant, "list_jobs", {"start_rid": missing}, 25)
    assert sealed_answer(grant, lookup, lookup_rid) == {"ok": True, "status": "unknown"}
    for n, value in enumerate([123, None, True, False, [], {}, 1.5], start=26):
        lookup_rid, lookup = sealed_call(grant, "list_jobs", {"start_rid": value}, n)
        assert sealed_answer(grant, lookup, lookup_rid) == {"ok": True, "status": "unknown"}


def test_an_accepted_start_is_looked_up_as_accepted(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_START_ANSWER_S", 0.05)
    grant = make_jobs()
    release = threading.Event()
    grant.jobs.server.on_create = lambda: release.wait(5)
    rid, call = sealed_call(grant, "start_job", {"instructions": "Check the build logs"}, 27)
    answer = sealed_answer(grant, call, rid)
    assert (answer["status"], answer["job_id"], answer["title"]) == (
        "accepted", "watch-1", "Check the build logs")
    lookup_rid, lookup = sealed_call(grant, "list_jobs", {"start_rid": rid}, 28)
    assert sealed_answer(grant, lookup, lookup_rid) == {
        "ok": True, "start_rid": rid, "status": "accepted",
        "job_id": "watch-1", "title": "Check the build logs"}
    release.set()
    deadline = time.monotonic() + 5
    while grant.jobs.jobs["watch-1"].status == "starting" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert grant.jobs.jobs["watch-1"].status == "running"


@pytest.mark.parametrize("delivery", ["refused", "raised"])
def test_a_start_receipt_survives_a_lost_acknowledgement(delivery):
    grant = make_jobs()
    rid, call = sealed_call(grant, "start_job", {"instructions": "Check the build logs"}, 29)

    def lost(url, method, credential, payload, timeout):
        if delivery == "raised":
            raise OSError("relay unreachable")
        return 404, {"error": "unknown_call"}

    assert api.watch_tools.answer_watch_call(grant, call, relay=lost) == "gone"
    # One job exists; its result never reached the Watch, but its start receipt was kept.
    assert (len(grant.jobs.jobs), len(grant.jobs.server.methods("session.create"))) == (1, 1)
    lookup_rid, lookup = sealed_call(grant, "list_jobs", {"start_rid": rid}, 30)
    assert sealed_answer(grant, lookup, lookup_rid) == {
        "ok": True, "start_rid": rid, "status": "started",
        "job_id": "watch-1", "title": "Check the build logs"}


def test_a_repeated_start_envelope_is_dropped_and_its_receipt_still_answers():
    grant = make_jobs()
    rid, call = sealed_call(grant, "start_job", {"instructions": "Check the build logs"}, 31)
    assert sealed_answer(grant, call, rid)["status"] == "started"
    again = FakeRelay()
    assert api.watch_tools.answer_watch_call(grant, call, relay=again) is None
    assert again.requests == []
    assert (grant.jobs.started, len(grant.jobs.jobs),
            len(grant.jobs.server.methods("session.create"))) == (1, 1, 1)
    lookup_rid, lookup = sealed_call(grant, "list_jobs", {"start_rid": rid}, 32)
    assert sealed_answer(grant, lookup, lookup_rid) == {
        "ok": True, "start_rid": rid, "status": "started",
        "job_id": "watch-1", "title": "Check the build logs"}


def test_a_failed_start_has_no_positive_receipt():
    grant = make_jobs()
    grant.jobs.server.fail["session.create"] = "no provider"
    rid, call = sealed_call(grant, "start_job", {"instructions": "Check the build logs"}, 33)
    assert sealed_answer(grant, call, rid)["status"] == "not_started"
    lookup_rid, lookup = sealed_call(grant, "list_jobs", {"start_rid": rid}, 34)
    assert sealed_answer(grant, lookup, lookup_rid) == {"ok": True, "status": "unknown"}


def test_a_receipt_is_not_visible_on_another_grant_or_without_list_jobs():
    first = make_jobs()
    rid, call = sealed_call(first, "start_job", {"instructions": "Check the build logs"}, 35)
    assert sealed_answer(first, call, rid)["status"] == "started"
    other = make_separate_grant(api.watch_jobs.WATCH_JOB_TOOLS + api.watch_jobs.WATCH_JOB_CALLS)
    lookup_rid, lookup = sealed_call(other, "list_jobs", {"start_rid": rid}, 36)
    assert sealed_answer(other, lookup, lookup_rid) == {"ok": True, "status": "unknown"}
    # A grant without list_jobs gets the ordinary 403 even with start_rid.
    start_only = make_jobs()
    start_only.tools = ("start_job",)
    own_rid, own_call = sealed_call(start_only, "start_job", {"instructions": "Only starts"}, 37)
    assert sealed_answer(start_only, own_call, own_rid)["status"] == "started"
    lookup_rid, lookup = sealed_call(start_only, "list_jobs", {"start_rid": own_rid}, 38)
    assert sealed_answer(start_only, lookup, lookup_rid) == {
        "ok": False, "status": 403, "detail": "This tool isn't available to the Watch"}


def test_a_renewal_takes_the_jobs_but_not_the_start_receipt(tmp_path, monkeypatch):
    server, relay = FakeHermes(), RenewingRelay()
    monkeypatch.setattr(api.watch_tools, "_watch_grants", api.watch_tools._WatchGrants())
    _, old = open_jobs_grant(tmp_path, server, relay, tools=["start_job", "list_jobs"])
    rid, start = sealed_call(old, "start_job", {"instructions": "Check the build logs"}, 46)
    assert sealed_answer(old, start, rid)["status"] == "started"
    renewed, new = open_jobs_grant(tmp_path, server, relay, tools=["start_job", "list_jobs"],
                                   carry_jobs_from=old.grant_id)
    assert renewed["jobs_carried_from"] == old.grant_id and new.jobs is old.jobs
    lookup_rid, lookup = sealed_call(new, "list_jobs", {"start_rid": rid}, 47)
    assert sealed_answer(new, lookup, lookup_rid) == {"ok": True, "status": "unknown"}
    lookup_rid, lookup = sealed_call(old, "list_jobs", {"start_rid": rid}, 48)
    assert sealed_answer(old, lookup, lookup_rid)["job_id"] == "watch-1"


def test_start_receipts_are_in_memory_and_bounded_by_the_grants_max_calls():
    grant = make_jobs()
    grant.max_calls = 2
    job = types.SimpleNamespace(job_id="watch-9", title="Bounded")
    rids = [b64u(bytes([n]) * 16) for n in (41, 42, 43)]
    for rid in rids:
        token = api.watch_tools._watch_call_rid.set(rid)
        try:
            grant.jobs._remember_start(job, "started")
        finally:
            api.watch_tools._watch_call_rid.reset(token)
    assert list(grant.jobs.start_receipts) == [(grant.grant_id, rid) for rid in rids[1:]]
    assert grant.jobs.start_receipt(grant.grant_id, rids[0]) == {"ok": True, "status": "unknown"}
    assert grant.jobs.start_receipt(grant.grant_id, rids[1])["job_id"] == "watch-9"
    assert grant.jobs.start_receipt(grant.grant_id, rids[2])["title"] == "Bounded"


def test_a_start_with_no_thread_to_spare_never_was(monkeypatch):
    grant = make_jobs()

    class NoThreads:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(api.watch_jobs.threading, "Thread", NoThreads)
    answer = start(grant)
    assert (answer["status"], answer["message"]) == ("not_started", "The job couldn't start: the host is "
                                                                      "too busy right now.")
    assert (grant.jobs.jobs, grant.jobs.started) == ({}, 0)
    assert news(grant)["running"] == 0


def test_a_new_approval_under_the_same_id_is_news_again():
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.ask_approval("rt-1", request_id="", server_id="srq-1")
    assert [item["status"] for item in news(grant)["news"]] == ["needs_approval"]
    server.emit("rt-1", "request.cancel", {"id": "srq-1"})
    assert grant.jobs.jobs["watch-1"].status == "running"
    server.ask_approval("rt-1", request_id="", server_id="srq-1")
    assert [item["status"] for item in news(grant)["news"]] == ["needs_approval"]


@pytest.mark.parametrize("server_id", [5, 0])
def test_a_numeric_server_request_id_is_withdrawn_too(server_id):
    grant = make_jobs()
    server = grant.jobs.server
    start(grant)
    server.ask_approval("rt-1", request_id="appr-1", server_id=server_id)
    assert grant.jobs.jobs["watch-1"].status == "needs_approval"
    server.emit("rt-1", "request.cancel", {"id": server_id + 1})
    assert grant.jobs.jobs["watch-1"].status == "needs_approval"
    server.emit("rt-1", "request.cancel", {"id": server_id})
    assert grant.jobs.jobs["watch-1"].status == "running"


def test_a_grant_without_jobs_refuses_job_calls():
    grant = make_jobs()
    grant.jobs = None
    assert api.watch_jobs.run_watch_job_call(grant, "job_news", {})["status"] == 403


def test_a_failure_in_a_job_call_is_answered_by_type(monkeypatch):
    grant = make_jobs()
    monkeypatch.setattr(grant.jobs, "list", lambda: 1 / 0)
    assert api.watch_jobs.run_watch_job_call(grant, "list_jobs", {}) == {
        "ok": False, "status": 500, "detail": "The job call failed on the host (ZeroDivisionError)"}


def test_capabilities_name_watch_jobs():
    assert "watch-jobs" in api.capabilities.ROUTE_CAPABILITIES
    assert "watch-job-follow-ups" in api.capabilities.ROUTE_CAPABILITIES


# --- Follow-ups (interrupt_job) ------------------------------------------------

@pytest.fixture
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_RETRY_S", 0)


def follow_up(grant, words="make it Alex", job_id="watch-1"):
    return api.watch_jobs.run_watch_job_call(grant, "interrupt_job", {"job_id": job_id, "message": words})


def running_job(server=None):
    grant = make_jobs(server)
    assert start(grant)["status"] == "started"
    return grant, grant.jobs.server


def test_a_follow_up_goes_into_the_running_turn_and_its_end_is_the_jobs_result():
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "redirected"}
    assert follow_up(grant) == {"ok": True, "title": "Check the build logs", "outcome": "interrupted"}
    assert server.methods("session.redirect") == [{"session_id": "rt-1", "text": "(voice) make it Alex"}]
    # The cut-off reply's marker is no result.
    server.emit("rt-1", "message.complete", {"text": "[This response was interrupted by a user correction.]"})
    server.emit("rt-1", "message.delta", {"text": "Alex"})
    assert grant.jobs.jobs["watch-1"].status == "running"
    server.emit("rt-1", "message.complete", {"text": "Done for Alex."})
    [item] = news(grant)["news"]
    assert (item["status"], item["result"]) == ("finished", "Done for Alex.")


def test_an_end_that_comes_while_the_words_go_in_waits_for_hermes_answer():
    grant, server = running_job()

    def queued(params):
        server.emit("rt-1", "message.complete", {"text": "Step one done."})
        return {"status": "queued"}

    server.results["session.redirect"] = queued
    assert follow_up(grant)["outcome"] == "queued"
    # That end was the step Hermes was finishing: the words' turn ends the job.
    assert grant.jobs.jobs["watch-1"].status == "running"
    server.emit("rt-1", "message.start")
    server.emit("rt-1", "message.complete", {"text": "Done for Alex."})
    [item] = news(grant)["news"]
    assert item["result"] == "Done for Alex."


def test_words_hermes_runs_next_keep_the_current_turns_end_from_ending_the_job():
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    assert follow_up(grant)["outcome"] == "queued"
    server.emit("rt-1", "message.complete", {"text": "Step one done."})
    assert grant.jobs.jobs["watch-1"].status == "running"
    server.emit("rt-1", "message.complete", {"text": "Done for Alex."})
    assert news(grant)["news"][0]["result"] == "Done for Alex."


def test_an_end_held_for_words_hermes_didnt_take_is_the_result_after_all(no_retry_wait):
    grant, server = running_job()

    def not_running(params):
        server.emit("rt-1", "message.complete", {"text": "All done."})
        return {"status": "idle"}

    server.results["session.redirect"] = not_running
    assert follow_up(grant) == {"ok": True, "title": "Check the build logs", "outcome": "finished"}
    assert news(grant)["news"][0]["result"] == "All done."


def test_words_for_a_job_hermes_isnt_working_on_are_tried_a_few_times(no_retry_wait):
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "idle"}
    assert follow_up(grant) == {"ok": True, "title": "Check the build logs", "outcome": "failed",
                                "error": "\"Check the build logs\" wasn't being worked on just then."}
    assert len(server.methods("session.redirect")) == api.watch_jobs.WATCH_FOLLOW_UP_ATTEMPTS
    assert grant.jobs.jobs["watch-1"].follow_up is None


def test_a_hermes_without_redirect_gets_a_steer():
    grant, server = running_job()
    server.fail["session.redirect"] = "Method not found"
    assert follow_up(grant)["outcome"] == "interrupted"
    assert server.methods("session.steer") == [{"session_id": "rt-1", "text": "(voice) make it Alex"}]


def test_an_addition_is_steered_not_redirected():
    # Conduit #1076: kind "add" keeps the job's direction.
    grant, server = running_job()
    answer = api.watch_jobs.run_watch_job_call(grant, "interrupt_job", {"job_id": "watch-1", "message": "a quiet table", "kind": "add"})
    assert answer["outcome"] == "interrupted"
    assert server.methods("session.steer") == [{"session_id": "rt-1", "text": "(voice) a quiet table"}]
    assert server.methods("session.redirect") == []


def test_an_addition_hermes_wont_steer_is_redirected():
    for refusal in ("rejected", "Rejected", "Method not found"):
        grant, server = running_job()
        server.results["session.redirect"] = {"status": "redirected"}
        if refusal.lower() == "rejected":
            server.results["session.steer"] = {"status": refusal}
        else:
            server.fail["session.steer"] = refusal
        answer = api.watch_jobs.run_watch_job_call(grant, "interrupt_job", {"job_id": next(iter(grant.jobs.jobs)), "message": "a quiet table", "kind": "ADD"})
        assert answer["outcome"] == "interrupted", refusal
        assert server.methods("session.redirect") == [{"session_id": "rt-1", "text": "(voice) a quiet table"}], refusal


@pytest.mark.parametrize("kind, method, evidence", [
    ("add", "session.steer", {"execution_generation": 0}),
    ("change", "session.redirect", {"authority_epoch": "epoch"}),
    ("change", "session.steer", {"authority_epoch": "epoch", "execution_generation": 4}),
    ("change", "session.redirect", {"execution_generation": 4, "delivered": 0}),
    ("add", "session.steer", {"delivered": True}),
])
def test_a_possible_delivery_is_never_redirected_or_retried(kind, method, evidence, no_retry_wait):
    grant, server = running_job()
    fallback = kind == "change" and method == "session.steer"
    if fallback:
        server.fail["session.redirect"] = "Method not found"
    server.results[method] = {"status": "Rejected", **evidence}
    answer = api.watch_jobs.run_watch_job_call(grant, "interrupt_job", {
        "job_id": "watch-1", "message": "make it Alex", "kind": kind})
    assert answer == {"ok": True, "title": "Check the build logs", "outcome": "unconfirmed",
                      "error": "The change may already have reached Hermes. Do not resend unless the user asks."}
    assert len(server.methods("session.redirect")) == (1 if kind == "change" else 0)
    assert len(server.methods("session.steer")) == (1 if method == "session.steer" else 0)
    server.emit("rt-1", "message.complete", {"status": "interrupted"})
    server.emit("rt-1", "message.complete", {"text": "Done for Alex."})
    assert news(grant)["news"][0]["result"] == "Done for Alex."


def test_an_unconfirmed_change_keeps_an_earlier_queued_turn():
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    assert follow_up(grant)["outcome"] == "queued"
    server.results["session.redirect"] = {"status": "rejected", "execution_generation": 1}
    assert follow_up(grant, "make it Sam")["outcome"] == "unconfirmed"
    server.emit("rt-1", "message.complete", {"text": "Step one done."})
    server.emit("rt-1", "message.complete", {"text": "Final answer."})
    assert news(grant)["news"][0]["result"] == "Final answer."


@pytest.mark.parametrize("evidence", [{}, {"execution_generation": 4, "authority_epoch": "epoch", "delivered": False}])
def test_a_definite_refusal_can_fall_back_and_retry(evidence, no_retry_wait):
    grant, server = running_job()
    refusal = {"status": "rejected", **evidence}
    server.results["session.steer"] = refusal
    server.results["session.redirect"] = lambda params: (
        refusal if len(server.methods("session.redirect")) == 1 else {"status": "redirected"})
    answer = api.watch_jobs.run_watch_job_call(grant, "interrupt_job", {
        "job_id": "watch-1", "message": "make it Alex", "kind": "add"})
    assert answer["outcome"] == "interrupted"
    assert len(server.methods("session.steer")) == len(server.methods("session.redirect")) == 2


@pytest.mark.parametrize("mode", ["chat_completions", "codex_app_server"])
def test_a_watch_change_retries_only_on_its_own_loop(mode, no_retry_wait):
    """A Watch follow-up carries the job's profile on its link, not in the follow-up text."""
    grant, server = running_job()
    chats = api.core._gateway_chats()
    link = chats._AuthorityLink(types.SimpleNamespace(run=lambda coro, timeout: asyncio.run(coro)), None)
    link.generations["rt-1"] = 4
    link.profiles["rt-1"] = "family"
    owner = types.SimpleNamespace(profile_id="/profiles/family", epoch=1, executing={"rt-1": 4},
                                  sessions={"rt-1": object()}, adopted={"rt-1": (4, types.SimpleNamespace(api_mode=mode))})
    seen = []

    async def dispatch(frame):
        seen.append(frame["params"]["profile"])
        result = ({"status": "rejected", "execution_generation": 4, "authority_epoch": 1,
                   "_conduit_loop_refusal": True} if len(seen) == 1 else {"status": "redirected"})
        return {"result": result}

    link.connection = types.SimpleNamespace(dispatch=dispatch, serving_connection=lambda params:
                                            types.SimpleNamespace(authority=owner) if params["profile"] == "family" else None)
    server.results["session.redirect"] = lambda params: link.call(
        {"method": "session.redirect", "params": params})["result"]
    if mode == "codex_app_server":
        assert follow_up(grant)["outcome"] == "unconfirmed" and seen == ["family"]
    else:
        assert follow_up(grant)["outcome"] == "interrupted" and seen == ["family", "family"]
    server.results["session.redirect"] = {"status": "rejected", "delivered": True}
    assert follow_up(grant, "make it Sam")["outcome"] == "unconfirmed"


def test_a_plugin_from_before_the_update_leaves_a_refused_change_unconfirmed(monkeypatch, no_retry_wait):
    grant, server = running_job()
    monkeypatch.setattr(api.core, "_gateway_runner", lambda: object())
    monkeypatch.setattr(api.core, "_gateway_chats", lambda: types.SimpleNamespace())
    server.results["session.redirect"] = {"status": "rejected", "execution_generation": 4}
    assert follow_up(grant)["outcome"] == "unconfirmed"


def test_a_change_or_unknown_kind_still_redirects():
    for kind in ("change", "pause", ""):
        grant, server = running_job()
        server.results["session.redirect"] = {"status": "redirected"}
        api.watch_jobs.run_watch_job_call(grant, "interrupt_job", {"job_id": next(iter(grant.jobs.jobs)), "message": "hold that", "kind": kind})
        assert server.methods("session.steer") == [] and len(server.methods("session.redirect")) == 1, kind


def test_a_redirect_hermes_refuses_says_why():
    grant, server = running_job()
    server.fail["session.redirect"] = "session not found"
    assert follow_up(grant) == {"ok": True, "title": "Check the build logs", "outcome": "failed",
                                "error": "session not found"}


def test_a_follow_up_to_a_settled_or_unknown_job_isnt_sent():
    grant, server = running_job()
    assert follow_up(grant, job_id="watch-9") == {"ok": True, "outcome": "unknown_job"}
    server.emit("rt-1", "message.complete", {"text": "All done."})
    assert follow_up(grant)["outcome"] == "finished"
    assert server.methods("session.redirect") == []


@pytest.mark.parametrize("args, status", [({"job_id": "watch-1"}, 400), ({"message": "make it Alex"}, 400),
                                          ({"job_id": "watch-1", "message": "x" * 4_000}, 413)])
def test_a_follow_up_without_fitting_words_is_refused(args, status):
    grant, _ = running_job()
    assert api.watch_jobs.run_watch_job_call(grant, "interrupt_job", args)["status"] == status


def test_a_correction_marker_is_never_a_result():
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "redirected"}
    assert follow_up(grant)["outcome"] == "interrupted"
    server.emit("rt-1", "message.complete", {"text": " [This response was interrupted by a user correction.] "})
    assert grant.jobs.jobs["watch-1"].status == "running"


def test_the_marker_text_with_no_correction_sent_is_the_jobs_own_result():
    grant, server = running_job()
    server.emit("rt-1", "message.complete", {"text": "[This response was interrupted by a user correction.]"})
    assert grant.jobs.jobs["watch-1"].status == "finished"


def test_an_end_held_long_after_the_call_ended_still_settles_and_closes(monkeypatch):
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    assert follow_up(grant)["outcome"] == "queued"
    grant.jobs.end()
    # The reaper had nothing to hold and stopped; the step ends much later.
    wait_for(lambda: not grant.jobs.reaping)
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_HOLD_S", 0)
    server.emit("rt-1", "message.complete", {"text": "Step one done."})
    wait_for(lambda: server.methods("session.close") == [{"session_id": "rt-1"}])
    wait_for(lambda: grant.jobs.transport._closed)


def test_follow_ups_reach_the_job_through_the_sealed_grant_route():
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "redirected"}
    grant.tools = grant.tools + (api.watch_jobs.WATCH_JOB_FOLLOW_UP,)
    answer = api.watch_tools.run_watch_tool(grant, {"tool": "interrupt_job", "args": {"job_id": "watch-1", "message": "hold that"}})
    assert answer["outcome"] == "interrupted"
    # The kind gets through the sealed route too.
    api.watch_tools.run_watch_tool(grant, {"tool": "interrupt_job", "args": {"job_id": "watch-1", "message": "a quiet table", "kind": "add"}})
    assert server.methods("session.steer") == [{"session_id": "rt-1", "text": "(voice) a quiet table"}]


def test_an_end_held_for_queued_words_whose_turn_never_comes_settles_the_job(monkeypatch):
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    assert follow_up(grant)["outcome"] == "queued"
    server.emit("rt-1", "message.complete", {"text": "Step one done."})
    assert news(grant)["news"] == []
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_HOLD_S", 0)
    [item] = news(grant)["news"]
    assert (item["status"], item["result"]) == ("finished", "Step one done.")


def test_an_end_held_when_the_call_ends_still_settles_and_closes(monkeypatch):
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    assert follow_up(grant)["outcome"] == "queued"
    server.emit("rt-1", "message.complete", {"text": "Step one done."})
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_HOLD_S", 0)
    grant.jobs.end()
    wait_for(lambda: server.methods("session.close") == [{"session_id": "rt-1"}])
    wait_for(lambda: grant.jobs.transport._closed)


def test_a_follow_up_waiting_its_turn_when_the_call_ends_sends_nothing():
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    job = grant.jobs.jobs["watch-1"]
    job.follow_up_lock.acquire()  # another follow-up still running
    answers = []
    waiting = threading.Thread(target=lambda: answers.append(follow_up(grant)))
    waiting.start()
    wait_for(lambda: grant.jobs.follow_ups_in_flight == 1)
    grant.jobs.end()
    assert grant.jobs.reaping
    job.follow_up_lock.release()
    waiting.join(5)
    assert answers[0]["outcome"] == "finished"
    assert server.methods("session.redirect") == []
    wait_for(lambda: not grant.jobs.reaping)


def test_words_taken_as_the_turn_failed_are_reported_too_late():
    grant, server = running_job()

    def failed_meanwhile(params):
        server.emit("rt-1", "error", {"message": "model overloaded"})
        return {"status": "redirected"}

    server.results["session.redirect"] = failed_meanwhile
    assert follow_up(grant)["outcome"] == "finished"
    assert news(grant)["news"][0]["status"] == "failed"


def test_a_follow_up_is_answered_inside_the_relays_wait(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_DEADLINE_S", 0.5)
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_RETRY_S", 0.2)
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "idle"}
    started = time.monotonic()
    assert follow_up(grant)["outcome"] == "failed"
    assert time.monotonic() - started < 1.0


def test_a_follow_up_after_the_call_ended_is_refused():
    grant, server = running_job()
    grant.jobs.end()
    assert follow_up(grant)["status"] == 410
    assert server.methods("session.redirect") == []


def test_a_grant_that_names_interrupt_job_is_taken(tmp_path):
    grant = api.watch_tools.open_watch_grant({"tools": ["start_job", "interrupt_job"]}, profile=None, path=write_pairing(tmp_path),
                                 relay=FakeRelay(), start=lambda g: None, session_api=FakeHermes)
    assert grant["tools"] == ["start_job", "job_news", "answer_approval", "interrupt_job"]


def test_a_grant_that_names_only_interrupt_job_opens_the_jobs(tmp_path):
    grant = api.watch_tools.open_watch_grant({"tools": ["interrupt_job"]}, profile=None, path=write_pairing(tmp_path),
                                 relay=FakeRelay(), start=lambda g: None, session_api=FakeHermes)
    assert grant["tools"] == ["job_news", "answer_approval", "interrupt_job"]


def test_a_second_follow_up_while_words_wait_keeps_the_job_for_their_turn():
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    assert follow_up(grant)["outcome"] == "queued"
    server.results["session.redirect"] = {"status": "redirected"}
    assert follow_up(grant, "and cc Sam")["outcome"] == "interrupted"
    # The cut-off step, then the corrected step: the queued words still run.
    server.emit("rt-1", "message.complete", {"text": "[This response was interrupted by a user correction.]"})
    server.emit("rt-1", "message.complete", {"text": "Step one done, cc Sam."})
    assert grant.jobs.jobs["watch-1"].status == "running"
    server.emit("rt-1", "message.start", {})
    server.emit("rt-1", "message.complete", {"text": "Done for Alex, cc Sam."})
    [item] = news(grant)["news"]
    assert (item["status"], item["result"]) == ("finished", "Done for Alex, cc Sam.")


def test_hermes_still_at_work_keeps_a_held_end_from_being_reaped(monkeypatch):
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    assert follow_up(grant)["outcome"] == "queued"
    server.emit("rt-1", "message.complete", {"text": "Step one done."})
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_HOLD_S", 0.2)
    time.sleep(0.3)
    # Any frame for the session renews the hold before the reap looks.
    server.emit("rt-1", "status.update", {"status": "working"})
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_HOLD_S", 5)
    assert news(grant, wait_s=0)["news"] == []
    server.emit("rt-1", "message.complete", {"text": "Done for Alex."})
    [item] = news(grant)["news"]
    assert item["result"] == "Done for Alex."


def test_a_chattering_session_still_settles_a_held_end_in_the_end(monkeypatch):
    grant, server = running_job()
    server.results["session.redirect"] = {"status": "queued"}
    assert follow_up(grant)["outcome"] == "queued"
    server.emit("rt-1", "message.complete", {"text": "Step one done."})
    monkeypatch.setattr(api.watch_jobs, "WATCH_FOLLOW_UP_HOLD_MAX_S", 0)
    server.emit("rt-1", "status.update", {"status": "working"})
    [item] = news(grant)["news"]
    assert item["result"] == "Step one done."


@pytest.mark.parametrize("module, pattern, valid", [
    ("hermes_calls", "_CALL_WATCH_ID", "0" * 24), ("watch_tools", "_WATCH_ID", "a" * 22),
    ("watch_tools", "_WATCH_NONCE", "a" * 16), ("watch_tools", "_WATCH_CT", "a" * 22),
    ("rooms", "_ROOM_IMAGE_ID", "room-1"),
])
def test_ids_with_a_trailing_newline_are_refused(module, pattern, valid):
    assert getattr(getattr(api, module), pattern).match(valid)
    assert getattr(getattr(api, module), pattern).match(valid + "\n") is None


# --- The call's chat (#1250) ---------------------------------------------------

def start_joining(grant, instructions):
    return api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": instructions, "joins_call": True})


WATCH_CONTEXT = ("\n\n[Recent voice conversation, for context only. Do just the request above: earlier requests "
                 "marked \"handled separately\" were passed on before (to a job, the chat, or an answer, or turned "
                 "down), so skip them unless the request above asks for them.]\n")


def test_a_later_request_leaves_out_the_recent_lines_the_calls_chat_already_has():
    """Issue 3236: every GPT-Live request carries the recent conversation, so
    the call's chat read the same exchange again with each one."""
    grant = make_jobs()
    server = grant.jobs.server
    heard = "Assistant: Sure, I can look at the deploy for you."
    first = "check why the deploy failed last night" + WATCH_CONTEXT + "User: hey there\n" + heard
    assert start_joining(grant, first)["status"] == "started"
    server.emit("rt-1", "message.complete", {"text": "It ran out of disk.", "status": "complete"})

    news = "Assistant: Hermes says it ran out of disk."
    second = ("then clear the old builds" + WATCH_CONTEXT + heard
              + "\nUser (handled separately): check why the deploy failed last night\n" + news
              + "\nUser: then clear the old builds")
    assert start_joining(grant, second)["status"] == "started"
    server.emit("rt-1", "message.complete", {"text": "Cleared.", "status": "complete"})
    third = ("and tell me how much space is free" + WATCH_CONTEXT + news
             + "\nUser (handled separately): then clear the old builds")
    assert start_joining(grant, third)["status"] == "started"

    prompts = [p["text"] for p in server.methods("prompt.submit")]
    assert prompts[0].endswith("\n\n" + first), "the first request carries its lines whole"
    assert prompts[1].endswith("\n\nthen clear the old builds" + WATCH_CONTEXT + news + "\nUser: then clear the old builds")
    assert prompts[2].endswith("\n\nand tell me how much space is free"), "nothing new: no block at all"


def test_a_request_hermes_did_not_take_leaves_its_lines_unsent():
    """Lines count as sent only once Hermes took the request: one that failed
    never reached the chat, so the next request still carries them."""
    grant = make_jobs()
    server = grant.jobs.server
    first = "check why the deploy failed last night" + WATCH_CONTEXT + "User: hey there, are you with me now"
    assert start_joining(grant, first)["status"] == "started"
    server.emit("rt-1", "message.complete", {"text": "It ran out of disk.", "status": "complete"})
    kept = set(grant.jobs.call_chat_context)

    news = "Assistant: Hermes says it ran out of disk."
    second = "then clear the old builds" + WATCH_CONTEXT + news
    server.fail["prompt.submit"] = "model not configured"
    start_joining(grant, second)
    assert grant.jobs.call_chat_context == kept
    del server.fail["prompt.submit"]
    assert start_joining(grant, second)["status"] == "started"
    assert server.methods("prompt.submit")[-1]["text"].endswith("\n\n" + second), "its lines go whole on the retry"


@pytest.mark.parametrize("heard", [True, False])
def test_a_request_whose_answer_was_lost_counts_its_lines_sent_once_its_turn_moved(heard):
    """Issue 1079: a submit whose answer never came may still have gone in.
    A frame of its turn says Hermes took it, its context lines with it, so
    later requests leave them out, as the phone's do; with no sign of it,
    they stay unsent."""
    grant = make_jobs()
    server = grant.jobs.server
    first = "check why the deploy failed last night" + WATCH_CONTEXT + "User: hey there, are you with me now"
    assert start_joining(grant, first)["status"] == "started"
    server.emit("rt-1", "message.complete", {"text": "It ran out of disk.", "status": "complete"})
    kept = set(grant.jobs.call_chat_context)

    news = "Assistant: Hermes says it ran out of disk."
    second = "then clear the old builds" + WATCH_CONTEXT + news
    original = server.dispatch

    def lost(req, transport=None):
        if req["method"] != "prompt.submit":
            return original(req, transport)
        original(req, transport)  # Hermes takes it...
        if heard:
            server.emit(req["params"]["session_id"], "message.start", {})
        raise api.watch_jobs.WatchJobError("prompt.submit timed out")  # ...but its answer is lost

    server.dispatch = lost
    start_joining(grant, second)
    server.dispatch = original
    if heard:
        assert news in grant.jobs.call_chat_context and kept < grant.jobs.call_chat_context
    else:
        assert grant.jobs.call_chat_context == kept


def test_context_lines_left_out_are_whole_speaker_lines_and_never_a_follow_ups_words():
    trim = api.watch_jobs.watch_request_without_context_sent
    long = "Assistant: Here is the first part of a longer answer"
    sent = {long + "\nand its second line.", "User: Yes.", "make it the blue one instead please"}
    request = ("do it" + WATCH_CONTEXT + long + "\nand its second line.\nUser: Yes.\n"
               "User: something new that was not sent before\n\nmake it the blue one instead please")
    text, lines = trim(request, sent)
    assert text == ("do it" + WATCH_CONTEXT + "User: Yes.\nUser: something new that was not sent before"
                    "\n\nmake it the blue one instead please")
    assert "User: do it" in lines
    assert trim("just this", set()) == ("just this", {"User: just this"}), "no block: as it is"


def test_a_blank_line_inside_a_speakers_words_does_not_end_the_block():
    """notifier#1075: a speaker's words can hold a blank line, as on the phone
    (requestWithoutContextSent); only a blank line no speaker's line follows
    ends the block, and the block's closing newline isn't a line."""
    trim = api.watch_jobs.watch_request_without_context_sent
    two = "Assistant: two things broke this morning.\n\nthe build cache went stale first"
    block = "User: what broke on the build box\n" + two + "\nUser: understood, clear the cache first\n"
    text, lines = trim("clear it" + WATCH_CONTEXT + block, set())
    assert text == "clear it" + WATCH_CONTEXT + block.rstrip("\n")
    assert two in lines and "User: understood, clear the cache first" in lines

    again, _ = trim("and rebuild" + WATCH_CONTEXT + block + "\nand rebuild it after", lines)
    assert again == "and rebuild\n\nand rebuild it after", "every line sent: the block goes, the follow-up stays"
    spaced, _ = trim("and rebuild" + WATCH_CONTEXT + "User: understood, clear the cache first  \n", lines)
    assert spaced == "and rebuild", "a line's key ends at its words"


def test_no_answer_the_call_model_reads_names_hermes_as_a_worker():
    # Issue 1248: the call's voice speaks as the bot's persona, so a job answer that says "Hermes is working on
    # this" gives one call two names. Every answer string of the job path is neutral; Hermes' own error
    # texts (WatchJobError) are the software's and aren't answers. The answers are the answer dicts' texts,
    # what a job's error or result is set to (a news item's error), and list()'s status lines (its summary).
    import ast
    import pathlib
    tree = ast.parse(pathlib.Path(api.watch_jobs.__file__).read_text(encoding="utf-8"))
    said, set_on_job, status_lines = [], [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in ("message", "error", "summary", "detail"):
                    # The unconfirmed delivery warning names the receiving software,
                    # not a second worker. Match only that exact wire fallback.
                    if (key.value == "error" and isinstance(value, ast.Constant)
                            and value.value == "The change may already have reached Hermes. Do not resend unless the user asks."
                            and any(isinstance(k, ast.Constant) and k.value == "outcome"
                                    and isinstance(v, ast.Constant) and v.value == "unconfirmed"
                                    for k, v in zip(node.keys, node.values))):
                        continue
                    said.append(ast.unparse(value))
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    pairs = list(zip(target.elts, node.value.elts))
                else:
                    pairs = [(target, node.value)]
                for name, value in pairs:
                    if isinstance(name, ast.Attribute) and name.attr in ("error", "result"):
                        set_on_job.append(ast.unparse(value))
                    elif isinstance(name, ast.Name) and name.id == "lines" and isinstance(value, ast.Dict):
                        status_lines.extend(ast.unparse(line) for line in value.values)
    assert said, "the answers were found"
    assert any("The call ended before it was taken" in text for text in set_on_job), "job.error was read"
    assert any("is still running" in text for text in status_lines), "list()'s status lines were read"
    assert [text for text in said + set_on_job + status_lines if "Hermes" in text] == []


def test_a_turn_that_ends_in_an_error_with_no_words_says_so_without_a_name():
    for kind, payload in (("error", {"message": ""}), ("message.complete", {"status": "error", "error": "", "text": ""})):
        job = api.watch_jobs._WatchJob("watch-9", "Check the build logs")
        api.watch_jobs._WatchJobs._settle(job, kind, payload)
        assert (job.status, job.error) == ("failed", "the turn ended with an error")


def test_a_calls_later_ordinary_requests_run_in_the_chat_its_first_one_made():
    grant = make_jobs()
    server = grant.jobs.server
    first = start_joining(grant, "plan the trip to Lisbon")
    assert first["status"] == "started" and first["session_id"] == "st-1"
    server.emit("rt-1", "message.complete", {"text": "Here's the plan", "status": "complete"})

    second = start_joining(grant, "and book the hotel")
    assert second["status"] == "started"
    assert second["session_id"] == "st-1"
    assert second["message"].startswith("Sent to the call's chat, to run after the earlier requests there.")
    assert "Hermes" not in second["message"], "the voice repeats it as said (notifier#1248)"
    assert len(server.methods("session.create")) == 1, "no second chat"
    prompts = server.methods("prompt.submit")
    assert [p["session_id"] for p in prompts] == ["rt-1", "rt-1"]
    assert prompts[1]["text"].endswith("\n\nand book the hotel")
    assert prompts[1]["text"].startswith("[The next request from the same Conduit voice conversation.")

    # The chat's frames are the running request's, not the settled first one's.
    server.emit("rt-1", "message.complete", {"text": "Booked", "status": "complete"})
    items = {item["title"]: item for item in news(grant)["news"]}
    assert items["plan the trip to Lisbon"]["status"] == "finished"
    assert items["and book the hotel"]["status"] == "finished"
    assert grant.jobs.jobs["watch-1"].result == "Here's the plan"
    assert grant.jobs.jobs["watch-2"].result == "Booked"


def test_a_request_for_the_calls_chat_waits_while_the_first_one_runs():
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    answers = []
    worker = threading.Thread(target=lambda: answers.append(start_joining(grant, "and book the hotel")))
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.2
    try:
        worker.start()
        worker.join(1)
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    assert answers[0]["status"] == "accepted", "answered while it waits its turn"
    assert len(server.methods("prompt.submit")) == 1, "nothing goes in while the first request runs"

    server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})
    for _ in range(100):
        if len(server.methods("prompt.submit")) == 2:
            break
        time.sleep(0.01)
    assert [p["session_id"] for p in server.methods("prompt.submit")] == ["rt-1", "rt-1"]


def test_work_kept_apart_gets_a_chat_of_its_own():
    grant = make_jobs()
    grant.jobs.profiles = ("Fam",)
    server = grant.jobs.server
    # Not joining: background, quick, or a plugin before the Watch said so.
    assert start(grant, "research flights")["session_id"] == "st-1"
    assert start_joining(grant, "plan the trip")["session_id"] == "st-2"
    assert api.watch_jobs.run_watch_job_call(grant, "start_job", {"instructions": "check the lights", "profile": "Fam",
                                                       "joins_call": True})["session_id"] == "st-3"
    assert len(server.methods("session.create")) == 3
    # The first joining one is the call's chat.
    server.emit("rt-2", "message.complete", {"text": "Plan", "status": "complete"})
    assert start_joining(grant, "and book the hotel")["session_id"] == "st-2"


def test_the_calls_chat_isnt_filed_as_a_job_and_a_tagged_job_is_archived_if_answered(tags, monkeypatch):
    archived = []
    monkeypatch.setattr(api.voice_calls, "_archive_settled_job", lambda db, sid: archived.append(sid))
    grant = make_jobs()
    # The chat the call took stays listed, as on the phone; a job is filed
    # and, if its turn already ended, archived with its tag.
    assert start_joining(grant, "plan the trip")["session_id"] == "st-1"
    assert start(grant, "research flights")["session_id"] == "st-2"
    assert tags() == {"st-2": {"kind": "job"}}
    assert archived == ["st-2"]


def test_the_calls_chat_closes_after_its_last_request():
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})
    start_joining(grant, "and book the hotel")
    grant.jobs.end()
    time.sleep(0.05)
    assert server.methods("session.close") == [], "the second request still runs there"
    server.emit("rt-1", "message.complete", {"text": "Booked", "status": "complete"})
    for _ in range(100):
        if server.methods("session.close"):
            break
        time.sleep(0.01)
    assert server.methods("session.close") == [{"session_id": "rt-1"}]


def test_a_request_waiting_for_the_calls_chat_can_be_cancelled():
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        assert start_joining(grant, "and book the hotel")["status"] == "accepted"
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    cancelled = api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-2"})
    assert "cancel" in cancelled["message"].lower()
    server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})
    time.sleep(0.1)
    assert len(server.methods("prompt.submit")) == 1, "the cancelled request never goes in"
    assert server.methods("session.interrupt") == []


def test_a_request_cancelled_while_it_goes_into_the_calls_chat_is_stopped():
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})

    def submitted(params):
        if len(server.methods("prompt.submit")) == 2:
            # cancel_job got there while the prompt went in.
            grant.jobs.jobs["watch-2"].status = "cancelled"
        return {"status": "started"}

    server.results["prompt.submit"] = submitted
    answer = start_joining(grant, "and book the hotel")
    assert answer["status"] == "not_started"
    assert server.methods("session.interrupt") == [{"session_id": "rt-1"}]


def test_a_request_started_while_the_calls_chat_is_made_waits_for_that_chat():
    grant = make_jobs()
    server = grant.jobs.server
    answers = []
    worker = threading.Thread(target=lambda: answers.append(start_joining(grant, "and book the hotel")))
    server.on_create = lambda: None if worker.is_alive() or answers else worker.start()
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.2
    try:
        assert start_joining(grant, "plan the trip")["session_id"] == "st-1"
        worker.join(1)
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    assert answers[0]["status"] == "accepted", "it waits for the first request"
    server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})
    wait_for(lambda: len(server.methods("prompt.submit")) == 2)
    assert len(server.methods("session.create")) == 1, "one chat for both"
    assert [p["session_id"] for p in server.methods("prompt.submit")] == ["rt-1", "rt-1"]


def test_a_request_whose_first_chat_never_got_made_makes_its_own():
    grant = make_jobs()
    server = grant.jobs.server
    answers = []
    worker = threading.Thread(target=lambda: answers.append(start_joining(grant, "and book the hotel")))

    def created():
        if worker.is_alive() or answers:
            return
        # The first request is cancelled while its chat is made.
        grant.jobs.jobs["watch-1"].status = "cancelled"
        worker.start()

    server.on_create = created
    assert start_joining(grant, "plan the trip")["status"] == "not_started"
    worker.join(2)
    assert answers[0]["status"] == "started"
    assert answers[0]["session_id"] == "st-2"
    assert grant.jobs.call_chat is grant.jobs.jobs["watch-2"]


def _call_ended_while_a_request_waits():
    grant = make_jobs()
    start_joining(grant, "plan the trip")
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        assert start_joining(grant, "and book the hotel")["status"] == "accepted"
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    grant.jobs.end()
    return grant


def test_a_request_still_waiting_when_the_call_ends_is_sent_once_the_chat_is_free():
    """hermes-conduit issue 3185 (Eric, 2026-11-25): the user asked for it,
    so it goes to the call's chat after the hang-up, as on the phone."""
    grant = _call_ended_while_a_request_waits()
    server = grant.jobs.server
    time.sleep(0.2)
    assert grant.jobs.jobs["watch-2"].status == "starting", "it waits for the chat, not for the call"
    assert not grant.jobs.transport._closed
    server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})
    wait_for(lambda: grant.jobs.jobs["watch-2"].status == "running")
    prompts = server.methods("prompt.submit")
    assert [p["session_id"] for p in prompts] == ["rt-1", "rt-1"]
    assert prompts[1]["text"].endswith("\n\nand book the hotel")
    assert server.methods("session.close") == [], "the chat stays open for the request that waited"
    server.emit("rt-1", "message.complete", {"text": "Booked", "status": "complete"})
    wait_for(lambda: grant.jobs.transport._closed)
    assert server.methods("session.close") == [{"session_id": "rt-1"}]


def test_a_request_waiting_for_the_chat_being_made_when_the_call_ends_is_sent_there():
    grant = make_jobs()
    server = grant.jobs.server
    answers = []
    worker = threading.Thread(target=lambda: answers.append(start_joining(grant, "and book the hotel")))

    def created():
        if worker.is_alive() or answers:
            return
        # The call ends while the first request's chat is made and the
        # second waits for it.
        worker.start()
        wait_for(lambda: "watch-2" in grant.jobs.jobs)
        time.sleep(0.1)
        grant.jobs.end()

    server.on_create = created
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        start_joining(grant, "plan the trip")
        worker.join(2)
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    wait_for(lambda: len(server.methods("prompt.submit")) == 1)
    assert grant.jobs.jobs["watch-2"].status == "starting"
    server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})
    wait_for(lambda: len(server.methods("prompt.submit")) == 2)
    assert [p["session_id"] for p in server.methods("prompt.submit")] == ["rt-1", "rt-1"]
    assert len(server.methods("session.create")) == 1


def test_a_request_waiting_on_a_chat_still_busy_long_after_the_call_ended_is_dropped(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_AFTER_END_WAIT_S", 0.1)
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_CHAT_WAIT_S", 0.05)
    grant = _call_ended_while_a_request_waits()
    server = grant.jobs.server
    wait_for(lambda: grant.jobs.jobs["watch-2"].status == "failed")
    server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})
    wait_for(lambda: grant.jobs.transport._closed)
    assert server.methods("session.close") == [{"session_id": "rt-1"}]
    assert len(server.methods("prompt.submit")) == 1


def test_joins_call_survives_the_sealed_watch_route():
    grant = make_jobs()
    server = grant.jobs.server
    relay = FakeRelay()
    for n, instructions in ((1, "plan the trip"), (2, "and book the hotel")):
        rid, call = sealed(grant, "start_job", {"instructions": instructions, "joins_call": True}, n)
        assert api.watch_tools.answer_watch_call(grant, call, relay=relay) == "answered"
        if n == 1:
            server.emit("rt-1", "message.complete", {"text": "Plan", "status": "complete"})
    assert len(server.methods("session.create")) == 1, "the second request went to the call's chat"
    assert [p["session_id"] for p in server.methods("prompt.submit")] == ["rt-1", "rt-1"]


def test_two_requests_waiting_on_a_chat_never_made_share_the_one_made_next():
    grant = make_jobs()
    server = grant.jobs.server
    answers = []
    workers = [threading.Thread(target=lambda text=text: answers.append(start_joining(grant, text)))
               for text in ("and book the hotel", "and the car")]
    started = []

    def created():
        if started:
            return
        started.append(True)
        # The first request is cancelled while its chat is made, with two
        # more waiting for that chat.
        for worker in workers:
            worker.start()
        wait_for(lambda: len(grant.jobs.jobs) == 3)
        grant.jobs.jobs["watch-1"].status = "cancelled"

    server.on_create = created
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.3
    try:
        assert start_joining(grant, "plan the trip")["status"] == "not_started"
        for worker in workers:
            worker.join(2)
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    assert len(server.methods("session.create")) == 2, "one chat for the two waiting requests"
    made = grant.jobs.call_chat
    assert made is not None and made.session_id == "rt-2"
    server.emit("rt-2", "message.complete", {"text": "Booked", "status": "complete"})
    wait_for(lambda: len(server.methods("prompt.submit")) == 2)
    assert [p["session_id"] for p in server.methods("prompt.submit")] == ["rt-2", "rt-2"]


def test_the_next_request_waits_for_a_cancelled_requests_turn_to_end():
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        assert start_joining(grant, "and book the hotel")["status"] == "accepted"
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-1"})
    time.sleep(0.1)
    assert len(server.methods("prompt.submit")) == 1, "the interrupted turn hasn't ended yet"

    # Hermes ends the interrupted turn: that end is the cancelled request's.
    server.emit("rt-1", "message.complete", {"text": "", "status": "interrupted"})
    wait_for(lambda: len(server.methods("prompt.submit")) == 2)
    assert grant.jobs.jobs["watch-2"].status == "running"
    server.emit("rt-1", "message.complete", {"text": "Booked", "status": "complete"})
    assert grant.jobs.jobs["watch-2"].result == "Booked"


def test_a_cancelled_turn_that_never_ends_holds_the_chat_only_briefly(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_INTERRUPT_END_S", 0.2)
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_CHAT_WAIT_S", 0.05)
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        start_joining(grant, "and book the hotel")
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-1"})
    wait_for(lambda: len(server.methods("prompt.submit")) == 2)


@pytest.mark.parametrize("kind,payload", [
    ("message.complete", {"text": "", "status": "interrupted"}),
    ("message.complete", {"text": "Half a plan", "status": "interrupted"}),
])
def test_a_cancelled_turns_end_after_the_next_request_went_in_is_not_that_requests(monkeypatch, kind, payload):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_INTERRUPT_END_S", 0.0)
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_CHAT_WAIT_S", 0.05)
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        start_joining(grant, "and book the hotel")
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-1"})
    wait_for(lambda: grant.jobs.jobs["watch-2"].status == "running")

    # The interrupt's end comes late, after the next request went in.
    server.emit("rt-1", kind, payload)
    assert grant.jobs.jobs["watch-2"].status == "running"
    assert not grant.jobs.jobs["watch-1"].turn_open
    server.emit("rt-1", "message.complete", {"text": "Booked", "status": "complete"})
    assert grant.jobs.jobs["watch-2"].result == "Booked"


def test_the_next_request_settles_when_a_cancelled_turns_end_never_comes(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_INTERRUPT_END_S", 0.0)
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_CHAT_WAIT_S", 0.05)
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        start_joining(grant, "and book the hotel")
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-1"})
    wait_for(lambda: grant.jobs.jobs["watch-2"].status == "running")

    # No end for the interrupted turn: the next one's own frames come.
    server.emit("rt-1", "message.delta", {"text": "Book"})
    server.emit("rt-1", "message.complete", {"text": "Booked", "status": "complete"})
    assert grant.jobs.jobs["watch-2"].status == "finished"
    assert grant.jobs.jobs["watch-2"].result == "Booked"


@pytest.mark.parametrize("kind,payload,status", [
    ("message.complete", {"text": "Booked", "status": "complete"}, "finished"),
    ("error", {"message": "Provider down"}, "failed"),
])
def test_the_next_requests_own_end_settles_it_once_a_cancelled_turns_end_is_overdue(monkeypatch, kind, payload, status):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_INTERRUPT_END_S", 0.0)
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_CHAT_WAIT_S", 0.05)
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "plan the trip")
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        start_joining(grant, "and book the hotel")
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-1"})
    wait_for(lambda: len(server.methods("prompt.submit")) == 2)

    # The interrupted turn never ends, and the next one's end is its only frame.
    server.emit("rt-1", kind, payload)
    assert grant.jobs.jobs["watch-2"].status == status


def test_an_approval_from_a_cancelled_turn_isnt_the_waiting_requests(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_JOB_CHAT_WAIT_S", 0.05)
    grant = make_jobs()
    server = grant.jobs.server
    start_joining(grant, "clean the logs")
    original = api.watch_jobs.WATCH_JOB_START_ANSWER_S
    api.watch_jobs.WATCH_JOB_START_ANSWER_S = 0.1
    try:
        start_joining(grant, "and the caches")
    finally:
        api.watch_jobs.WATCH_JOB_START_ANSWER_S = original
    api.watch_jobs.run_watch_job_call(grant, "cancel_job", {"job_id": "watch-1"})

    # The interrupted turn asks before its end: the next request still waits.
    server.emit("rt-1", "approval.request", {"request_id": "appr-late", "command": "rm -rf /var/log/old",
                                              "description": "Delete old logs"})
    assert len(server.methods("prompt.submit")) == 1
    assert grant.jobs.jobs["watch-2"].status == "starting"
    assert grant.jobs.jobs["watch-2"].approval is None


def test_a_kept_job_cancelled_as_its_prompt_went_in_is_settled_in_its_registry(monkeypatch, tmp_path):
    failed = []
    tool = types.SimpleNamespace(copy_for=lambda home: None, adopt=lambda *args, **kwargs: None,
                                 call_start_failed=lambda home, sid, error: failed.append((sid, error)))
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: tool)
    monkeypatch.setattr(api.core, "_profile_dir", lambda name: tmp_path / "profiles" / name)
    grant = make_jobs(profile="coder")
    def cancel_on_submit(params):
        api.watch_jobs.run_watch_job_call(grant, "cancel_job", {})
        return {"status": "started"}
    grant.jobs.server.results["prompt.submit"] = cancel_on_submit
    assert start(grant, "Check the build logs")["status"] == "not_started"
    assert failed == [("st-1", "cancelled before it started")]


def test_under_the_gateway_watch_jobs_use_the_authority_not_the_tui_registry(monkeypatch):
    # hermes-conduit#1618: the listener loads the TUI gateway, whose chats no client sees.
    server = types.ModuleType("tui_gateway.server")
    server.dispatch = lambda req, transport=None: None
    server._sessions = {}
    monkeypatch.setitem(sys.modules, "tui_gateway.server", server)
    monkeypatch.delitem(sys.modules, "gateway.run_api", raising=False)
    assert api.watch_jobs._tui_session_api() is server
    assert api.watch_jobs._hermes_session_api() is server

    run_api = types.ModuleType("gateway.run_api")
    run_api._ACTIVE_RUNNER = types.SimpleNamespace()
    monkeypatch.setitem(sys.modules, "gateway.run_api", run_api)
    authority_api = object()
    monkeypatch.setattr(api.core, "_authority_session_api", lambda: authority_api)
    assert api.watch_jobs._tui_session_api() is None
    assert api.watch_jobs._hermes_session_api() is authority_api
    # No authority to reach: no chats, never the TUI registry.
    monkeypatch.setattr(api.core, "_authority_session_api", lambda: None)
    assert api.watch_jobs._hermes_session_api() is None


# --- A Watch call into the bot's Bot Chat (issue 4309) -------------------------

class BotChatHermes(FakeHermes):
    """A Hermes whose bot has a Bot Chat: an exact-title session.list finds its
    tip, and a resume gives this transport a runtime of it."""

    def __init__(self, running=False, pending=None):
        super().__init__()
        self.running = running
        self.pending = pending
        # Run as a session.close is taken, before Hermes answers it.
        self.on_close = None
        # Run as a session.resume is answered, before its answer reaches us.
        self.on_resume = None

    def dispatch(self, req, transport=None):
        method, params = req["method"], req["params"]
        if method == "session.close" and self.on_close:
            self.on_close()
        if method == "session.list":
            with self.lock:
                self.calls.append((method, dict(params)))
            row = {"id": "bot-root", "resolved_id": "bot-tip", "title": "Bot Chat #3", "root_title": "Bot Chat"}
            return {"jsonrpc": "2.0", "id": req["id"], "result": {"sessions": [row]}}
        if method == "session.resume":
            with self.lock:
                self.calls.append((method, dict(params)))
            self._sessions["bot-run"] = {"transport": transport}
            result = {"session_id": "bot-run", "stored_session_id": "bot-tip", "running": self.running}
            if self.pending is not None:
                result["pending"] = self.pending
            if self.on_resume:
                self.on_resume()
            return {"jsonrpc": "2.0", "id": req["id"], "result": result}
        return super().dispatch(req, transport)


def test_a_watch_calls_requests_run_in_the_bots_bot_chat(monkeypatch, tags):
    """Eric 2026-12-10: the call's first ordinary request resumes the bot's Bot
    Chat instead of making a chat, and its later ones follow it there. It is
    the bot's own chat, never a job's: no work registry row, no Voice Jobs tag."""
    adopted = []
    monkeypatch.setattr(api.watch_jobs, "_keep_in_registry", lambda *args: adopted.append(args))
    server = BotChatHermes()
    grant = make_jobs(server, profile="Raiden")
    answer = start_joining(grant, "check the deploy")
    assert answer["status"] == "started" and answer["session_id"] == "bot-tip"
    assert server.methods("session.list") == [{"title": "Bot Chat", "include_hidden": True, "limit": 5,
                                               "profile": "Raiden"}]
    assert server.methods("session.resume") == [{"session_id": "bot-tip", "omit_messages": True, "profile": "Raiden"}]
    assert server.methods("session.create") == [] and adopted == []
    assert server.methods("prompt.submit")[0]["session_id"] == "bot-run"
    server.emit("bot-run", "message.complete", {"text": "It's green.", "status": "complete"})
    assert start_joining(grant, "then tag it")["status"] == "started"
    assert [p["session_id"] for p in server.methods("prompt.submit")] == ["bot-run", "bot-run"]
    assert "bot-tip" not in tags()
    # Work kept apart still gets a chat of its own.
    assert start(grant, "Summarise my inbox")["status"] == "started"
    assert len(server.methods("session.create")) == 1


def test_a_call_on_a_fresh_chat_leaves_the_bots_bot_chat_alone(tmp_path, tags):
    """Eric 2026-12-29: a call the user started on a fresh chat runs its
    ordinary requests in one chat of its own on the bot, and a renewal, which
    may leave the choice out, keeps them there."""
    server, relay = BotChatHermes(), RenewingRelay()
    first, old = open_jobs_grant(tmp_path, server, relay, fresh_chat=True)
    assert first["fresh_chat"] is True
    assert start_joining(old, "how did I sleep")["status"] == "started"
    server.emit("rt-1", "message.complete", {"text": "Well.", "status": "complete"})
    renewed, new = open_jobs_grant(tmp_path, server, relay, carry_jobs_from=old.grant_id)
    assert renewed["fresh_chat"] is True and new.fresh_chat is True
    assert start_joining(new, "and today's plan")["status"] == "started"
    assert [p["session_id"] for p in server.methods("prompt.submit")] == ["rt-1", "rt-1"]
    [created] = server.methods("session.create")
    assert created["profile"] == "coder"
    assert server.methods("session.list") == [] and server.methods("session.resume") == []


def test_a_grant_says_fresh_chat_only_when_asked(tmp_path):
    server = FakeHermes()
    plain, grant = open_jobs_grant(tmp_path, server, RenewingRelay())
    assert "fresh_chat" not in plain and grant.fresh_chat is False
    off, _ = open_jobs_grant(tmp_path, server, RenewingRelay(), fresh_chat=False)
    assert "fresh_chat" not in off
    with pytest.raises(api.core.TokenError) as refused:
        open_jobs_grant(tmp_path, server, RenewingRelay(), fresh_chat="yes")
    assert refused.value.status == 400


def test_a_request_waits_for_another_devices_turn_in_the_bot_chat_to_end():
    """The Bot Chat is shared: a turn typed on the phone that runs when the call
    sends is never read as the job's, so the request waits for its end."""
    server = BotChatHermes(running=True)
    grant = make_jobs(server)
    answers = []
    thread = threading.Thread(target=lambda: answers.append(start_joining(grant, "check the deploy")))
    thread.start()
    deadline = time.monotonic() + 5
    while not server.methods("session.resume") and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    assert server.methods("prompt.submit") == []
    # The typed turn's end isn't the job's result.
    server.emit("bot-run", "message.complete", {"text": "Typed reply.", "status": "complete"})
    thread.join(5)
    assert answers and answers[0]["status"] == "started"
    assert len(server.methods("prompt.submit")) == 1
    job = grant.jobs.jobs["watch-1"]
    assert job.status == "running" and job.result == ""
    # Later requests wait the same way.
    server.emit("bot-run", "message.complete", {"text": "Deploy is green.", "status": "complete"})
    server.emit("bot-run", "message.start", {})
    later = []
    thread = threading.Thread(target=lambda: later.append(start_joining(grant, "then tag it")))
    thread.start()
    time.sleep(0.2)
    assert len(server.methods("prompt.submit")) == 1
    # The typed turn's end is heard before the waiting request may take the
    # chat, however slowly it's handled: it never settles that request.
    handle = grant.jobs._event

    def slow_event(kind, sid, payload, *rest):
        if kind == "message.complete":
            time.sleep(0.2)
        handle(kind, sid, payload, *rest)

    grant.jobs._event = slow_event
    server.emit("bot-run", "message.complete", {"text": "Another typed reply.", "status": "complete"})
    thread.join(5)
    assert later and later[0]["status"] == "started" and len(server.methods("prompt.submit")) == 2
    job = grant.jobs.jobs["watch-2"]
    assert job.status == "running" and job.result == ""


def test_a_bot_chat_that_stays_busy_fails_the_request(monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "WATCH_BOT_CHAT_BUSY_WAIT_S", 0.1)
    server = BotChatHermes(running=True)
    grant = make_jobs(server)
    answer = start_joining(grant, "check the deploy")
    assert answer["status"] == "not_started" and "stayed busy" in answer["message"]
    assert server.methods("prompt.submit") == []
    assert server.methods("session.close") == [{"session_id": "bot-run"}]
    # With its view gone no events come: the next resume reads the chat afresh.
    assert grant.jobs.chat_running == {} and grant.jobs.chat_queued == {}


def test_an_event_hermes_sends_before_closing_a_busy_bot_chat_sets_no_state_again(monkeypatch):
    """The view's last events come before the close is answered: what the call
    knew of the chat is dropped after them, so the next resume reads afresh."""
    monkeypatch.setattr(api.watch_jobs, "WATCH_BOT_CHAT_BUSY_WAIT_S", 0.1)
    server = BotChatHermes(running=True)
    server.on_close = lambda: server.emit("bot-run", "session.info", {"pending": [{"status": "queued"}]})
    grant = make_jobs(server)
    answer = start_joining(grant, "check the deploy")
    assert answer["status"] == "not_started"
    assert server.methods("session.close") == [{"session_id": "bot-run"}]
    assert grant.jobs.chat_running == {} and grant.jobs.chat_queued == {}


def test_a_failed_close_of_a_busy_bot_chat_leaves_no_stale_wait(monkeypatch):
    """Notifier #1457: the close goes unanswered (Hermes may close the view
    anyway): its events set no state, and a later one heard before Hermes let
    the view go never makes the next request wait out a turn that ended."""
    monkeypatch.setattr(api.watch_jobs, "WATCH_BOT_CHAT_BUSY_WAIT_S", 0.1)
    server = BotChatHermes(running=True)
    server.fail["session.close"] = "rpc timeout"
    server.on_close = lambda: server.emit("bot-run", "session.info", {"pending": [{"status": "queued"}]})
    grant = make_jobs(server)
    answer = start_joining(grant, "check the deploy")
    assert answer["status"] == "not_started"
    assert server.methods("session.close") == [{"session_id": "bot-run"}]
    assert grant.jobs.chat_running == {} and grant.jobs.chat_queued == {}
    # The view lingered: a turn's start reaches it, and its end never does.
    server.emit("bot-run", "message.start", {})
    assert grant.jobs.chat_running == {"bot-run": True}
    server.running = False
    monkeypatch.setattr(api.watch_jobs, "WATCH_BOT_CHAT_BUSY_WAIT_S", 30)
    began = time.monotonic()
    assert start_joining(grant, "then tag it")["status"] == "started"
    assert time.monotonic() - began < 5
    assert len(server.methods("prompt.submit")) == 1
    assert grant.jobs.chat_unclosed == set()


def test_a_turns_end_heard_while_resuming_after_a_failed_close_beats_the_snapshot(monkeypatch):
    """Notifier #1468 review: after a failed close the next resume's snapshot
    wins over what the call kept, but not over the end of the snapshot's turn
    heard while that resume was out, or the request waits out a turn that
    ended."""
    monkeypatch.setattr(api.watch_jobs, "WATCH_BOT_CHAT_BUSY_WAIT_S", 0.1)
    server = BotChatHermes(running=True)
    server.fail["session.close"] = "rpc timeout"
    grant = make_jobs(server)
    assert start_joining(grant, "check the deploy")["status"] == "not_started"
    assert grant.jobs.chat_unclosed == {"bot-run"}
    server.on_resume = lambda: server.emit("bot-run", "message.complete", {"text": "Typed reply.", "status": "complete"})
    monkeypatch.setattr(api.watch_jobs, "WATCH_BOT_CHAT_BUSY_WAIT_S", 30)
    began = time.monotonic()
    assert start_joining(grant, "then tag it")["status"] == "started"
    assert time.monotonic() - began < 5
    assert len(server.methods("prompt.submit")) == 1


def test_a_failed_close_of_the_calls_own_session_lets_the_next_resume_read_it_afresh():
    """The same mark when the call's session closes once its last request is
    done and that close goes unanswered."""
    server = BotChatHermes()
    grant = make_jobs(server)
    assert start_joining(grant, "check the deploy")["status"] == "started"
    server.emit("bot-run", "message.complete", {"text": "It's green.", "status": "complete"})
    server.fail["session.close"] = "rpc timeout"
    assert api.watch_tools._close_watch_grant_here(grant)
    wait_for(lambda: server.methods("session.close") == [{"session_id": "bot-run"}])
    wait_for(lambda: "bot-run" in grant.jobs.chat_unclosed)


def test_an_event_hermes_sends_before_closing_the_calls_bot_chat_sets_no_state_again():
    """The same once the call ends and its Bot Chat's view closes."""
    server = BotChatHermes()
    grant = make_jobs(server)
    assert start_joining(grant, "check the deploy")["status"] == "started"
    server.emit("bot-run", "message.complete", {"text": "It's green.", "status": "complete"})
    server.on_close = lambda: server.emit("bot-run", "message.start", {})
    assert api.watch_tools._close_watch_grant_here(grant)
    wait_for(lambda: server.methods("session.close") == [{"session_id": "bot-run"}])
    wait_for(lambda: grant.jobs.transport._closed)
    assert grant.jobs.chat_running == {} and grant.jobs.chat_queued == {}


def test_a_request_cancelled_while_the_bot_chat_was_busy_leaves_no_stale_wait(monkeypatch):
    """Cancelled while another device's turn ran: its view closes, and with it
    what the call knew of the chat, so the next request reads it afresh."""
    server = BotChatHermes(running=True)
    grant = make_jobs(server)
    answers = []
    thread = threading.Thread(target=lambda: answers.append(start_joining(grant, "check the deploy")))
    thread.start()
    deadline = time.monotonic() + 5
    while not server.methods("session.resume") and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    grant.jobs.cancel({"job_id": "watch-1"})
    thread.join(5)
    assert server.methods("prompt.submit") == []
    assert grant.jobs.chat_running == {} and grant.jobs.chat_queued == {}
    server.running = False
    assert start_joining(grant, "then tag it")["status"] == "started"
    assert len(server.methods("prompt.submit")) == 1


def test_a_request_waits_for_another_devices_turn_queued_in_the_bot_chat():
    """A turn typed on the phone that waits behind the running one starts the
    moment it ends: the request waits for that one too, never sent behind it."""
    queued = {"admission_id": "adm-2", "status": "queued", "text": "and the logs?"}
    server = BotChatHermes(running=True, pending=[{"admission_id": "adm-1", "status": "started"}, queued])
    grant = make_jobs(server)
    answers = []
    thread = threading.Thread(target=lambda: answers.append(start_joining(grant, "check the deploy")))
    thread.start()
    deadline = time.monotonic() + 5
    while not server.methods("session.resume") and time.monotonic() < deadline:
        time.sleep(0.01)
    server.emit("bot-run", "message.complete", {"text": "Typed reply.", "status": "complete"})
    time.sleep(0.2)
    assert server.methods("prompt.submit") == []
    # The queued turn starts, and leaves the line.
    server.emit("bot-run", "message.start", {})
    server.emit("bot-run", "session.info", {"pending": [{**queued, "status": "started"}], "running": True})
    time.sleep(0.1)
    assert server.methods("prompt.submit") == []
    server.emit("bot-run", "message.complete", {"text": "Logs are clean.", "status": "complete"})
    thread.join(5)
    assert answers and answers[0]["status"] == "started" and len(server.methods("prompt.submit")) == 1
    job = grant.jobs.jobs["watch-1"]
    assert job.status == "running" and job.result == ""
