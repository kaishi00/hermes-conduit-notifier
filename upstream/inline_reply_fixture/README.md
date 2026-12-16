# Inline HTML reply fixture (synthetic only)

This is a regression fixture, not a production producer API. It shows that a plugin-owned HTML document can ride in the finalized assistant reply and survive an authenticated history read without a Live Page, a native schema, or a client sandbox change. The examples are **North Pier Forecast** (static) and **Stockroom Count** (a button updating local DOM text). The stockroom template escapes the label and accepts a bounded integer; neither template loads remote resources or calls a bridge. Tool results do not contain HTML. The final assistant row does, so it can be replayed with the conversation like other assistant text.

## Run

From the notifier checkout, with Python and already-installed dependencies for a clean Hermes source checkout (tested with Hermes `3158e0779add50282a6fa69e16e4eb2a26a9a623`):

```bash
python3 -m unittest upstream.inline_reply_fixture.test_adapter -v
HERMES_TEST_PYTHON=/path/to/hermes-environment/bin/python \
  bash upstream/inline_reply_fixture/run-host.sh \
    --hermes /path/to/hermes-source --output ./inline-fixture-results
```

Use `INLINE_RUNTIME_PATHS` if the test interpreter gets its dependencies from separately activated runtime directories; the runner only forwards those paths to the children. Use an output directory outside the notifier checkout when keeping evidence. The runner checks all three plugin manifests and the scratch config before loading them; it runs real Hermes plugin dispatch in `in_process` and `host`, uses only a scripted loopback model, and checks Pages before and after. A separate process uses Hermes' real dashboard auth middleware and history endpoints to recover exact reply bytes and independently check Pages. `--mode in_process --baseline` is a deliberate failure: the unmodified notifier returns the normal text instead of a card. Do not install the examples in a real profile.

The test runner makes synthetic admissions before any model request. The disposable notifier copy wraps its **one existing** transform, calls the original first, and attaches only after a matching synthetic admission and successful opted-in tool event. No tool exposes arbitrary markup, no live config is read, and no output is sent to an actual client or notification service. The denied routes are simulated labels, not end-to-end tests of those delivery paths. Cancellation and same-session concurrency tests exercise fixture state only; they do not assert Hermes provides a cancellation signal before the output transform.

## What blocks production

- Hermes' `agent/turn_context.py` start hook and `agent/turn_finalizer.py` transform carry session and turn identity; neither supplies an authoritative final delivery audience. The transform also runs on recovery paths, without a final delivery disposition in its payload.
- The dashboard TUI path binds a live session record/fanout, not an authenticated sender-and-destination grant that follows the turn into the plugin host. The notifier's `reply_sources.turn_source` derives a client label partly from request headers and fanout membership. On the gateway's session authority path, `turn_surface` can correlate a separate report by session and prompt hash, which is a display hint, not authorization. Even a correctly identified initiator does not prove that the finalized reply is only routed to that transcript, or exclude an outbound push or voice consumer.
- `post_tool_call` can correlate a successful call with a turn, but doesn't authorize where the reply may go. `ctx.dispatch_tool` invokes registry tools; it doesn't issue a typed private producer capability bound to a delivery route. A session key or a value in the tool result is not a replacement.
- Without a host-owned admission and final delivery contract that survives isolation and accounts for persistence, fanout, cancellation and alternate delivery, the notifier cannot enable this safely. An implementation must preserve existing rewrites and held-stream safeguards; Hermes' output transforms are not a composition pipeline.
