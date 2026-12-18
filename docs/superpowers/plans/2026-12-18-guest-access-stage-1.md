# Guest access, stage 1: streaming proof — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Carry one real guest turn end to end, from a guest's sealed message through the rooms mailbox to the owner's Hermes and back as a streamed reply. Measure it, so batch size and the mailbox's guest allowance come from real numbers.

**Architecture:** The owner's plugin gets a guest lane, with its own identity and its own inbox on the rooms mailbox (the doc's "owner's guest inbox"), separate from Links. A guest's `guest.send` envelope arrives there. The lane runs the turn through Hermes' API server session stream (`POST /api/sessions/{id}/chat/stream`, SSE) in the bot's profile. It batches the stream into `guest.stream` envelopes sealed to the guest, then closes with `guest.done` or `guest.failed`. Stage 1 ships the real lane pieces, dormant: no owner can create a guest until stage 2. It also ships a `guests probe` command that plays a throwaway guest against a real host and reports timings.

**Tech Stack:** Python 3.11 plugin (stdlib `urllib`, threads, as `room_links.py` does), the existing `room_identity` / `room_envelope` / `room_mailbox` modules, and the Node mailbox (`mailbox/`).

**Spec:** Claude Doc "Guest access to shared bots", https://claude.ai/artifact/Dd6L8Hhb9eLtvv5okLNVAR (approved by Eric, 2026-12-18). The relevant sections are How it works > The guest protocol, and Stages 1.

## Global Constraints

- Everything lives in the plugin, the mailbox and the apps. No Hermes core change.
- The mailbox sees only ciphertext. Every guest envelope is `room_envelope.seal`ed to the recipient and signed (same scheme as Links).
- The envelope limit is `room_envelope.MAX_BYTES` (262,144). The mailbox's sender rate is `sendsPerMinutePerSender` 600 and its wait cap is `maxWaitSeconds` 25 (`mailbox/src/limits.mjs`).
- Target batch interval is 0.25 to 0.5 s ("reads as live"). Stage 1 starts at 0.25 s and the probe decides the final value.
- No plugin version bump. The lane is dormant, so no `changes/` note in stage 1.
- Never add Co-Authored-By or AI attribution lines to commits. Branch: `claude/project-thread-g52zra`, kept off the 2.7.0 release.
- Do not log grants, tokens or message text. Log timings and sizes only.
- `python3 upstream/contract.py write` after adding Hermes API routes to the contract (the session create and session chat stream are new integration points; say "guest lane turns" in `notes`).

## Review Focus

1. **The API server isn't on, or the profile's key is refused.** The probe and lane should fail with a `guest.failed` `code: "api_server_off"` or `"api_key_refused"`, not a traceback. The test goes in Task 4.
2. **The stream dies mid-turn** (Hermes restart, SSE cut). The guest should get `guest.failed` `code: "stream_lost"` after the text already sent, never silence. The test goes in Task 4.
3. **A mailbox send fails while the stream runs** (429, a network blip). The pump should retry with the same message id (idempotent) and keep accumulating, so no delta is lost or doubled. The test goes in Task 2.
4. **One delta larger than an envelope** (a pasted wall of text as a single chunk). The batcher splits it across envelopes in order. The test goes in Task 2.
5. **Envelopes from an unknown or forged sender** in the guest inbox. The lane drops them without reading further or answering. The test goes in Task 3.

---

### Task 1: Guest protocol bodies

**Files:**
- Create: `guest_protocol.py`
- Test: `tests/test_guest_protocol.py`

**Interfaces:**
- Produces:
  - Kinds: `SEND = "guest.send"`, `STREAM = "guest.stream"`, `DONE = "guest.done"`, `FAILED = "guest.failed"`.
  - `TURN_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")`.
  - `MAX_TEXT = 32_000`.
  - `@dataclass(frozen=True) class GuestSend: turn_id: str; chat_id: str; text: str`
  - `send_body(turn_id, chat_id, text) -> dict` and `parse_send(body: Any) -> GuestSend`
  - `stream_body(turn_id: str, n: int, items: list[dict]) -> dict`, where items are `{"t":"delta","text":str}` or `{"t":"tool","name":str,"state":"started"|"completed"|"failed"}`
  - `done_body(turn_id, n, text, usage: dict) -> dict` and `failed_body(turn_id, n, code: str) -> dict`
  - `message_id(turn_id: str, n: int) -> str`, returning `f"g.{turn_id}.{n}"`. This is the mailbox Idempotency-Key and must match `room_envelope.MESSAGE_ID`.
  - Every parser raises `room_envelope.EnvelopeError("malformed", …)` on a bad body.
- `CHAT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")`; `chat_id` is the Hermes session id; `n` counts from 0 per turn and is contiguous across stream, done and failed.

- [ ] **Step 1: Write the failing tests**
  - `test_a_send_round_trips`
  - `test_a_send_with_empty_or_too_long_text_is_malformed`: `""` and `"x" * 32_001` both raise.
  - `test_ids_outside_the_pattern_are_malformed`: `"short"` and `"a/b" * 4` both raise.
  - `test_message_ids_fit_the_mailbox`: `room_envelope.MESSAGE_ID.match(message_id("a"*64, 99999))`.
  - `test_a_tool_item_names_its_state`: a tool item with state `"running"` raises.
  - `test_a_sealed_send_opens_to_the_same_body`: seal with `room_envelope.seal(... kind=SEND, body=send_body(...))`, open with `open_envelope`, `parse_send` gives the same `GuestSend`.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_protocol.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `guest_protocol.py`. It imports only `room_envelope`, as `room_envelope.py` imports only identity and sealing.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit with `git add guest_protocol.py tests/test_guest_protocol.py && git commit -m "Guest lane: protocol bodies for send, stream, done, failed"`.

### Task 2: Stream pump (batching and ordered, retried sends)

**Files:**
- Create: `guest_stream.py`
- Test: `tests/test_guest_stream.py`

**Interfaces:**
- Consumes: `guest_protocol.stream_body`, `done_body`, `failed_body`, `message_id`, `STREAM`, `DONE`, `FAILED`.
- Produces: `class StreamPump`
  - `__init__(self, turn_id: str, send: Callable[[str, str, dict], None], *, interval_s: float = 0.25, max_item_bytes: int = 180_000, clock=time.monotonic, sleep=time.sleep, retries: int = 4)`. `send(kind, message_id, body)` raises `room_mailbox.MailboxError` on a mailbox failure, or `room_envelope.EnvelopeError` if sealing fails. The pump catches both: an `EnvelopeError` stops it like a lasting failure, never escaping the thread.
  - `feed(self, item: dict) -> None`: thread-safe, never blocks on the network.
  - `finish(self, text: str, usage: dict) -> None` and `fail(self, code: str) -> None`: flush what's pending, then send the closing envelope.
  - `join(self, timeout: float) -> bool`
  - `stats(self) -> dict` with keys `batches`, `bytes`, `first_send_at`, `last_send_at`, `retries`, `failed`.
- Behavior:
  - One sender thread sends at most one batch per `interval_s`.
  - While a send is in flight, `feed` keeps accumulating, and the next batch carries all of it, so batches coalesce under a slow mailbox.
  - Adjacent delta items merge into one.
  - A batch's JSON-encoded body (measured after escaping, as `seal` encodes it) stays under `max_item_bytes`; 180,000 leaves room for sealing's base64 growth (4/3) and the ~550-byte header under `MAX_BYTES`. A single longer delta splits across consecutive `n`.
  - A retryable `MailboxError` (`.retryable`) resends the same `message_id` with backoff 0.25, 0.5, 1, 2 s. A non-retryable error, or retries running out, stops the pump and calls nothing further. `stats()["failed"]` is set.

- [ ] **Step 1: Write the failing tests.** They use a fake clock and a recording `send`.
  - `test_deltas_in_one_interval_go_as_one_batch`: three feeds 0.05 s apart produce one STREAM with one merged delta.
  - `test_a_slow_send_coalesces_what_arrives_meanwhile`: the first send sleeps 1 s and ten feeds arrive meanwhile. Exactly two STREAM sends result, and the second holds all ten.
  - `test_n_is_contiguous_through_done`: every sent `n` is `0..k` with no gaps, and DONE's `n` is k.
  - `test_a_delta_bigger_than_an_envelope_splits_in_order`: one 450 KB delta produces 3 batches. Their joined text equals the input, and each sealed envelope is ≤ `room_envelope.MAX_BYTES`.
  - `test_a_retryable_failure_resends_the_same_message_id`: a 429-like retryable error once, then success, gives two calls with an identical `message_id` and text that isn't doubled.
  - `test_a_lasting_failure_stops_the_pump`: a non-retryable error leads to no further sends and `stats()["failed"] is True`.
  - `test_fail_after_text_sends_failed_last`: feed, then `fail("stream_lost")`. The last call is FAILED with that code, after the pending STREAM.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_stream.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement `guest_stream.py`. Use a `threading.Condition` guarding a pending list. The sender thread waits on it with `timeout=interval_s` since the last send.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit with `git commit -m "Guest lane: stream pump batches a reply into ordered, retried envelopes"`.

### Task 3: The owner's guest lane (identity, inbox, reading)

**Files:**
- Create: `guest_lane.py`
- Modify:
  - `room_identity.py`: add a keyword `directory: str = DIRECTORY` to `load` and `load_or_create`. The default keeps every current caller.
  - `room_links.py`: lift `Links._configured_url` to a module function `configured_mailbox_url() -> str`, and have `Links` call it.
- Test: `tests/test_guest_lane.py`. It reuses the `mailbox_url` fixture's approach from `tests/test_room_mailbox.py` (a real Node mailbox, skipped where Node can't run it); move that fixture to `tests/conftest.py` so both files use it.

**Interfaces:**
- Consumes: `guest_protocol.*`, `room_envelope.seal/open_envelope/peek`, `room_mailbox.Mailbox`, `room_mailbox.send`, `room_mailbox.new_token`, `room_mailbox.token_sha256`.
- Produces:
  - `DIRECTORY = "conduit-guests"`: identity file and `peers.json` (0600, file-locked like `links.json`).
  - `@dataclass(frozen=True) class GuestPeer: id: str; inbox: str; sign_public: bytes; seal_public: bytes; mailbox_url: str; send_token: str`. This is how the lane reaches the guest; `id` matches `room_envelope.LINK_ID`.
  - `class GuestLane`:
    - `__init__(self, root, *, clock=time.time)`
    - `identity(self) -> room_identity.Identity`, under `root/conduit-guests/`
    - `mailbox(self) -> room_mailbox.Mailbox`, registered once
    - `admit(self, peer: GuestPeer) -> str`: stores the peer, registers a sender `peer.id` on the owner's guest inbox with a fresh token, and returns that token, which the guest uses to send to the owner.
    - `forget(self, guest_id: str) -> None`: deletes the sender and the peer.
    - `send(self, peer: GuestPeer, kind: str, message_id: str, body: dict) -> None`: seals with `link=peer.id` and sends to the peer's inbox with `peer.send_token`.
    - `read_once(self, wait: int) -> list[tuple[GuestPeer, room_envelope.Opened]]`: fetches, opens only envelopes whose header `link` is an admitted peer, whose `from` is that peer's inbox, and whose signature verifies with that peer's key. It acks every envelope it read, dropped ones included.
- `GuestLane` does not start threads. The loop that serves turns is stage 2's (the probe drives `read_once` itself).

- [ ] **Step 1: Write the failing tests**
  - `test_the_guest_lane_has_its_own_identity`: `GuestLane(root).identity().inbox != room_identity.load_or_create(root).inbox`.
  - `test_an_admitted_guest_sends_and_the_lane_opens_it`: done against the real mailbox. The guest identity seals `send_body`, `room_mailbox.send` uses the admit token, and `read_once(wait=1)` returns the parsed body.
  - `test_an_envelope_from_an_unknown_link_is_dropped_and_acked`: `read_once` returns `[]`, and a second `read_once` is also `[]` (acked).
  - `test_an_envelope_signed_by_another_key_is_dropped`
  - `test_forget_removes_the_sender`: a send with the old token is then refused by the mailbox.
  - `test_links_still_use_conduit_rooms`: the existing `tests/test_room_links.py` passes unchanged.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_lane.py tests/test_room_links.py tests/test_room_mailbox.py -q`. Expected: the new tests FAIL and the existing ones PASS.
- [ ] **Step 3:** Implement as specified.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit with `git commit -m "Guest lane: own identity and inbox; admit, forget, send, read"`.

### Task 4: Run a turn through the session stream

**Files:**
- Create: `guest_turns.py`
- Modify: `upstream/contract.yml` (via `python3 upstream/contract.py write`)
- Test:
  - `tests/test_guest_turns.py`, with a fake API server: an `http.server` thread that writes SSE frames, as `tests/test_local_live.py` does around line 1475.
  - `upstream/test_guest_turns_upstream.py`, against real Hermes, with a fake model provider as other upstream tests use. It asserts that a session made with `POST /api/sessions` streams `assistant.delta` then `done`.

**Interfaces:**
- Consumes: `room_setup.local_api_url(hermes, home, profile) -> str` and the profile's API server key (read where `room_setup` reads it; never logged).
- Produces:
  - `@dataclass class TurnResult: text: str; usage: dict; failed: Optional[str]; first_delta_at: Optional[float]`
  - `create_chat(api_url: str, api_key: str, *, guest_id: str) -> str`: calls `POST /api/sessions` with `{"source": "conduit_guest"}` and returns the session id.
  - `run_turn(api_url, api_key, session_id, text, *, author: dict, on_item: Callable[[dict], None], timeout_s: float = 600, clock=time.monotonic) -> TurnResult`. It calls `POST /api/sessions/{session_id}/chat/stream` with `{"message": text, "author": author}` and `Authorization: Bearer <key>`.
- SSE mapping:
  - `assistant.delta` becomes `{"t":"delta","text":delta}`.
  - `tool.started`, `tool.completed` and `tool.failed` become `{"t":"tool","name":tool_name,"state":...}`.
  - `assistant.completed` sets the final text.
  - `run.failed` and `error` give `failed="turn_failed"`.
  - `done` ends the turn.
  - Connection refused gives `failed="api_server_off"`; 401/403 gives `failed="api_key_refused"`.
  - EOF before `done` gives `failed="stream_lost"`.
  - Approvals (`approval.request`) are out of stage 1. They're logged as seen, and the turn waits (stage 2 routes them).
- `author` is `{"id": f"guest:{guest_id}", "name": <guest name>, "is_bot": false}`, which labels memory with the speaker (doc: Shared guest facts tagged by name).

- [ ] **Step 1: Write the failing tests**
  - `test_deltas_and_tools_become_items_in_order`
  - `test_completed_text_is_the_result`
  - `test_eof_before_done_is_stream_lost`: the fake server closes after two deltas. `failed == "stream_lost"`, and both items were delivered.
  - `test_no_api_server_is_api_server_off`: a closed port.
  - `test_a_refused_key_is_api_key_refused`: a 401.
  - `test_the_key_never_reaches_the_log` (caplog)
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_turns.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement `guest_turns.py`. Read the SSE stream line by line with `http.client` and a socket timeout of 30 s between frames (the API server sends keepalives).
- [ ] **Step 4:** Run the same command. Expected: PASS. Then run `python3 upstream/contract.py write` and `HERMES_BIN=/tmp/hermes/.venv/bin/hermes /tmp/hermes/.venv/bin/python -m pytest --rootdir=upstream upstream/test_guest_turns_upstream.py`. Expected: PASS.
- [ ] **Step 5:** Commit with `git commit -m "Guest lane: run a turn through the API server's session stream"`.

### Task 5: `hermes conduit-push guests probe`

**Files:**
- Create: `guest_probe.py`
- Modify: `cli.py`, adding the `guests` subcommand with one action, `probe`. It is hidden from `--help` (`help=argparse.SUPPRESS`) until stage 2 makes guests real, which is why stage 1 needs no `changes/` note.
- Test: `tests/test_guest_probe.py`, which wires the real Node mailbox to the fake SSE server from Task 4.

**Interfaces:**
- Consumes: Tasks 1-4.
- Produces:
  - `probe(root, *, profile: str, message: str, interval_s: float = 0.25, turns: int = 3, out: Optional[TextIO] = None) -> dict` (`None` means `sys.stdout`, read at call time so `capsys` sees it)
  - The CLI is `hermes conduit-push guests probe [--profile P] [--message M] [--interval S] [--turns N] [--json]`.
- Behavior:
  1. Make a throwaway guest identity in a temp dir and register its inbox on the configured mailbox.
  2. `GuestLane.admit` a `GuestPeer` for it, and `create_chat` in the profile.
  3. For each turn: the guest sends `guest.send`; the probe's lane `read_once(wait=25)`; `run_turn` feeds a `StreamPump` that sends to the guest inbox; a guest reader thread long-polls its inbox (`wait=25`) from the mailbox's cursor, opens and timestamps each envelope, and acks once a fetch brings the turn's close (no ack between a turn's reads).
  4. Always clean up, including on errors: `forget`, delete the guest inbox, and delete the session (`DELETE /api/sessions/{id}`).
- Report, per turn and as a median:
  - `send_to_lane_s`: guest send until the lane read it.
  - `first_token_host_s`: lane read until the first SSE delta.
  - `first_token_guest_s`: guest send until the first STREAM with a text delta opened on the guest.
  - `gap_p50_s` and `gap_p95_s`: between STREAM arrivals on the guest (host pauses, a model stall or a tool, included).
  - `deliver_p50_s` and `deliver_p95_s`: per envelope, its arrival at the guest minus when the lane started sending it (matched by `n`): the mailbox leg alone.
  - `multi_envelope_fetches`: guest reads that brought more than one of the turn's envelopes.
  - `batches`, `bytes`, `retries`, `total_s`.
  - `mailbox_sends_per_min_peak`: the peak over any 60 s window, compared against 600.
- Prints one line per turn and a summary, or the dict with `--json`. No message text is printed.

- [ ] **Step 1: Write the failing tests**
  - `test_probe_runs_turns_end_to_end_and_reports_timings`: 2 turns against the fakes. Every key is present, `batches >= 1`, and the guest's joined text equals the fake reply.
  - `test_probe_cleans_up_on_failure`: the fake API server returns 401. The report has `failed: "api_key_refused"`, and afterwards the guest inbox and the lane's sender are gone (the mailbox's `senders()` is empty).
  - `test_probe_prints_no_message_text` (capsys)
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_probe.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the whole plugin suite, `python -m pytest --rootdir=tests tests -n auto --dist worksteal`. Expected: PASS.
- [ ] **Step 5:** Commit with `git commit -m "guests probe: time a guest turn through the mailbox end to end"`. Open the notifier PR (draft, Siblings = the Guest access map entry, Desktop = Not needed, the lane is dormant), plus the app PR adding the **Guest access** entry to `docs/FEATURE_MAP.md` (phone, desktop and plugin lines as gaps, naming stages 2-7). Merge both by the usual rules.

### Task 6: Measure on a real host and set the numbers

**Files:**
- Modify: `guest_stream.py` (`interval_s` default), `mailbox/src/limits.mjs` and `mailbox/README.md` (Limits), only if the numbers call for it. Also update the design doc's stage 1 line with the results.

- [ ] **Step 1:** After the Task 5 PR merges and the release workflow cuts the version, update the plugin on .52 over Remote Control on Asuka (per the test-hosts-yourself rule; rollback is `git checkout` of the previous commit in `~/.hermes/plugins/conduit_push`). Run `hermes conduit-push guests probe --profile <a small bot> --turns 5 --json` at `--interval 0.25`, `0.35` and `0.5`.
- [ ] **Step 2:** Pass criteria, per Eric's "reads as live":
  - `first_token_guest_s` minus `first_token_host_s` ≤ 0.8 s median.
  - `gap_p95_s` ≤ 2 × interval.
  - `mailbox_sends_per_min_peak` ≤ 300, half the sender cap, which leaves room for tool events and a second chat.
  - Pick the smallest interval that passes.
- [ ] **Step 3:** If the peak is over 300 at the chosen interval, raise the interval rather than `sendsPerMinutePerSender`. If two guests in a household would hit `registrationsPerHourPerClient` (10), note it in the README and leave the limit (the doc's risk, revisited in stage 2 with real invites).
- [ ] **Step 4:** Write the numbers into the design doc (stage 1 line) and the PR. Commit any default change with `git commit -m "Guest lane: batch interval from the stage 1 probe"`. Merge by the usual rules.

---

## Later stages (outline; each gets its own plan when it starts)

2. **Text guests.** Invites (QR and Copy invite, one join in 24 h, reusing `room_invites` shapes); `guests.json` records (Shared/Private, cap, devices); the lane loop (leased like `LinkLoop`); Private filters (past-chat search, memory guard); the Conduit tool allowlist; approvals and questions routed to the sender; usage and cap; Revoke and Leave; `hermes conduit-push guests list|revoke`. Phone and desktop: owner Share and Settings > Multiplayer > Guests; guest first screen, join, home, chat, settings, revoked. Composer: +, text, mic, Send/Stop; no model, effort or slash commands. The feature map entry gets updated.
3. **Everything a chat has.** Pictures, files up to 16 MB (room files' transfer), voice messages, cards, and guest-scoped push registrations on the relay.
4. **Calls.** Classic over the lane, then Live with call passes (Gemini ephemeral tokens, OpenAI Realtime client secrets; other providers get the key, per Eric).
5. **Reminders.** Guest-owned jobs (notify, post, call the guest), the Reminders screen, Siri "Ask Furina" and the Share sheet; Revoke and Leave delete them.
6. **The guest's phone, opt-in.** Calendar, reminders and location, answered by the guest's device over the lane.
7. **Watch and CarPlay** for guests.
