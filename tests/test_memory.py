import importlib.util
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_memory", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


class FakeProvider:
    def __init__(self, name="honcho", available=True, block="## Honcho\nuser likes tea", recall="## Recall\nlikes tea"):
        self.name = name
        self.available = available
        self.block = block
        self.recall = recall
        self.initialized = []
        self.prefetched = []
        self.shut_down = False
        self.synced = False

    def is_available(self):
        return self.available

    def initialize(self, session_id, **kwargs):
        self.initialized.append((session_id, kwargs))

    def system_prompt_block(self):
        if isinstance(self.block, Exception):
            raise self.block
        return self.block

    def prefetch(self, query, *, session_id=""):
        self.prefetched.append((query, session_id))
        if isinstance(self.recall, Exception):
            raise self.recall
        return self.recall

    def sync_turn(self, *args, **kwargs):
        self.synced = True

    def shutdown(self):
        self.shut_down = True


class VoiceProvider(FakeProvider):
    def __init__(self, voice="[About the user]\n- Allergic to peanuts."):
        super().__init__(name="nyx", block=RuntimeError("generic tool prompt must not be read"))
        self.voice = voice
        self.voice_reads = 0

    def voice_prompt_block(self):
        self.voice_reads += 1
        if isinstance(self.voice, Exception):
            raise self.voice
        return self.voice


@pytest.fixture
def hermes(monkeypatch):
    """Stub the Hermes side: config, built-in snapshot, provider loader."""
    state = types.SimpleNamespace(config={"memory": {}}, builtin="", providers={}, loads=[])

    def load(name):
        state.loads.append(name)
        return state.providers.get(name)

    agent_pkg = types.ModuleType("agent")
    memory_provider = types.ModuleType("agent.memory_provider")
    # Same sentinels as Hermes' agent/memory_provider.py.
    memory_provider.is_core_memory_provider = lambda name: str(name or "").strip().lower() in {
        "", "default", "builtin", "built-in", "none"}
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.memory_provider", memory_provider)
    monkeypatch.setattr(api.memory, "_hermes_memory_config", lambda: state.config)
    monkeypatch.setattr(api.memory, "_hermes_builtin_memory", lambda config: state.builtin)
    monkeypatch.setattr(api.memory, "_hermes_load_memory_provider", load)
    monkeypatch.setattr(api.memory, "_memory_provider_init_kwargs", lambda: {"platform": api.memory.MEMORY_PLATFORM})
    monkeypatch.setattr(api.memory, "_memory_providers", api.memory._MemoryProviders())
    monkeypatch.setattr(api.memory, "_memory_limiter", api.core._MintLimiter(api.memory.MEMORY_RECALL_LIMIT, api.memory.MEMORY_RECALL_WINDOW_S))
    monkeypatch.setattr(api.memory, "_memory_context_limiter",
                        api.core._MintLimiter(api.memory.MEMORY_CONTEXT_LIMIT, api.memory.MEMORY_CONTEXT_WINDOW_S))
    return state


@pytest.fixture
def client(hermes):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_context_is_the_builtin_snapshot(hermes):
    hermes.builtin = "MEMORY (your personal notes)\nprefers metric"
    assert api.memory.memory_context() == {
        "available": True, "provider": "builtin", "recall": False, "context": "MEMORY (your personal notes)\nprefers metric",
        "voice_recall_timeout_ms": 750}


def test_context_offers_recall_for_the_external_provider_without_its_tool_block(hermes):
    hermes.builtin = "notes"
    hermes.config = {"memory": {"provider": "honcho"}}
    provider = hermes.providers["honcho"] = FakeProvider()
    result = api.memory.memory_context()
    assert result == {"available": True, "provider": "honcho", "recall": True, "context": "notes",
                      "voice_recall_timeout_ms": 750}
    assert provider.initialized == [(api.memory.MEMORY_SESSION_ID, {"platform": api.memory.MEMORY_PLATFORM})]
    assert not provider.synced


def test_context_with_nothing_stored_is_disabled(hermes):
    assert api.memory.memory_context() == {"available": False, "provider": None, "recall": False, "context": "", "reason": "disabled",
                                           "voice_recall_timeout_ms": 750}


@pytest.mark.parametrize("name", ["", "builtin", "default", "none", " Built-in "])
def test_core_provider_names_mean_no_external_provider(hermes, name):
    hermes.config = {"memory": {"provider": name}}
    hermes.builtin = "notes"
    result = api.memory.memory_context()
    assert result["provider"] == "builtin" and result["recall"] is False
    assert hermes.loads == []


def test_context_without_hermes_memory_modules_is_unsupported(hermes, monkeypatch):
    def missing(config):
        raise ModuleNotFoundError("No module named 'tools'", name="tools")

    monkeypatch.setattr(api.memory, "_hermes_builtin_memory", missing)
    assert api.memory.memory_context() == {"available": False, "reason": "unsupported", "provider": None, "recall": False, "context": "",
                                           "voice_recall_timeout_ms": 750}


def test_a_broken_import_inside_hermes_is_not_reported_as_missing(hermes, monkeypatch):
    def broken(config):
        raise ModuleNotFoundError("No module named 'ruamel'", name="ruamel")

    monkeypatch.setattr(api.memory, "_hermes_builtin_memory", broken)
    with pytest.raises(ModuleNotFoundError):
        api.memory.memory_context()


def test_context_is_clipped(hermes):
    hermes.builtin = "x" * 20000
    assert len(api.memory.memory_context()["context"]) == api.memory.MEMORY_CONTEXT_MAX_CHARS


def test_unavailable_or_failing_provider_falls_back_to_builtin(hermes):
    hermes.builtin = "notes"
    hermes.config = {"memory": {"provider": "mem0"}}
    hermes.providers["mem0"] = FakeProvider("mem0", available=False)
    assert api.memory.memory_context() == {"available": True, "provider": "builtin", "recall": False, "context": "notes",
                                           "voice_recall_timeout_ms": 750}


def test_provider_init_failure_never_breaks_the_route(hermes):
    class Exploding(FakeProvider):
        def initialize(self, session_id, **kwargs):
            raise RuntimeError("connect https://honcho.internal?key=secret failed")

    hermes.config = {"memory": {"provider": "honcho"}}
    hermes.providers["honcho"] = Exploding()
    assert api.memory.memory_context()["reason"] == "disabled"


def test_an_external_provider_alone_offers_recall_only(hermes):
    hermes.config = {"memory": {"provider": "honcho"}}
    hermes.providers["honcho"] = FakeProvider(block=RuntimeError("never called"))
    assert api.memory.memory_context() == {"available": True, "provider": "honcho", "recall": True, "context": "",
                                           "voice_recall_timeout_ms": 750}


def test_voice_provider_supplies_startup_facts_without_a_recall_or_write(hermes):
    hermes.config = {"memory": {"provider": "nyx"}}
    provider = hermes.providers["nyx"] = VoiceProvider()
    result = api.memory.memory_context()
    assert result == {"available": True, "provider": "nyx", "recall": True,
                      "context": "[About the user]\n- Allergic to peanuts.", "voice_recall_timeout_ms": 750}
    assert provider.voice_reads == 1
    assert provider.prefetched == [] and not provider.synced


def test_voice_facts_precede_builtin_notes_and_remain_fresh(hermes):
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.builtin = "Older builtin notes."
    provider = hermes.providers["nyx"] = VoiceProvider("Current preference: tea.")
    assert api.memory.memory_context()["context"] == "Current preference: tea.\n\nOlder builtin notes."
    provider.voice = "Current preference: coffee."
    assert api.memory.memory_context()["context"] == "Current preference: coffee.\n\nOlder builtin notes."


def test_huge_builtin_notes_cannot_crowd_out_voice_constraints(hermes):
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.builtin = "x" * 20000
    provider = hermes.providers["nyx"] = VoiceProvider("Do not serve peanuts.")
    result = api.memory.memory_context()
    assert result["context"] == provider.voice
    assert len(result["context"]) <= api.memory.MEMORY_CONTEXT_MAX_CHARS


def test_voice_context_budget_keeps_complete_evidence_lines(hermes, monkeypatch):
    monkeypatch.setattr(api.memory, "MEMORY_CONTEXT_MAX_CHARS", 100)
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.builtin = "- I live in London.\n" + "x" * 200
    provider = hermes.providers["nyx"] = VoiceProvider("- I can eat " + "x" * 100 + " but NOT peanuts.\n- I am allergic to peanuts.")
    result = api.memory.memory_context()["context"]
    assert len(result) <= 100
    assert "- I am allergic to peanuts." in result
    assert "- I live in London." in result
    assert "I can eat" not in result  # The qualifying negation must not be cut off.


@pytest.mark.parametrize("value", [None, 7, "not a callable"])
def test_noncallable_voice_attribute_preserves_legacy_snapshot(hermes, value):
    hermes.config = {"memory": {"provider": "honcho"}}
    hermes.builtin = "x" * 20000
    provider = hermes.providers["honcho"] = FakeProvider()
    provider.voice_prompt_block = value
    assert api.memory.memory_context()["context"] == api.memory._clip_block(hermes.builtin, 8000)
    assert provider.prefetched == [] and not provider.synced


def test_legacy_provider_properties_are_not_evaluated(hermes):
    class Legacy(FakeProvider):
        @property
        def voice_prompt_block(self):
            raise RuntimeError("an unrelated provider property must not execute")
    hermes.config = {"memory": {"provider": "legacy"}}
    hermes.builtin = "notes"
    hermes.providers["legacy"] = Legacy()
    assert api.memory.memory_context()["context"] == "notes"


@pytest.mark.parametrize("value", [None, 123, {"facts": "not the agreed text contract"},
                                  RuntimeError("GET https://private.host/?key=SECRET failed")])
def test_bad_voice_context_falls_back_to_builtin_notes(hermes, value):
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.builtin = "Builtin notes."
    hermes.providers["nyx"] = VoiceProvider(value)
    assert api.memory.memory_context() == {"available": True, "provider": "nyx", "recall": True,
                                           "context": "Builtin notes.", "voice_recall_timeout_ms": 750}


def test_empty_voice_capability_keeps_recall_available(hermes):
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.providers["nyx"] = VoiceProvider("  ")
    assert api.memory.memory_context() == {"available": True, "provider": "nyx", "recall": True, "context": "",
                                           "voice_recall_timeout_ms": 750}
    hermes.builtin = "x" * 20000
    assert api.memory.memory_context()["context"] == api.memory._clip_block(hermes.builtin, 8000)


def test_voice_context_runs_inside_its_profile_context(hermes):
    import contextvars
    current = contextvars.ContextVar("test_voice_profile", default="unexpected")
    class Scoped(VoiceProvider):
        def voice_prompt_block(self):
            return "Owner: " + current.get()
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.providers["nyx"] = Scoped()
    for name in ("Alice", "Bob"):
        token = current.set(name)
        try:
            assert api.memory.memory_context(name)["context"] == "Owner: " + name
        finally:
            current.reset(token)


def test_voice_context_and_recall_share_the_provider_lock(hermes):
    active, peak = [0], [0]
    lock = threading.Lock()
    def guarded():
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.02)
        with lock:
            active[0] -= 1
        return "facts"
    provider = VoiceProvider()
    provider.voice_prompt_block = guarded
    provider.prefetch = lambda *a, **k: guarded()
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.providers["nyx"] = provider
    results = []
    threads = [threading.Thread(target=lambda: results.append(api.memory.memory_context("a"))),
               threading.Thread(target=lambda: results.append(api.memory.run_memory_recall("tea", "a")))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)
        assert not thread.is_alive()
    assert len(results) == 2 and peak[0] == 1


def test_a_hung_voice_context_falls_back_in_time_and_other_profiles_work(hermes, monkeypatch):
    monkeypatch.setattr(api.memory, "MEMORY_VOICE_CONTEXT_TIMEOUT_S", 0.05)
    release = threading.Event()
    class Hanging(VoiceProvider):
        def voice_prompt_block(self):
            release.wait(2)
            return "late"
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.builtin = "Builtin notes."
    hermes.providers["nyx"] = Hanging()
    try:
        began = time.monotonic()
        assert api.memory.memory_context("hung")["context"] == "Builtin notes."
        assert time.monotonic() - began < 0.5
        # Still running: the next call falls back too (the provider is busy).
        assert api.memory.memory_context("hung")["context"] == "Builtin notes."
        hermes.providers["nyx"] = VoiceProvider("other profile")
        assert api.memory.memory_context("other")["context"] == "other profile\n\nBuiltin notes."
    finally:
        release.set()


def test_a_slow_voice_read_does_not_refuse_the_calls_recall(hermes, monkeypatch):
    monkeypatch.setattr(api.memory, "MEMORY_VOICE_CONTEXT_TIMEOUT_S", 0.05)
    class Slow(VoiceProvider):
        def voice_prompt_block(self):
            time.sleep(0.3)
            return "late"
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.builtin = "Builtin notes."
    provider = hermes.providers["nyx"] = Slow()
    assert api.memory.memory_context("slow")["context"] == "Builtin notes."
    # The provider is slow, not hung: recall waits for the voice read to finish.
    assert api.memory.run_memory_recall("tea", "slow")["available"] is True
    assert provider.prefetched


def test_voice_context_route_remains_private_and_readonly(client, hermes):
    hermes.config = {"memory": {"provider": "nyx"}}
    provider = hermes.providers["nyx"] = VoiceProvider()
    response = client.get(f"{BASE}/memory/context")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["context"] == provider.voice
    assert provider.prefetched == [] and not provider.synced


def test_voice_context_route_keeps_backend_errors_private(client, hermes):
    hermes.config = {"memory": {"provider": "nyx"}}
    hermes.builtin = "Builtin notes."
    hermes.providers["nyx"] = VoiceProvider(RuntimeError("private.host key=SECRET"))
    response = client.get(f"{BASE}/memory/context")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["context"] == "Builtin notes."
    assert "private.host" not in response.text and "SECRET" not in response.text


def test_provider_is_cached_per_profile_and_rebuilt_on_change(hermes):
    hermes.config = {"memory": {"provider": "honcho"}}
    honcho = hermes.providers["honcho"] = FakeProvider()
    hermes.providers["mem0"] = FakeProvider("mem0")
    api.memory.memory_context("a")
    api.memory.memory_context("a")
    api.memory.memory_context("b")
    assert hermes.loads == ["honcho", "honcho"]
    hermes.config = {"memory": {"provider": "mem0"}}
    assert api.memory.memory_context("a")["provider"] == "mem0"
    # The old provider shuts down on its own thread, off the request path.
    deadline = time.monotonic() + 2
    while not honcho.shut_down and time.monotonic() < deadline:
        time.sleep(0.01)
    assert honcho.shut_down


def test_an_unavailable_provider_is_retried_later(hermes):
    now = [0.0]
    api.memory._memory_providers.clock = lambda: now[0]
    hermes.config = {"memory": {"provider": "honcho"}}
    api.memory.memory_context()
    hermes.providers["honcho"] = FakeProvider()
    assert api.memory.memory_context()["recall"] is False
    now[0] += api.memory.MEMORY_PROVIDER_RETRY_S
    assert api.memory.memory_context()["recall"] is True


def test_concurrent_requests_start_one_provider(hermes):
    started = []

    def slow_start(name):
        started.append(name)
        time.sleep(0.05)
        return FakeProvider()

    cache = api.memory._MemoryProviders()
    threads = [threading.Thread(target=cache.get, args=("", "honcho"), kwargs={"start": slow_start}) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert started == ["honcho"]


def test_concurrent_recalls_on_one_profile_never_overlap(hermes):
    hermes.config = {"memory": {"provider": "honcho"}}
    provider = hermes.providers["honcho"] = FakeProvider()
    active, peak, lock = [0], [0], threading.Lock()

    def prefetch(query, session_id=""):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.02)
        with lock:
            active[0] -= 1
        return "r"

    provider.prefetch = prefetch
    results = []
    threads = [threading.Thread(target=lambda: results.append(api.memory.run_memory_recall("tea", "p"))) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [{"available": True, "results": "r"}] * 6
    assert peak[0] == 1


@pytest.mark.parametrize("hang_in", ["initialize", "prefetch"])
def test_a_hung_provider_fails_fast_and_spares_other_profiles(hermes, monkeypatch, hang_in):
    monkeypatch.setattr(api.memory, "MEMORY_TIMEOUT_S", 0.2)
    release = threading.Event()

    class Hanging(FakeProvider):
        def initialize(self, session_id, **kwargs):
            if hang_in == "initialize":
                release.wait(5)

        def prefetch(self, query, *, session_id=""):
            if hang_in == "prefetch":
                release.wait(5)
            return "r"

    providers = {"hung": Hanging(), "ok": FakeProvider()}
    monkeypatch.setattr(api.memory, "_hermes_load_memory_provider", lambda name: providers.pop(key[0]))
    hermes.config = {"memory": {"provider": "honcho"}}
    key = ["hung"]
    try:
        with pytest.raises(api.core.TokenError) as err:
            api.memory.run_memory_recall("tea", "hung")
        assert err.value.status == 504
        # The same profile now fails at once instead of queueing behind the hung call.
        began = time.monotonic()
        with pytest.raises(api.core.TokenError) as err:
            api.memory.run_memory_recall("tea", "hung")
        assert err.value.status == 503
        assert time.monotonic() - began < 0.1
        # Other profiles are unaffected.
        key[0] = "ok"
        assert api.memory.run_memory_recall("tea", "ok") == {"available": True, "results": "## Recall\nlikes tea"}
    finally:
        release.set()
    # Once the hung call returns, the profile recovers.
    for _ in range(50):
        if not api.memory._memory_providers._entries["hung"].stuck:
            break
        time.sleep(0.01)
    assert api.memory.run_memory_recall("tea", "hung")["available"] is True


def test_in_flight_requests_are_capped_per_profile(monkeypatch):
    cache = api.memory._MemoryProviders()
    for _ in range(api.memory.MEMORY_MAX_IN_FLIGHT):
        cache.enter("a")
    with pytest.raises(api.core.TokenError) as err:
        cache.enter("a")
    assert err.value.status == 503
    cache.enter("b")
    cache.leave("a")
    cache.enter("a")


def test_profiles_differing_in_case_get_their_own_provider(hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_constants", None)  # key on the profile name itself
    hermes.config = {"memory": {"provider": "honcho"}}
    hermes.providers["honcho"] = FakeProvider()
    api.memory.memory_context("Work")
    api.memory.memory_context("work")
    assert hermes.loads == ["honcho", "honcho"]
    assert api.memory._memory_cache_key("Work") == "Work" and api.memory._memory_cache_key(" Current ") == ""


def test_dropped_profiles_leave_no_entries(hermes):
    hermes.config = {"memory": {"provider": "honcho"}}
    hermes.providers["honcho"] = FakeProvider()
    api.memory.memory_context("a")
    hermes.config = {"memory": {}}
    api.memory.memory_context("a")
    assert api.memory._memory_providers._entries == {}


def test_context_is_rate_limited_per_profile(hermes, monkeypatch):
    monkeypatch.setattr(api.memory, "_memory_context_limiter", api.core._MintLimiter(1, 60.0, message="slow down"))
    api.memory.memory_context(limiter_key="a")
    api.memory.memory_context(limiter_key="b")
    with pytest.raises(api.core.TokenError) as err:
        api.memory.memory_context(limiter_key="a")
    assert err.value.status == 429


def test_an_older_hermes_missing_a_name_is_unsupported(hermes, monkeypatch):
    def old(config):
        raise ImportError("cannot import name 'get_memory_dir'", name="tools.memory_tool")

    monkeypatch.setattr(api.memory, "_hermes_builtin_memory", old)
    assert api.memory.memory_context()["reason"] == "unsupported"


def test_recall_uses_the_provider_prefetch(hermes):
    hermes.config = {"memory": {"provider": "honcho"}}
    provider = hermes.providers["honcho"] = FakeProvider(recall="r" * 9000)
    result = api.memory.run_memory_recall("  what   tea ")
    assert provider.prefetched == [("what tea", api.memory.MEMORY_SESSION_ID)]
    assert result["available"] is True
    assert len(result["results"]) == api.memory.MEMORY_RECALL_MAX_CHARS
    assert not provider.synced


def test_recall_without_a_provider_is_not_an_error(hermes):
    assert api.memory.run_memory_recall("tea") == {"available": False, "results": ""}


def test_a_hermes_without_external_providers_uses_builtin_only(hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent.memory_provider", None)  # import raises ModuleNotFoundError
    hermes.config = {"memory": {"provider": "honcho"}}
    hermes.providers["honcho"] = FakeProvider()
    hermes.builtin = "notes"
    assert api.memory.memory_context()["provider"] == "builtin"
    assert hermes.loads == []


def test_recall_without_hermes_modules_is_not_an_error(hermes, monkeypatch):
    def missing():
        raise ModuleNotFoundError("No module named 'hermes_cli'", name="hermes_cli")

    monkeypatch.setattr(api.memory, "_hermes_memory_config", missing)
    assert api.memory.run_memory_recall("tea") == {"available": False, "results": ""}


@pytest.mark.parametrize("query", [None, "", "   ", "x" * (api.memory.MEMORY_MAX_QUERY_CHARS + 1),
                                   " " * (api.memory.MEMORY_MAX_QUERY_CHARS * 4 + 1)])
def test_recall_rejects_empty_or_huge_queries(hermes, query):
    hermes.config = {"memory": {"provider": "honcho"}}
    provider = hermes.providers["honcho"] = FakeProvider()
    with pytest.raises(api.core.TokenError) as err:
        api.memory.run_memory_recall(query)
    assert err.value.status == 400
    assert provider.prefetched == []


def test_recall_backend_error_text_never_reaches_the_client(hermes):
    hermes.config = {"memory": {"provider": "honcho"}}
    hermes.providers["honcho"] = FakeProvider(recall=RuntimeError("GET https://h.internal/?api_key=abc123 failed"))
    with pytest.raises(api.core.TokenError) as err:
        api.memory.run_memory_recall("tea")
    assert err.value.status == 502
    assert str(err.value) == "The memory provider failed; the Hermes log has the details"


def test_recall_is_rate_limited_per_profile(hermes, monkeypatch):
    monkeypatch.setattr(api.memory, "_memory_limiter", api.core._MintLimiter(1, 60.0, message="slow down"))
    api.memory.run_memory_recall("q", limiter_key="a")
    api.memory.run_memory_recall("q", limiter_key="b")
    with pytest.raises(api.core.TokenError) as err:
        api.memory.run_memory_recall("q", limiter_key="a")
    assert err.value.status == 429


def test_routes_report_context_and_recall(client, hermes):
    hermes.builtin = "notes"
    hermes.config = {"memory": {"provider": "honcho"}}
    hermes.providers["honcho"] = FakeProvider()

    context = client.get(f"{BASE}/memory/context")
    assert context.headers["cache-control"] == "no-store"
    assert context.json() == {"ok": True, "available": True, "provider": "honcho", "recall": True,
                              "context": "notes", "voice_recall_timeout_ms": 750}

    recall = client.post(f"{BASE}/memory/recall", json={"query": "tea"})
    assert recall.status_code == 200
    assert recall.headers["cache-control"] == "no-store"
    assert recall.json() == {"ok": True, "available": True, "results": "## Recall\nlikes tea"}


def test_recall_route_without_a_provider(client):
    assert client.post(f"{BASE}/memory/recall", json={"query": "tea"}).json() == {"ok": True, "available": False, "results": ""}


def test_recall_route_reports_a_bad_query(client):
    response = client.post(f"{BASE}/memory/recall", json={})
    assert response.status_code == 400
    assert response.json()["detail"] == "query is required"


def test_recall_route_refuses_an_oversized_body(client):
    response = client.post(f"{BASE}/memory/recall", content=b'{"query":"' + b"x" * 20000 + b'"}',
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_recall_route_times_out_a_slow_provider(client, hermes, monkeypatch):
    monkeypatch.setattr(api.memory, "MEMORY_TIMEOUT_S", 0.05)
    hermes.config = {"memory": {"provider": "honcho"}}
    slow = FakeProvider()
    slow.prefetch = lambda query, session_id="": time.sleep(0.3) or "late"
    hermes.providers["honcho"] = slow
    response = client.post(f"{BASE}/memory/recall", json={"query": "tea"})
    assert response.status_code == 504
    assert response.headers["cache-control"] == "no-store"


def test_context_route_hides_unexpected_errors(client, hermes, monkeypatch):
    def broken(config):
        raise OSError("/home/secret/.hermes/memories unreadable")

    monkeypatch.setattr(api.memory, "_hermes_builtin_memory", broken)
    response = client.get(f"{BASE}/memory/context")
    assert response.status_code == 500
    assert "secret" not in response.text
    assert response.json()["detail"] == "Memory context failed on the host (OSError)"


def test_builtin_snapshot_against_stub_hermes(monkeypatch, tmp_path):
    """The real _hermes_builtin_memory, with Hermes' memory module injected."""
    memories = tmp_path / "memories"
    stores = []

    class Store:
        def __init__(self, memory_limit, user_limit, *, memory_enabled, user_profile_enabled):
            self.args = (memory_limit, user_limit, memory_enabled, user_profile_enabled)
            stores.append(self)

        def load_from_disk(self):
            self.loaded = True

        def format_for_system_prompt(self, kind):
            return {"memory": "MEMORY block", "user": "USER block"}[kind]

    module = types.ModuleType("tools.memory_tool")
    module.MemoryStore = Store
    module.get_builtin_memory_config = lambda config: config.get("memory", {})
    module.get_builtin_memory_store_flags = lambda config: (
        config["memory"].get("memory_enabled", True), config["memory"].get("user_profile_enabled", True))
    module.get_memory_dir = lambda: memories
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.memory_tool", module)

    config = {"memory": {"user_profile_enabled": False, "memory_char_limit": "nope"}}
    assert api.memory._hermes_builtin_memory(config) == ""  # nothing stored yet: no directory created
    assert stores == [] and not memories.exists()

    memories.mkdir()
    assert api.memory._hermes_builtin_memory(config) == "MEMORY block"
    assert stores[0].args == (2200, 1375, True, False) and stores[0].loaded
    assert api.memory._hermes_builtin_memory({"memory": {}}) == "MEMORY block\n\nUSER block"


def test_voice_packing_bounds_inspected_input():
    cap = api.memory.MEMORY_CONTEXT_INPUT_MAX_CHARS
    result = api.memory._complete_memory_lines(("x\n" * (cap * 4),), 8000)
    assert len(result) <= 8000
    assert api.memory._complete_memory_lines(("x" * cap + " NOT safe",), 8000) == ""
    assert api.memory._complete_memory_lines(("- Safe complete fact.\n" + "x" * cap + " NOT safe",), 8000) == "- Safe complete fact."


def test_memory_atexit_unregisters_on_reload(monkeypatch):
    import atexit
    import gc
    import logging
    import weakref

    registered = []
    real_register = atexit.register

    def spy_register(fn, *args, **kwargs):
        registered.append((fn, args))
        return real_register(fn, *args, **kwargs)

    monkeypatch.delitem(sys.modules, api.memory._MEMORY_ATEXIT, raising=False)
    monkeypatch.setattr(atexit, "register", spy_register)

    def load_isolated(pkg_name):
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT / "dashboard" / "api")]
        stub_core = types.ModuleType(f"{pkg_name}.core")
        stub_core.logger = logging.getLogger("test_mem_gc")
        stub_core.router = types.SimpleNamespace(
            get=lambda *a, **k: (lambda fn: fn),
            post=lambda *a, **k: (lambda fn: fn),
            put=lambda *a, **k: (lambda fn: fn),
        )
        stub_core._MintLimiter = lambda *a, **k: object()
        sys.modules[pkg_name] = pkg
        sys.modules[f"{pkg_name}.core"] = stub_core
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.memory",
                                                      ROOT / "dashboard" / "api" / "memory.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    def drop_pkg(pkg_name):
        for key in [k for k in sys.modules if k == pkg_name or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)

    pkg1, pkg2 = "conduit_mem_gc_test_1", "conduit_mem_gc_test_2"
    try:
        mod1 = load_isolated(pkg1)
        mod1_ref = weakref.ref(mod1)
        providers1_ref = weakref.ref(mod1._memory_providers)
        assert len(registered) == 1, "one module-free atexit dispatcher per process"
        assert registered[0][0].__globals__ == {"Exception": Exception}

        # Dropping mod1 under any name lets the entire module graph be GC'd (atexit does not pin it).
        drop_pkg(pkg1)
        del mod1
        gc.collect()
        assert providers1_ref() is None and mod1_ref() is None, "old memory module graph must be GC'd"

        # Loading a second copy reuses the single atexit registration and clears only live providers.
        mod2 = load_isolated(pkg2)
        assert len(registered) == 1, "reloads must not register additional atexit callbacks"
        cleared = []
        mod2._memory_providers.clear = lambda: cleared.append("mod2")
        holder = sys.modules[api.memory._MEMORY_ATEXIT]
        assert f"{pkg1}.memory" not in holder.refs
        assert holder.refs[f"{pkg2}.memory"] is mod2._memory_providers
        holder.dispatcher(holder.lock, holder.refs)
        assert cleared == ["mod2"]
        mod2._unregister_memory_atexit()
        assert f"{pkg2}.memory" not in holder.refs
    finally:
        drop_pkg(pkg1)
        drop_pkg(pkg2)
        holder = sys.modules.get(api.memory._MEMORY_ATEXIT)
        if holder is not None and hasattr(holder, "dispatcher"):
            atexit.unregister(holder.dispatcher)
