"""Optional voice budgets preserve whole evidence and the legacy recall path."""
import contextvars
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from test_memory import BASE, FakeProvider, api, client, hermes  # noqa: F401


class BoundedProvider(FakeProvider):
    def __init__(self, result="  I avoid peanuts.\nPeanut oil is unassessed.  "):
        super().__init__(name="nyx", recall="legacy")
        self.result = result
        self.voice_calls = []

    def voice_recall_block(self, query, *, session_id, max_utf8_bytes, timeout_seconds):
        self.voice_calls.append((query, session_id, max_utf8_bytes, timeout_seconds))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def configured(hermes, provider):
    hermes.config = {"memory": {"provider": provider.name}}
    hermes.providers[provider.name] = provider
    return provider


def test_bounded_route_uses_optional_method_and_preserves_complete_multiline_text(client, hermes):
    provider = configured(hermes, BoundedProvider("我对花生过敏。\n但是花生油尚未确认。"))
    cap = len(provider.result.encode("utf-8"))
    response = client.post(f"{BASE}/memory/recall", json={"query": "  花生   peanut oil ",
                                                       "max_utf8_bytes": cap, "timeout_ms": 750})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "available": True, "results": provider.result}
    query, session, limit, timeout = provider.voice_calls[0]
    assert (query, session, limit) == ("花生 peanut oil", api.memory.MEMORY_SESSION_ID, cap)
    assert 0 < timeout <= .75
    assert not provider.prefetched and not provider.synced


VOICE_TURN = {"call_id": "c1dc9211-3059-4715-84c6-705be64e9304",
              "turn_id": "9713cb20-173e-49eb-be64-1f5cc01128ab", "revision": 3,
              "previous_revision": 1}


def test_only_explicitly_capable_provider_receives_call_scope(client, hermes):
    class Scoped(BoundedProvider):
        def voice_recall_block(self, query, *, session_id, voice_turn, **limits):
            self.voice_calls.append((session_id, voice_turn))
            return self.result
    provider = configured(hermes, Scoped())
    response = client.post(f"{BASE}/memory/recall", json={
        "query": "What was that again?", "timeout_ms": 750, "voice_turn": VOICE_TURN})
    assert response.status_code == 200 and response.json()["results"] == provider.result
    assert provider.voice_calls == [("conduit-voice:" + VOICE_TURN["call_id"], VOICE_TURN)]


def test_new_client_can_use_an_older_bounded_provider(hermes):
    provider = configured(hermes, BoundedProvider())
    result = api.memory.run_memory_recall("tea", max_utf8_bytes=300, voice_turn=VOICE_TURN)
    assert result["results"] == provider.result
    assert provider.voice_calls[0][1] == api.memory.MEMORY_SESSION_ID


@pytest.mark.parametrize("turn,options", [
    (None, {"timeout_ms": 750}), (VOICE_TURN, {}),
    ({**VOICE_TURN, "turn_id": "shared"}, {"timeout_ms": 750}),
    ({**VOICE_TURN, "revision": True}, {"timeout_ms": 750}),
    ({**VOICE_TURN, "revision": 2**53}, {"timeout_ms": 750}),
    ({**VOICE_TURN, "previous_revision": 3}, {"timeout_ms": 750}),
    ({**VOICE_TURN, "profile": "other"}, {"timeout_ms": 750}),
])
def test_bad_turn_is_rejected_before_provider_access(client, hermes, turn, options):
    provider = configured(hermes, BoundedProvider())
    response = client.post(f"{BASE}/memory/recall", json={"query": "tea", "voice_turn": turn, **options})
    assert response.status_code == 400
    assert not provider.voice_calls and not provider.prefetched


def test_legacy_requests_do_not_opt_into_the_new_method(hermes):
    provider = configured(hermes, BoundedProvider())
    assert api.memory.run_memory_recall("tea") == {"available": True, "results": "legacy"}
    assert provider.prefetched == [("tea", api.memory.MEMORY_SESSION_ID)]
    assert not provider.voice_calls


@pytest.mark.parametrize("options,cap,seconds", [
    ({"max_utf8_bytes": 200}, 200, .75),
    ({"timeout_ms": 1000}, 4000, 1.0),
])
def test_either_explicit_option_enables_bounded_mode_with_documented_defaults(hermes, options, cap, seconds):
    provider = configured(hermes, BoundedProvider())
    assert api.memory.run_memory_recall("tea", **options)["results"] == provider.result
    assert provider.voice_calls[0][2] == cap and 0 < provider.voice_calls[0][3] <= seconds


@pytest.mark.parametrize("text", ["  I avoid peanuts.\nBut peanut oil is unassessed.  ", "花生不过敏。\n虾还不确定。"])
def test_legacy_provider_is_kept_whole_or_omitted_at_its_utf8_boundary(hermes, text):
    provider = configured(hermes, FakeProvider(recall=text))
    cap = len(text.encode("utf-8"))
    assert api.memory.run_memory_recall("allergies", max_utf8_bytes=cap) == {
        "available": True, "results": text}
    assert api.memory.run_memory_recall("allergies", max_utf8_bytes=cap-1) == {
        "available": False, "results": "", "reason": "utf8_budget_exceeded"}
    assert len(provider.prefetched) == 2


def test_an_oversized_capability_result_is_not_sliced_into_a_false_fact(hermes):
    text = "I can eat peanuts\nbut that was a rejected suggestion, not medical advice."
    configured(hermes, BoundedProvider(text))
    assert api.memory.run_memory_recall("peanuts", max_utf8_bytes=20) == {
        "available": False, "results": "", "reason": "utf8_budget_exceeded"}


def test_a_huge_legacy_result_is_rejected_without_encoding_an_unbounded_copy(hermes):
    class Huge(str):
        def encode(self, *args, **kwargs):
            raise AssertionError("the oversized response must not be encoded")
    configured(hermes, FakeProvider(recall=Huge("x" * 100_000)))
    assert api.memory.run_memory_recall("q", max_utf8_bytes=500)["reason"] == "utf8_budget_exceeded"


@pytest.mark.parametrize("kind", ["property", "value", "async"])
def test_unsupported_capabilities_fall_back_without_reading_or_running_them(hermes, kind):
    class Property(FakeProvider):
        @property
        def voice_recall_block(self):
            raise AssertionError("a property is not a voice capability")
    class Value(FakeProvider):
        voice_recall_block = "not callable"
    class Async(FakeProvider):
        async def voice_recall_block(self, *args, **kwargs):
            raise AssertionError("the synchronous route must not run this")
    provider = configured(hermes, {"property": Property, "value": Value, "async": Async}[kind](recall="whole"))
    assert api.memory.run_memory_recall("q", max_utf8_bytes=100) == {"available": True, "results": "whole"}
    assert provider.prefetched == [("q", api.memory.MEMORY_SESSION_ID)]


@pytest.mark.parametrize("result", [None, b"bytes", 17, ["not text"], "\ud800"])
def test_bad_capability_results_have_a_private_controlled_failure(client, hermes, result):
    configured(hermes, BoundedProvider(result))
    response = client.post(f"{BASE}/memory/recall", json={"query": "q", "max_utf8_bytes": 500})
    assert response.status_code == 502 and response.headers["cache-control"] == "no-store"
    assert response.json()["detail"] == api.memory._MEMORY_FAILURE


def test_bounded_provider_timeout_is_504_but_legacy_provider_errors_keep_their_contract(hermes):
    provider = configured(hermes, BoundedProvider(TimeoutError("private path")))
    with pytest.raises(api.core.TokenError) as bounded:
        api.memory.run_memory_recall("q", max_utf8_bytes=500)
    assert bounded.value.status == 504 and "private" not in str(bounded.value)
    provider.recall = TimeoutError("private path")
    with pytest.raises(api.core.TokenError) as legacy:
        api.memory.run_memory_recall("q")
    assert legacy.value.status == 502 and str(legacy.value) == api.memory._MEMORY_FAILURE


@pytest.mark.parametrize("options", [
    {"max_utf8_bytes": None}, {"max_utf8_bytes": True}, {"max_utf8_bytes": 0},
    {"max_utf8_bytes": -1}, {"max_utf8_bytes": 4001}, {"max_utf8_bytes": 1.0},
    {"max_utf8_bytes": "500"}, {"timeout_ms": None}, {"timeout_ms": False},
    {"timeout_ms": 99}, {"timeout_ms": 1001}, {"timeout_ms": 750.0},
    {"timeout_ms": "750"},
])
def test_route_rejects_malformed_opt_in_budgets_before_starting_any_provider(client, hermes, options):
    provider = configured(hermes, BoundedProvider())
    response = client.post(f"{BASE}/memory/recall", json={"query": "q", **options})
    assert response.status_code == 400 and response.headers["cache-control"] == "no-store"
    assert not provider.initialized and not provider.voice_calls and not hermes.loads


def test_bounded_and_regular_reads_share_the_same_profile_quota(hermes, monkeypatch):
    configured(hermes, BoundedProvider())
    monkeypatch.setattr(api.memory, "_memory_limiter", api.core._MintLimiter(1, 60.0, message="slow down"))
    api.memory.run_memory_recall("q", limiter_key="A")
    with pytest.raises(api.core.TokenError) as error:
        api.memory.run_memory_recall("q", limiter_key="A", max_utf8_bytes=500)
    assert error.value.status == 429
    assert api.memory.run_memory_recall("q", limiter_key="B", max_utf8_bytes=500)["available"]


def test_optional_method_inherits_its_profile_context_and_cached_provider(hermes):
    profile = contextvars.ContextVar("bounded_voice_profile", default="unexpected")
    class Scoped(BoundedProvider):
        def voice_recall_block(self, query, **kwargs):
            return "profile " + profile.get()
    provider = configured(hermes, Scoped())
    for name in ("Alice", "Bob", "Alice"):
        token = profile.set(name)
        try:
            assert api.memory.run_memory_recall("q", key=name, max_utf8_bytes=500)["results"] == "profile " + name
        finally:
            profile.reset(token)
    assert len(provider.initialized) == 2 and hermes.loads == ["nyx", "nyx"]


def test_a_short_legacy_read_timeout_keeps_the_lock_and_recovers_without_poisoning(hermes):
    provider = configured(hermes, FakeProvider(name="slow"))
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    def slow(query, *, session_id=""):
        calls.append(query)
        entered.set()
        try:
            assert release.wait(2)
            return "whole answer"
        finally:
            finished.set()
    provider.prefetch = slow
    try:
        with pytest.raises(api.core.TokenError) as error:
            api.memory.run_memory_recall("first", key="A", max_utf8_bytes=500, timeout_ms=100)
        assert error.value.status == 504 and entered.is_set() and not finished.is_set()
        assert not api.memory._memory_providers._entries["A"].stuck
        with pytest.raises(api.core.TokenError) as waiting:
            api.memory.run_memory_recall("second", key="A", max_utf8_bytes=500, timeout_ms=100)
        assert waiting.value.status == 504 and calls == ["first"]
        configured(hermes, FakeProvider(name="fast", recall="other profile"))
        assert api.memory.run_memory_recall("q", key="B", max_utf8_bytes=500)["results"] == "other profile"
    finally:
        release.set()
    assert finished.wait(1)
    configured(hermes, provider)
    assert api.memory.run_memory_recall("recovered", key="A", max_utf8_bytes=500)["results"] == "whole answer"
    assert calls == ["first", "recovered"]


def test_a_short_initialization_budget_is_not_permanent_provider_failure(hermes):
    provider = configured(hermes, FakeProvider())
    release = threading.Event()
    original = provider.initialize
    def initialize(session_id, **kwargs):
        assert release.wait(2)
        original(session_id, **kwargs)
    provider.initialize = initialize
    try:
        with pytest.raises(api.core.TokenError) as error:
            api.memory.run_memory_recall("q", max_utf8_bytes=500, timeout_ms=100)
        assert error.value.status == 504 and not api.memory._memory_providers._entries[""].stuck
    finally:
        release.set()
    assert api.memory.run_memory_recall("after startup", max_utf8_bytes=500)["results"] == provider.recall
    assert len(provider.initialized) == 1 and hermes.loads == [provider.name]


def test_expired_config_read_does_not_initialize_the_provider(hermes, monkeypatch):
    provider = configured(hermes, BoundedProvider())
    config = hermes.config
    def delayed():
        time.sleep(.12)
        return config
    monkeypatch.setattr(api.memory, "_hermes_memory_config", delayed)
    with pytest.raises(api.core.TokenError) as error:
        api.memory.run_memory_recall("q", max_utf8_bytes=500, timeout_ms=100)
    assert error.value.status == 504 and not hermes.loads and not provider.initialized


def test_completion_observed_after_the_deadline_is_not_returned(hermes, monkeypatch):
    provider = configured(hermes, BoundedProvider())
    api.memory._memory_providers.get("", provider.name)
    original = api.memory._ProviderEntry.call
    def descheduled(entry, fn, deadline, what, **kwargs):
        result = original(entry, fn, deadline, what, **kwargs)
        if what == "recall":
            time.sleep(max(0, deadline - time.monotonic()) + .01)
        return result
    monkeypatch.setattr(api.memory._ProviderEntry, "call", descheduled)
    with pytest.raises(api.core.TokenError) as error:
        api.memory.run_memory_recall("q", max_utf8_bytes=500, timeout_ms=100)
    assert error.value.status == 504


def test_route_deadline_includes_time_waiting_in_the_shared_executor(client, hermes, monkeypatch):
    provider = configured(hermes, BoundedProvider())
    release, occupied = threading.Event(), threading.Event()
    def block():
        occupied.set()
        # Held until the request has answered (the finally below): a cap of a
        # few seconds freed the worker on a loaded runner before the deadline
        # was checked, and the queued recall then answered 200.
        assert release.wait(60)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(block)
        assert occupied.wait(1)
        monkeypatch.setattr(api.memory, "_memory_executor", executor)
        try:
            response = client.post(f"{BASE}/memory/recall", json={"query": "q", "timeout_ms": 100})
            assert response.status_code == 504 and response.headers["cache-control"] == "no-store"
            assert not provider.initialized and not provider.voice_calls
        finally:
            release.set()
        future.result(timeout=1)
    assert not hermes.loads and not provider.voice_calls


@pytest.mark.parametrize("text", ["", "   \n\t "])
@pytest.mark.parametrize("capability", [True, False])
def test_an_empty_bounded_result_says_empty_even_past_a_tiny_budget(hermes, text, capability):
    configured(hermes, BoundedProvider(text) if capability else FakeProvider(recall=text))
    for cap in (1, 500):
        assert api.memory.run_memory_recall("q", max_utf8_bytes=cap) == {
            "available": False, "results": "", "reason": "empty"}


def test_a_lapsed_deadline_takes_no_quota_slot(hermes, monkeypatch):
    configured(hermes, BoundedProvider())
    monkeypatch.setattr(api.memory, "_memory_limiter", api.core._MintLimiter(1, 60.0, message="slow down"))
    with pytest.raises(api.core.TokenError) as error:
        api.memory.run_memory_recall("q", limiter_key="A", max_utf8_bytes=500,
                                     _deadline=time.monotonic() - 1)
    assert error.value.status == 504
    assert api.memory.run_memory_recall("q", limiter_key="A", max_utf8_bytes=500)["available"]
