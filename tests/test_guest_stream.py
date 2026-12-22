"""The stream pump: a reply batched into ordered, retried guest envelopes."""
import importlib.util
import json
import os
import pathlib
import sys
import threading
import time
import types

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


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


identity_module = _load("conduit_push.room_identity", ROOT / "room_identity.py")
envelope = _load("conduit_push.room_envelope", ROOT / "room_envelope.py")
mailbox = _load("conduit_push.room_mailbox", ROOT / "room_mailbox.py")
protocol = _load("conduit_push.guest_protocol", ROOT / "guest_protocol.py")
stream = _load("conduit_push.guest_stream", ROOT / "guest_stream.py")

TURN = "turn-0001"


class FakeTime:
    """A clock that only sleeping moves, and a sleep that waits for ``hold``
    so a test can feed everything before the first batch goes."""

    def __init__(self):
        self.now = 0.0
        self.hold = threading.Event()
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        assert self.hold.wait(10), "the test never released the pump"
        self.slept.append(seconds)
        self.now += seconds


class Recorder:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = list(fail or [])
        self.gate = None
        self.started = threading.Event()

    def __call__(self, kind, message_id, body):
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.fail:
            error = self.fail.pop(0)
            if error is not None:
                self.calls.append((kind, message_id, body, "error"))
                raise error
        self.calls.append((kind, message_id, body, "ok"))

    def sent(self, kind=None):
        return [c for c in self.calls if c[3] == "ok" and (kind is None or c[0] == kind)]


def make(recorder, fake, **kwargs):
    return stream.StreamPump(TURN, recorder, clock=fake.clock, sleep=fake.sleep, **kwargs)


def delta(text):
    return {"t": "delta", "text": text}


def finish_and_join(pump, fake, text="", usage=None):
    fake.hold.set()
    pump.finish(text, usage or {})
    assert pump.join(10)


def test_deltas_in_one_interval_go_as_one_batch():
    fake, recorder = FakeTime(), Recorder()
    pump = make(recorder, fake)
    for part in ("Hel", "lo ", "there"):
        pump.feed(delta(part))
        fake.now += 0.05
    finish_and_join(pump, fake, "Hello there")

    batches = recorder.sent(protocol.STREAM)
    assert len(batches) == 1
    assert batches[0][2]["items"] == [delta("Hello there")]
    assert batches[0][1] == protocol.message_id(TURN, 0)


def test_a_slow_send_coalesces_what_arrives_meanwhile():
    fake, recorder = FakeTime(), Recorder()
    recorder.gate = threading.Event()
    fake.hold.set()
    pump = make(recorder, fake)
    pump.feed(delta("first"))
    assert recorder.started.wait(10)
    for i in range(10):
        pump.feed(delta(str(i)))
    recorder.gate.set()
    pump.finish("done", {})
    assert pump.join(10)

    batches = recorder.sent(protocol.STREAM)
    assert len(batches) == 2
    assert batches[0][2]["items"] == [delta("first")]
    assert batches[1][2]["items"] == [delta("0123456789")]


def test_n_is_contiguous_through_done():
    fake, recorder = FakeTime(), Recorder()
    fake.hold.set()
    pump = make(recorder, fake, interval_s=0.0)
    for i in range(5):
        pump.feed(delta(f"part {i} "))
        pump.feed({"t": "tool", "name": "search", "state": "started"})
    finish_and_join(pump, fake, "all", {"total_tokens": 3})

    numbers = [c[2]["n"] for c in recorder.sent()]
    assert numbers == list(range(len(numbers)))
    assert recorder.sent()[-1][0] == protocol.DONE
    assert recorder.sent()[-1][2]["usage"] == {"total_tokens": 3}
    assert [c[1] for c in recorder.sent()] == [protocol.message_id(TURN, n) for n in numbers]


def test_a_tool_item_keeps_deltas_on_each_side_apart():
    fake, recorder = FakeTime(), Recorder()
    pump = make(recorder, fake)
    tool = {"t": "tool", "name": "search", "state": "completed"}
    for item in (delta("a"), delta("b"), tool, delta("c"), delta("d")):
        pump.feed(item)
    finish_and_join(pump, fake)

    assert recorder.sent(protocol.STREAM)[0][2]["items"] == [delta("ab"), tool, delta("cd")]


def test_a_delta_bigger_than_an_envelope_splits_in_order(tmp_path):
    fake, recorder = FakeTime(), Recorder()
    pump = make(recorder, fake)
    text = "".join(chr(97 + i % 26) for i in range(450_000))
    pump.feed(delta(text))
    finish_and_join(pump, fake)

    batches = recorder.sent(protocol.STREAM)
    assert len(batches) == 3
    assert "".join(item["text"] for c in batches for item in c[2]["items"]) == text
    guest = identity_module.load_or_create(tmp_path / "guest")
    owner = identity_module.load_or_create(tmp_path / "owner")
    for kind, message_id, body, _ in batches:
        data = envelope.seal(guest, link="guest1", recipient_sign=owner.signing_public,
                             recipient_seal=owner.sealing_public, message_id=message_id, kind=kind, body=body)
        assert len(data) <= envelope.MAX_BYTES


def test_escaping_counts_toward_the_budget():
    fake, recorder = FakeTime(), Recorder()
    pump = make(recorder, fake, max_item_bytes=1_000)
    text = '"\n\x01\u00e9\u20ac\U0001f992' * 500
    pump.feed(delta(text))
    finish_and_join(pump, fake)

    batches = recorder.sent(protocol.STREAM)
    assert len(batches) > 1
    for _, _, body, _ in batches:
        assert len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) <= 1_000
    assert "".join(item["text"] for c in batches for item in c[2]["items"]) == text


def test_a_retryable_failure_resends_the_same_message_id():
    fake = FakeTime()
    fake.hold.set()
    recorder = Recorder(fail=[mailbox.MailboxError("rate_limited", "slow down", 429)])
    pump = make(recorder, fake)
    pump.feed(delta("hello"))
    finish_and_join(pump, fake)

    streams = [c for c in recorder.calls if c[0] == protocol.STREAM]
    assert len(streams) == 2
    assert streams[0][1] == streams[1][1]
    assert streams[1][2]["items"] == [delta("hello")]
    assert streams[0][2] == streams[1][2]
    assert recorder.calls[-1][0] == protocol.DONE and recorder.calls[-1][2]["n"] == 1
    assert pump.stats()["retries"] == 1 and pump.stats()["failed"] is False
    assert 0.25 in fake.slept


def test_retries_back_off_and_run_out():
    fake = FakeTime()
    fake.hold.set()
    errors = [mailbox.MailboxError("unreachable", "down") for _ in range(10)]
    recorder = Recorder(fail=errors)
    pump = make(recorder, fake, interval_s=0.0)
    pump.feed(delta("hello"))
    pump.finish("x", {})
    assert pump.join(10)

    assert len(recorder.calls) == 5
    assert [s for s in fake.slept if s > 0] == [0.25, 0.5, 1, 2]
    assert pump.stats()["failed"] is True


def test_a_retry_waits_as_long_as_the_refusal_asks():
    fake = FakeTime()
    fake.hold.set()
    refusal = mailbox.MailboxError("rate_limited", "busy", status=429, retry_after=2.0)
    recorder = Recorder(fail=[refusal])
    pump = make(recorder, fake, interval_s=0.0)
    pump.feed(delta("hello"))
    pump.finish("x", {})
    assert pump.join(10)

    assert 2.0 in fake.slept and pump.stats()["failed"] is False


def test_a_lasting_failure_stops_the_pump():
    fake = FakeTime()
    fake.hold.set()
    recorder = Recorder(fail=[mailbox.MailboxError("forbidden", "no", 403)])
    pump = make(recorder, fake)
    pump.feed(delta("hello"))
    pump.finish("x", {})
    assert pump.join(10)
    pump.feed(delta("more"))
    pump.fail("stream_lost")

    assert len(recorder.calls) == 1
    assert pump.stats()["failed"] is True


def test_a_sealing_failure_stops_the_pump_without_escaping():
    fake = FakeTime()
    fake.hold.set()
    recorder = Recorder(fail=[envelope.EnvelopeError("too_large", "big", 413)])
    pump = make(recorder, fake)
    pump.feed(delta("hello"))
    pump.finish("x", {})
    assert pump.join(10)

    assert len(recorder.calls) == 1
    assert pump.stats()["failed"] is True


def test_fail_after_text_sends_failed_last():
    fake, recorder = FakeTime(), Recorder()
    pump = make(recorder, fake)
    pump.feed(delta("partial"))
    fake.hold.set()
    pump.fail("stream_lost")
    assert pump.join(10)

    kinds = [c[0] for c in recorder.sent()]
    assert kinds == [protocol.STREAM, protocol.FAILED]
    assert recorder.sent()[-1][2]["code"] == "stream_lost"
    assert recorder.sent()[-1][2]["n"] == 1


def test_a_done_too_large_for_an_envelope_sends_empty_text():
    fake, recorder = FakeTime(), Recorder()
    pump = make(recorder, fake, max_item_bytes=1_000)
    finish_and_join(pump, fake, "x" * 5_000, {"total_tokens": 1})

    done = recorder.sent(protocol.DONE)[0][2]
    assert done["text"] == "" and done["usage"] == {"total_tokens": 1}


def test_stats_report_batches_bytes_and_times():
    fake, recorder = FakeTime(), Recorder()
    pump = make(recorder, fake)
    pump.feed(delta("hello"))
    finish_and_join(pump, fake, "hello")

    stats = pump.stats()
    assert stats["batches"] == 1 and stats["bytes"] > 0
    assert stats["first_send_at"] is not None and stats["last_send_at"] >= stats["first_send_at"]
    assert stats["retries"] == 0 and stats["failed"] is False


def test_a_malformed_tool_item_is_dropped_and_the_turn_still_ends():
    fake, recorder = FakeTime(), Recorder()
    pump = make(recorder, fake)
    pump.feed(delta("a"))
    pump.feed({"t": "tool", "name": "search", "state": "weird"})
    pump.feed({"t": "tool", "state": "started"})
    pump.feed({"t": "tool", "name": "search", "state": ["started"]})  # unhashable: dropped, not a TypeError
    pump.feed({"t": "tool", "name": "search", "state": {"x": 1}})
    pump.feed("nonsense")
    pump.feed(delta("b"))
    finish_and_join(pump, fake, "ab")

    assert [c[0] for c in recorder.sent()] == [protocol.STREAM, protocol.DONE]
    assert recorder.sent(protocol.STREAM)[0][2]["items"] == [delta("ab")]
    assert pump.stats()["failed"] is False


def test_finish_during_the_pacing_wait_sends_done_at_once():
    waiting = threading.Event()
    calls = []

    def clock():
        calls.append(1)
        if len(calls) > 1:  # the pump is computing its pacing wait
            waiting.set()
        return 0.0

    def no_sleep(seconds):
        raise AssertionError("pacing must wait on the condition, not sleep")

    recorder = Recorder()
    pump = stream.StreamPump(TURN, recorder, interval_s=10_000.0, clock=clock, sleep=no_sleep)
    pump.feed(delta("partial"))
    assert waiting.wait(10)
    pump.finish("partial", {})
    assert pump.join(10), "finish waited out the interval"

    assert [c[0] for c in recorder.sent()] == [protocol.STREAM, protocol.DONE]


# --- Stage 2: hooks for the ledger, and done in parts ---------------------------


def test_on_batch_hears_each_stream_body_before_it_goes():
    fake, recorder = FakeTime(), Recorder()
    fake.hold.set()
    heard = []

    def on_batch(turn_id, n, kind, body):
        heard.append((turn_id, n, kind, body, len(recorder.sent())))

    pump = make(recorder, fake, interval_s=0.0, on_batch=on_batch)
    pump.feed(delta("one"))
    pump.feed({"t": "tool", "name": "search", "state": "started"})
    finish_and_join(pump, fake, "one")

    streams = recorder.sent(protocol.STREAM)
    assert [(h[0], h[1], h[2], h[3]) for h in heard] == [(TURN, c[2]["n"], protocol.STREAM, c[2]) for c in streams]
    assert all(h[4] == index for index, h in enumerate(heard))  # heard before its own send


def test_a_failing_on_batch_does_not_stop_the_stream():
    fake, recorder = FakeTime(), Recorder()
    fake.hold.set()

    def on_batch(*args):
        raise RuntimeError("ledger down")

    pump = make(recorder, fake, on_batch=on_batch)
    pump.feed(delta("hi"))
    finish_and_join(pump, fake, "hi")

    assert [c[0] for c in recorder.sent()] == [protocol.STREAM, protocol.DONE]


def test_finish_in_parts_sends_every_part_after_on_close():
    fake, recorder = FakeTime(), Recorder()
    fake.hold.set()
    closes = []
    pump = make(recorder, fake, on_close=lambda kind, bodies: closes.append((kind, bodies, len(recorder.sent()))))
    pump.feed(delta("x"))
    text = "é" * 200_000
    pump.finish(text, {"total_tokens": 2}, parts=True)
    assert pump.join(10)

    done = recorder.sent(protocol.DONE)
    assert len(done) >= 3
    assert "".join(c[2]["text"] for c in done) == text
    assert [c[2]["n"] for c in recorder.sent()] == list(range(len(recorder.sent())))
    (kind, bodies, sent_before), = closes
    assert kind == protocol.DONE and bodies == [c[2] for c in done] and sent_before == 1


def test_on_close_hears_a_failed_close():
    fake, recorder = FakeTime(), Recorder()
    fake.hold.set()
    closes = []
    pump = make(recorder, fake, on_close=lambda kind, bodies: closes.append((kind, bodies)))
    pump.fail("turn_failed")
    assert pump.join(10)

    assert closes == [(protocol.FAILED, [recorder.sent()[0][2]])]
    assert pump.next_n == 1


def test_a_refused_batch_is_not_sent_and_the_turn_fails_at_its_n():
    fake, recorder = FakeTime(), Recorder()
    fake.hold.set()
    closes = []
    calls = []

    def on_batch(turn_id, n, kind, body):
        calls.append(n)
        if n == 1:
            raise stream.HookRefused("ledger_unavailable")

    pump = make(recorder, fake, interval_s=0.0, on_batch=on_batch,
                on_close=lambda kind, bodies: closes.append((kind, bodies)))
    pump.feed(delta("one"))
    deadline = time.monotonic() + 5
    while not recorder.sent(protocol.STREAM) and time.monotonic() < deadline:
        time.sleep(0.005)
    pump.feed(delta("two"))
    assert pump.join(10)
    pump.finish("one two", {})  # the run ends later: nothing more goes

    sent = recorder.sent()
    assert [(c[0], c[2]["n"]) for c in sent] == [(protocol.STREAM, 0), (protocol.FAILED, 1)]
    assert sent[1][2]["code"] == "ledger_unavailable"
    assert closes == [(protocol.FAILED, [sent[1][2]])]
    assert pump.next_n == 2


def test_an_on_close_that_declines_sends_no_close():
    fake, recorder = FakeTime(), Recorder()
    fake.hold.set()
    pump = make(recorder, fake, on_close=lambda kind, bodies: False)
    pump.finish("hi", {})
    assert pump.join(10)

    assert recorder.sent() == []


def test_an_idle_pump_stops_when_its_grant_is_gone():
    fake, recorder, asked = FakeTime(), Recorder(), []
    pump = make(recorder, fake, on_idle=lambda: asked.append(1) and False)
    assert pump.join(10)  # nothing fed: the first idle check ends it
    pump.finish("late", {})
    assert len(asked) == 1 and recorder.sent() == []


def test_an_idle_pump_whose_grant_holds_still_sends_a_later_prompt_and_its_close():
    fake, recorder, asked = FakeTime(), Recorder(), threading.Event()
    fake.hold.set()

    def granted():
        asked.set()
        return True

    pump = make(recorder, fake, on_idle=granted, interval_s=0.0)
    assert asked.wait(10)
    pump.prompt("p1", "approval", "Run it?", ["once", "deny"])
    assert recorder.started.wait(10)
    pump.finish("done", {})
    assert pump.join(10)
    assert [c[0] for c in recorder.sent()] == [protocol.PROMPT, protocol.DONE]


def test_a_finish_wakes_an_idle_pump_without_an_idle_check():
    fake, recorder, asked = FakeTime(), Recorder(), []
    fake.hold.set()
    pump = make(recorder, fake, on_idle=lambda: asked.append(1) or True)
    pump.finish("done", {})
    assert pump.join(10)
    assert not asked and [c[0] for c in recorder.sent()] == [protocol.DONE]
