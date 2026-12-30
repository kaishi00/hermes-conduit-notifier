"""Optional voice budgets preserve whole evidence and the legacy recall path."""
import asyncio
import contextvars
import gc
import logging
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
    {"timeout_ms": 99}, {"timeout_ms": 2001}, {"timeout_ms": 750.0},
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


# --- Issue 5032: configurable deadline, priority coordination, late results ---

import uuid as _uuid


def _turn(call_id=None, revision=1, turn_id=None):
    return {"call_id": call_id or str(_uuid.uuid4()),
            "turn_id": turn_id or str(_uuid.uuid4()), "revision": revision}


class SlowProvider(BoundedProvider):
    def __init__(self, delay=0.7, result="Slow provider fact."):
        super().__init__(result)
        self.delay = delay
        self.started = threading.Event()

    def voice_recall_block(self, query, *, session_id, max_utf8_bytes, timeout_seconds):
        self.voice_calls.append((query, session_id, max_utf8_bytes, timeout_seconds))
        self.started.set()
        time.sleep(self.delay)
        return self.result


def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.01)
    return predicate()


def test_a_remote_reranker_sized_delay_succeeds_with_a_configured_budget(client, hermes):
    provider = configured(hermes, SlowProvider(delay=.25, result="Allergic to peanuts."))
    response = client.post(f"{BASE}/memory/recall", json={
        "query": "allergies", "max_utf8_bytes": 400, "timeout_ms": 1000, "voice_turn": _turn()})
    assert response.status_code == 200 and response.json()["results"] == "Allergic to peanuts."
    assert provider.voice_calls[0][3] <= 1.0


def test_the_context_route_reports_the_configured_deadline_and_bounds_it(client, hermes, monkeypatch, caplog):
    monkeypatch.setattr(api.memory, "_voice_recall_setting_warnings", set())
    provider = configured(hermes, BoundedProvider())
    hermes.config = {"memory": {"provider": provider.name}, "plugins": {"entries": {
        "conduit_push": {"settings": {"voice_recall_timeout_ms": 1500}}}}}
    assert client.get(f"{BASE}/memory/context").json()["voice_recall_timeout_ms"] == 1500
    # Omitting timeout_ms uses the configured deadline.
    result = api.memory.run_memory_recall("tea", max_utf8_bytes=400, voice_turn=_turn())
    assert result["results"] == provider.result
    assert 1.0 < provider.voice_calls[0][3] <= 1.5
    assert client.post(f"{BASE}/memory/recall", json={
        "query": "tea", "max_utf8_bytes": 400, "voice_turn": _turn()}).status_code == 200
    assert 1.0 < provider.voice_calls[1][3] <= 1.5

    bad_values = (99, 2001, True, "1500", 1500.0, None, [], {"ms": 1500})
    for bad in bad_values:
        hermes.config["plugins"]["entries"]["conduit_push"]["settings"]["voice_recall_timeout_ms"] = bad
        assert api.memory.memory_context()["voice_recall_timeout_ms"] == 750
    # Invalid values warn once per distinct value, not on every recall.
    assert caplog.text.count("voice_recall_timeout_ms is") == len(bad_values)
    api.memory.memory_context()
    assert caplog.text.count("voice_recall_timeout_ms is") == len(bad_values)


def test_a_slow_settings_read_counts_against_the_budget_and_falls_back(client, hermes, monkeypatch):
    provider = configured(hermes, BoundedProvider())
    calls = []
    config = hermes.config

    def delayed_config():
        calls.append(1)
        time.sleep(.15)
        return config

    monkeypatch.setattr(api.memory, "_hermes_memory_config", delayed_config)
    monkeypatch.setattr(api.memory, "MEMORY_VOICE_SETTING_LOOKUP_TIMEOUT_S", .05)
    response = client.post(f"{BASE}/memory/recall", json={"query": "q", "max_utf8_bytes": 400})
    assert response.status_code == 200 and provider.voice_calls
    # The route's lookup timed out at 50 ms and kept 750 ms; the job's own
    # config read still ate into that 750 ms budget. Read from what was left of
    # it, not from the clock: a busy machine only leaves less.
    assert 0 < provider.voice_calls[0][3] <= .75 - .14


def test_a_late_failed_settings_lookup_is_retrieved_and_logged_at_debug(monkeypatch, caplog):
    monkeypatch.setattr(api.memory, "MEMORY_VOICE_SETTING_LOOKUP_TIMEOUT_S", .01)
    gate = threading.Event()

    def failing(profile):
        gate.wait(2)
        raise api.memory.HTTPException(status_code=400, detail="bad profile")

    monkeypatch.setattr(api.memory, "_read_voice_recall_timeout", failing)
    caplog.set_level(logging.DEBUG, logger=api.memory.logger.name)

    async def run():
        loop = asyncio.get_running_loop()
        contexts = []
        loop.set_exception_handler(lambda _loop, context: contexts.append(context))
        value = await api.memory._voice_recall_default_for_profile("work")
        assert value == api.memory.MEMORY_VOICE_RECALL_TIMEOUT_MS
        gate.set()
        deadline = time.monotonic() + 2
        while "Reading voice_recall_timeout_ms failed" not in caplog.text and time.monotonic() < deadline:
            await asyncio.sleep(.01)
        gc.collect()
        await asyncio.sleep(0)
        return contexts

    contexts = asyncio.run(run())
    assert "Reading voice_recall_timeout_ms failed" in caplog.text
    assert not any("never retrieved" in str(context.get("message", "")) for context in contexts)


def test_an_expired_omitted_timeout_request_takes_no_quota_slot(hermes, monkeypatch):
    configured(hermes, BoundedProvider())
    monkeypatch.setattr(api.memory, "_memory_limiter", api.core._MintLimiter(1, 60.0, message="slow down"))
    with pytest.raises(api.core.TokenError) as error:
        api.memory.run_memory_recall("q", limiter_key="A", max_utf8_bytes=500,
                                     started_at=time.monotonic() - 5)
    assert error.value.status == 504
    assert api.memory.run_memory_recall("q", limiter_key="A", max_utf8_bytes=500)["available"]


def test_an_expired_request_keeps_its_cached_late_result(hermes, monkeypatch):
    configured(hermes, BoundedProvider())
    call_id = str(_uuid.uuid4())
    key = ("K", "nyx", call_id)

    class SlowTake(api.memory._VoiceRecallLateCache):
        def take(self, cache_key, cap):
            time.sleep(.05)
            return super().take(cache_key, cap)

    cache = SlowTake()
    cache.store(key, "late but kept fact")
    monkeypatch.setattr(api.memory, "_voice_recall_late_cache", cache)
    turn = {"call_id": call_id, "turn_id": str(_uuid.uuid4()), "revision": 1}
    with pytest.raises(api.core.TokenError) as err:
        api.memory.run_memory_recall("q", key="K", max_utf8_bytes=400, timeout_ms=100,
                                     voice_turn=turn, started_at=time.monotonic() - .08)
    assert err.value.status == 504
    assert cache.take(key, 400) == "late but kept fact", "an expired request must not discard the late result"


def test_the_deadline_cap_is_2000_and_explicit_client_budgets_stay_supported(client, hermes, monkeypatch):
    monkeypatch.setattr(api.memory, "_voice_recall_setting_warnings", set())
    provider = configured(hermes, BoundedProvider())
    assert client.post(f"{BASE}/memory/recall", json={
        "query": "q", "timeout_ms": 2000, "voice_turn": _turn()}).status_code == 200
    assert provider.voice_calls[0][3] <= 2.0
    # An older client's explicit 750 ms budget still wins over the profile setting.
    hermes.config = {"memory": {"provider": provider.name}, "plugins": {"entries": {
        "conduit_push": {"settings": {"voice_recall_timeout_ms": 2000}}}}}
    assert client.post(f"{BASE}/memory/recall", json={
        "query": "q", "timeout_ms": 750, "voice_turn": _turn()}).status_code == 200
    assert provider.voice_calls[1][3] <= .75
    assert client.post(f"{BASE}/memory/recall", json={
        "query": "q", "timeout_ms": 2001, "voice_turn": _turn()}).status_code == 400


def test_a_late_result_is_served_to_the_next_turn_of_the_same_call(client, hermes, monkeypatch):
    provider = configured(hermes, SlowProvider(delay=.30, result="Late but useful fact."))
    call = str(_uuid.uuid4())
    first = client.post(f"{BASE}/memory/recall", json={
        "query": "what did I say?", "max_utf8_bytes": 400, "timeout_ms": 100, "voice_turn": _turn(call, 1)})
    assert first.status_code == 504
    entry = next(iter(api.memory._memory_providers._entries.values()))
    assert _wait_until(lambda: not entry.call_lock.locked(), 2.0)

    second = client.post(f"{BASE}/memory/recall", json={
        "query": "and now?", "max_utf8_bytes": 400, "timeout_ms": 1000, "voice_turn": _turn(call, 2)})
    assert second.status_code == 200 and second.json()["results"] == "Late but useful fact."
    assert len(provider.voice_calls) == 1, "the cached late result must not call the provider again"

    # One-shot: the following turn searches again. Its deadline covers the way
    # to the provider too, so a busy host needs more than the 100 ms above.
    third = client.post(f"{BASE}/memory/recall", json={
        "query": "third?", "max_utf8_bytes": 400, "timeout_ms": 1000, "voice_turn": _turn(call, 3)})
    assert len(provider.voice_calls) == 2
    assert third.status_code in (200, 504)


def test_a_late_result_is_not_served_to_another_call_or_past_the_byte_budget(client, hermes):
    provider = configured(hermes, SlowProvider(delay=.30, result="A long late fact that needs 30 bytes."))
    call = str(_uuid.uuid4())
    assert client.post(f"{BASE}/memory/recall", json={
        "query": "q1", "max_utf8_bytes": 400, "timeout_ms": 100, "voice_turn": _turn(call, 1)}).status_code == 504
    entry = next(iter(api.memory._memory_providers._entries.values()))
    assert _wait_until(lambda: not entry.call_lock.locked(), 2.0)

    other = client.post(f"{BASE}/memory/recall", json={
        "query": "q2", "max_utf8_bytes": 400, "timeout_ms": 100, "voice_turn": _turn(str(_uuid.uuid4()), 1)})
    assert len(provider.voice_calls) == 2 and other.status_code in (200, 504)
    assert _wait_until(lambda: not entry.call_lock.locked(), 2.0)

    # The same call asking for a smaller budget gets a fresh provider search.
    tight = client.post(f"{BASE}/memory/recall", json={
        "query": "q3", "max_utf8_bytes": 4, "timeout_ms": 100, "voice_turn": _turn(call, 2)})
    assert tight.status_code in (200, 504)
    assert len(provider.voice_calls) == 3


def test_the_voice_recall_marker_serializes_a_concurrent_turn_recall(client, hermes, tmp_path, monkeypatch):
    coord = api.memory._voice_recall_coord()
    release = threading.Event()
    entered = threading.Event()

    class Blocking(BoundedProvider):
        def voice_recall_block(self, query, **kwargs):
            entered.set()
            assert release.wait(2)
            return self.result

    provider = configured(hermes, Blocking())
    monkeypatch.setattr(api.memory, "_memory_cache_key", lambda profile: str(tmp_path))
    result = {}

    def run_voice():
        result["response"] = client.post(f"{BASE}/memory/recall", json={
            "query": "voice question", "max_utf8_bytes": 400, "timeout_ms": 1000,
            "voice_turn": _turn()})

    voice = threading.Thread(target=run_voice)
    voice.start()
    assert entered.wait(1)
    assert coord.active(str(tmp_path))
    waited = {}
    turn = threading.Thread(target=lambda: waited.update(done=coord.wait_for_voice(str(tmp_path), timeout_s=2)))
    turn.start()
    time.sleep(.05)
    assert "done" not in waited, "the turn recall waits while the voice provider call runs"
    release.set()
    voice.join(2)
    turn.join(2)
    assert not voice.is_alive() and not turn.is_alive()
    assert waited.get("done") is True
    assert not coord.active(str(tmp_path))
    assert result["response"].status_code == 200 and result["response"].json()["results"] == provider.result


def test_a_missed_deadline_logs_one_warning(client, hermes, caplog):
    configured(hermes, SlowProvider(delay=.30))
    with caplog.at_level("WARNING"):
        response = client.post(f"{BASE}/memory/recall", json={
            "query": "q", "max_utf8_bytes": 400, "timeout_ms": 100, "voice_turn": _turn()})
    assert response.status_code == 504
    misses = [r for r in caplog.records if "Memory recall for Conduit" in r.getMessage()
              or "timed out; abandoning the call" in r.getMessage()]
    assert len(misses) == 1, [r.getMessage() for r in misses]


def test_the_late_cache_is_bounded_by_ttl_and_size():
    now = [100.0]
    cache = api.memory._VoiceRecallLateCache(clock=lambda: now[0], ttl=5.0, max_calls=2)
    key = ("profile", "hindsight", "call")
    assert cache.store(key, "  fact  ")
    assert cache.take(key, 100) == "  fact  "
    assert cache.store(key, "old fact")
    now[0] += 6
    assert cache.take(key, 100) is None
    assert not cache.store(("p", "h", "c"), "")
    assert not cache.store(("p", "h", "c"), b"bytes")
    assert not cache.store(("p", "h", "c"), "x" * (api.memory.MEMORY_VOICE_RECALL_MAX_UTF8_BYTES + 1))
    # One entry per call, newest calls kept when over the cap.
    cache.store(("p", "h", "c1"), "first")
    cache.store(("p", "h", "c2"), "second")
    cache.store(("p", "h", "c3"), "third")
    assert cache.take(("p", "h", "c1"), 100) is None
    assert cache.take(("p", "h", "c3"), 100) == "third"
