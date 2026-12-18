# Guest access, stage 2: text guests (plugin) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An owner can invite a guest to one or more bots, and the guest can join, list and read chats, send text, watch the reply stream, answer approvals, stop a turn, and recover any reply a dropped connection interrupted. The owner can list, change and revoke guests. No reply is ever silently incomplete, and a reply is never fetched again by running the turn a second time.

**Architecture:** Stage 1's dormant pieces (`guest_protocol`, `guest_lane`, `guest_stream`, `guest_turns`) get a serving loop, `GuestLoop`, that holds a lease and reads the guest inbox. It hands each opened envelope to a handler by kind. Each guest is a record in `conduit-guests/guests.json`; each of their devices is a stage 1 `GuestPeer`. Every turn is written to a SQLite turn ledger (`conduit-guests/turns.db`) before it starts. Recover, Reconnect, Retry, duplicate protection and the hooks' "is this a guest turn" check all read that ledger. The gateway process runs the agent, so the hooks (owner-tool block, Private filters, approval routing) read the ledger from disk. The dashboard process runs the lane and the turns. Owner routes live in a new `dashboard/api/guests.py` module, and `hermes conduit-push guests list|revoke` is the CLI.

**Tech Stack:** Python 3.11 plugin with stdlib `sqlite3`, `http.client` and threads. It reuses `room_envelope`, `room_mailbox`, `room_identity`, `room_rules` and `sealing`, and talks to Hermes' API server (v1.0.4, 3158e07).

**Spec:** Claude Doc "Guest access to shared bots", https://claude.ai/artifact/Dd6L8Hhb9eLtvv5okLNVAR (approved by Eric 2026-12-18, rev 30). This plan implements Stage 2 ("Text guests"). The sections it argues from are: How it works (Invite and identity; The guest protocol; No reply is ever silently incomplete, with Recover, Reconnect, Retry; Turns, and Shared versus Private; Approvals and questions; Revoke and Leave) and Decisions, risks and builder's calls. Stage 1's plan is `docs/superpowers/plans/2026-12-18-guest-access-stage-1.md`.

**Siblings:** The iPhone/iPad app and the desktop get their own stage 2 plans, written once this plan's Task 2 has fixed the protocol (outline at the end). Stage 2 ships on all three together. The plugin side stays dormant until the apps land: the routes exist, but no app calls them, and the CLI hides `probe`.

## Global Constraints

- No Hermes core change. Everything lives in the plugin, the mailbox and the apps.
- Every guest envelope is sealed and signed with `room_envelope.seal`. The mailbox sees only ciphertext. One envelope is at most `room_envelope.MAX_BYTES` (262,144) bytes.
- Batch interval is `0.25` s (stage 1 result, design doc rev 30).
- An invite is good for one join within 24 hours (`room_links.INVITE_TTL_S`). A guest has no expiry: they stay until revoked or until they Leave.
- Guest records are owner-only files (0600 file, 0700 directory) with a file lock, like `links.json`.
- A guest reaches only their bots. Every request is checked against the guest record (active, bot theirs, chat theirs under Private or the bot's under Shared). Anything else is refused with nothing read.
- Shared or Private is fixed per chat when the chat starts. A guest's mode applies to their new chats only.
- The guest can't change model, effort or provider. The lane refuses text starting with `/` (Hermes slash commands) with code `slash_refused`.
- Approvals and questions in a guest's turn go to that guest, not to the owner's push or calls. A guest's approval choices are Allow once, Always allow and Deny. Always allow is kept by the plugin for that guest and bot, never written to Hermes' own allowlist, so it never widens the owner's or another guest's turns (Eric, 2026-12-18: the guest app should feel like a consumer chat app).
- Conduit's own tools run in a guest turn only if they are on `GUEST_CONDUIT_TOOLS` (an allowlist; a new Conduit tool is out until named). Hermes' own tools follow the bot's permissions.
- Private guest turns don't write the bot's memory or skills (`room_rules.LEARNING_BLOCK`). Past-chat search in a Private turn sees only that guest's chats, and the bot's other chats never see a Private guest's.
- Usage counts turns always and tokens where Hermes reports them. The daily turn cap is optional (None means no cap).
- Never log tokens, keys, secrets or message text. Log codes, sizes and timings.
- No plugin version bump. Add one `changes/guest-access.md` note in the last task (a New and improved line, worded for owners).
- After adding a Hermes import or route, run `python3 upstream/contract.py write` and commit it. Name what it feeds in `notes` ("guest lane: …").
- Branch: `claude/project-thread-g52zra`, restarted from main. Off the 2.7.0 app release. No Co-Authored-By or AI attribution lines in commits.
- The feature map entry "Guest access" (hermes-conduit `docs/FEATURE_MAP.md`) is updated by the app plan's first PR. This plan's PRs fill Siblings and Desktop sections that name it.

## Review Focus

1. **The plugin or Hermes restarts mid-turn.** On start, the ledger marks every `running` or `waiting` turn that no live thread owns as `lost`, and sorts its tools from the ledger's own tool records (made from the stream as each tool starts and ends) checked against the transcript: `done`, `failed`, or `unknown` (started, no result saved). An action can succeed before its result is saved, so a tool with no result is never reported as done or not done (Eric, 2026-12-18). A later `guest.sync` answers `lost` with those tools, and never re-runs the turn. Test in Task 4 (`test_restart_marks_orphaned_turns_lost`) and Task 7 (`test_sync_of_a_lost_turn_lists_its_tools`).
2. **A mailbox redelivery or double tap of `guest.send` with the same turn id.** The send answers with the existing turn's state and starts nothing. A retried approval answer answers once. Test in Task 6 (`test_a_repeated_send_starts_no_second_turn`) and Task 8 (`test_a_repeated_approval_answer_posts_once`).
3. **A revoked guest's envelope still in the inbox, or a turn of theirs still running.** Revoke stops the turn (`POST /v1/runs/{id}/stop`), deletes every device's sender, and refuses every envelope after it (`guest.revoked`). Test in Task 9 (`test_revoke_stops_a_running_turn_and_refuses_after`).
4. **A Private guest names another chat's id** (an owner's chat or another guest's) in page, send or sync. Refused `not_yours` with nothing read. Test in Task 5 (`test_a_private_guest_cannot_read_another_chat`).
5. **A done text larger than an envelope** (a 300 KB reply). It goes out as numbered parts that reassemble exactly. Recover sends the same parts. Test in Task 2 (`test_done_parts_round_trip_a_long_text`) and Task 7 (`test_recover_resends_parts`).

---

### Task 1: Carried stage 1 leftovers, and mailbox connections reused

These are the minors parked in stage 1's ledger (`/mnt/project-files/guest-access/stage-1-ledger.md`), plus a fix the four-guest test on .52 (2026-12-18) showed is needed first. `room_mailbox._request` opens a new connection, with a new DNS lookup, for every mailbox call. Four guests streaming at once made enough lookups that the host's DNS server (behind Tailscale) refused every query for about 2.5 minutes, which also cut off a bot's model and agentmail. With one saved lookup the same test passed.

**Files:**
- Modify: `room_mailbox.py` (connection and lookup reuse), `guest_lane.py` (read error handling), `guest_probe.py` (comments, `_HINTS`)
- Test: `tests/test_room_mailbox.py`, `tests/test_guest_lane.py`, `tests/test_guest_probe.py`

**Interfaces:**
- Produces:
  - `room_mailbox` keeps one keep-alive `http.client.HTTPSConnection` per (host, port) per thread (`threading.local`), reused across calls. One that fails before an answer is closed and retried once on a fresh connection; a long poll keeps its own. The resolved address is kept `DNS_TTL_S = 300` per host, so the mailbox costs about one lookup per host per 5 minutes however many guests stream. Links and the guest lane both get it, because both use `_request`. TLS still checks the host name. Proxies don't change: a call that goes through `CONDUIT_PUSH_PROXY` (`push_proxy.opener`) or the environment's proxy keeps going through it, on a kept connection to the proxy (CONNECT tunnel per mailbox host, pool keyed by proxy and host) with no lookup of its own, and `_check_public` keeps skipping its lookup when proxied.
  - `guest_lane.RETRYABLE_STATUSES = frozenset({429, 502, 503, 504, 507})`. A lane read waits out only these (and a statusless network error). A `bad_answer` with any other status, or with no status, raises `GuestLaneError`.

- [ ] **Step 1: Write the failing tests**
  - `test_a_statusless_bad_answer_raises` (lane read): a fake mailbox raises `MailboxError("bad_answer", status=None)`, and `read_once` raises `GuestLaneError` with code `mailbox_bad_answer`.
  - `test_a_permanent_bad_answer_raises`, parametrized over 400, 403 and 500: it raises. The same test with 503 waits and retries.
  - `test_clock_off_has_a_hint`: `guest_probe._HINTS["mailbox_clock_off"]` exists and names the device clock.
  - `test_mailbox_calls_reuse_one_connection` (tests/test_room_mailbox.py, against the real `mailbox/` server, `needs_node`): 50 sends and a fetch make one TCP connection and one name lookup (`socket.getaddrinfo` counted with a wrapper).
  - `test_a_proxied_call_still_goes_through_the_proxy`: with `CONDUIT_PUSH_PROXY` set to a local CONNECT proxy, calls reach the mailbox through it, reuse the tunnel, and make no direct lookup of the mailbox host.
  - `test_a_dropped_kept_connection_is_retried_once`: the server closes the kept connection; the next call succeeds on a new one; a send keeps its Idempotency-Key, so the retry can't deliver twice.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_lane.py tests/test_guest_probe.py tests/test_room_mailbox.py -q`. Expected: the 6 new tests FAIL.
- [ ] **Step 3:** Implement. Also move the comment "After the pump gave up…" from above `SEND_RETRIES` to `FAILED_GRACE_S`, and give `CLOSE_GRACE_S` its own one-line comment.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Mailbox calls reuse connections and lookups; guest lane waits out only retryable answers"`. This step needs a `changes/` note (Fixes: "Linked Rooms and Links make far fewer connections and DNS lookups to the rooms mailbox.").

---

### Task 2: Protocol v2 bodies

**Files:**
- Modify: `guest_protocol.py`
- Test: `tests/test_guest_protocol.py`

**Interfaces:**
- Consumes: stage 1's `SEND/STREAM/DONE/FAILED`, `TURN_ID`, `CHAT_ID`, `MAX_TEXT`, `message_id`, `stream_body`, `failed_body`.
- Produces. Every request a guest sends carries `req`, a guest-made id matching `TURN_ID`. It is the request's dedupe key, and every answer echoes it.
  - **Guest to owner:**
    - `JOIN = "guest.join"`: `{req, invite, secret, device: {name}, inbox, sign, seal, mailbox, token}`. Sent once, as the invite's one-time sender.
    - `BOTS = "guest.bots"`: `{req}`.
    - `CHATS = "guest.chats"`: `{req, bot}`.
    - `PAGE = "guest.page"`: `{req, chat, before?: int}`.
    - `SEND` gains optional `bot` (needed only when `chat` is `"new"`) and optional `retry_of` (a turn id).
    - `STOP = "guest.stop"`: `{req, turn}`.
    - `ANSWER = "guest.answer"`: `{req, turn, prompt, choice}`. `choice` is `"once"`, `"always"` or `"deny"` for an approval, or the answer text (at most 2,000 chars) for a question.
    - `SYNC = "guest.sync"`: `{req, turn, after: int}`. `after` is the last n the guest placed, or -1 for none.
    - `LEAVE = "guest.leave"`: `{req}`.
  - **Owner to guest:**
    - `WELCOME = "guest.welcome"`: `{req, guest, owner, token, bots: [bot]}`. `token` is the device's send token from `GuestLane.admit`.
    - `REPLY = "guest.reply"`: `{req, ok: true, data}` or `{req, ok: false, code}`.
    - `STREAM`, `FAILED` (failed gains optional `tools: [{name, state}]` for a lost turn, `state` one of `"done"`, `"failed"`, `"unknown"`).
    - `DONE`, now in parts: `{turn, n, part, parts, text, usage?}`. `usage` rides only on the last part.
    - `PROMPT = "guest.prompt"`: `{turn, n, prompt, kind: "approval"|"question", text, choices}`.
    - `REVOKED = "guest.revoked"`: `{}`.
  - A `bot` on the wire is `{id, name, avatar?}`, where `id` is the profile name.
  - `DONE_PART_BYTES = 150_000`: the budget of one part's JSON-encoded body (`guest_stream._encoded_len`, which counts escapes, the same way `StreamPump` budgets a batch), leaving room for the seal and base64.
  - `done_parts(turn_id: str, first_n: int, text: str, usage: dict) -> list[dict]`. It splits on code-point boundaries so each part's encoded body stays within `DONE_PART_BYTES`. Each part takes the next n. An empty text is one part.
  - `parse_request(kind: str, body: Any) -> dict` returns a clean copy for every guest-to-owner kind and raises `EnvelopeError("malformed")` otherwise.
  - `reply_id(req: str) -> str` returns `f"r.{req}"`. It must match `room_envelope.MESSAGE_ID`.
  - `KINDS_FROM_GUEST: frozenset[str]` is every guest-to-owner kind. `guest_lane.KINDS` becomes it, minus `JOIN`, which only the invite sender may send.

- [ ] **Step 1: Write the failing tests**
  - `test_done_parts_round_trip_a_long_text`: `"é" * 200_000` splits into at least 3 parts; `"".join(p["text"] for p in parts)` equals the text; n runs first_n.. with no gaps; usage only on the last part; each part sealed stays `<= room_envelope.MAX_BYTES`.
  - `test_escape_heavy_done_parts_fit`: `"\\" * 200_000` and `'"' * 200_000` and `"\x01" * 100_000` each split so every sealed part stays `<= room_envelope.MAX_BYTES` and the joined text is exact.
  - `test_a_short_done_is_one_part`
  - `test_every_request_kind_parses_and_refuses_junk`: parametrized over the eight guest kinds, a good body round-trips; a missing `req`, a bad `chat` or a non-dict raises.
  - `test_answer_choice_is_at_most_2000_chars`: `"x" * 2001` raises and `"once"` parses. `parse_request` doesn't know the prompt's kind, so the approval-choice check is Task 8's.
  - `test_reply_ids_fit_the_mailbox`
  - `test_send_with_new_chat_needs_a_bot`: `chat: "new"` without `bot` raises.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_protocol.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement the bodies above in `guest_protocol.py`. Keep it importing nothing but `room_envelope`.
- [ ] **Step 4:** Run the same command. Expected: PASS, with stage 1's tests still green.
- [ ] **Step 5:** Commit: `git commit -m "Guest protocol: requests with ids, done in parts, prompts, welcome and revoked"`

---

### Task 3: Guest records

**Files:**
- Create: `guest_records.py`
- Test: `tests/test_guest_records.py`

**Interfaces:**
- Consumes: `guest_lane.DIRECTORY`, and the file-lock pattern of `guest_lane._PeerStore` (copy the pattern, don't import the private class).
- Produces:
  - `@dataclass(frozen=True) class Device: id: str` (the `GuestPeer.id`), `name: str`, `joined_at: int`, `last_seen: int`.
  - `@dataclass(frozen=True) class Guest: id: str; name: str; mode: Literal["shared","private"]; bots: tuple[str, ...]; cap_per_day: Optional[int]; created_at: int; revoked_at: Optional[int]; devices: tuple[Device, ...]`. It also has a property `active -> bool`.
  - `@dataclass(frozen=True) class Invite: id: str; guest_id: Optional[str]; name: str; mode: str; bots: tuple[str, ...]; secret_hash: str; expires_at: int`. `guest_id` is set for "Invite another device".
  - `class GuestRecords(root, *, clock=time.time)` with:
    - `invite(name, mode, bots, *, guest_id=None) -> tuple[Invite, str]` returns the invite and its secret. Only `sha256(secret)` is stored. At most `MAX_INVITES = 10` waiting.
    - `take_invite(invite_id, secret) -> Invite`. It is one-time and checked in constant time. It raises `GuestRecordError("invite_used"|"invite_expired"|"invite_unknown")`.
    - `add_device(invite: Invite, device: Device) -> Guest`. It makes the guest, or adds the device to `invite.guest_id`'s guest.
    - `get(guest_id) -> Optional[Guest]`, `by_device(device_id) -> Optional[Guest]` and `all() -> list[Guest]`.
    - `update(guest_id, *, name=None, mode=None, bots=None, cap_per_day=...) -> Guest`.
    - `seen(device_id) -> None`, which writes at most once a minute.
    - `revoke(guest_id) -> Guest` sets `revoked_at`.
    - `remove_device(guest_id, device_id) -> Guest`.
    - `forget(guest_id) -> None`, called after Leave or after a revoke's cleanup.
  - The file is `conduit-guests/guests.json`, `{"v":1,"guests":{…},"invites":{…}}`, mode 0600. Expired invites are dropped on every write.
  - `MAX_GUESTS = 50`. `bots` are profile names that must exist (`profile_names: Callable[[], set[str]]`, passed into `GuestRecords`).

- [ ] **Step 1: Write the failing tests**
  - `test_an_invite_joins_once`: the second `take_invite` raises `invite_used`.
  - `test_an_invite_runs_out_after_a_day`: the clock is moved +86_401, and it raises `invite_expired`.
  - `test_a_wrong_secret_is_unknown`: it raises `invite_unknown` and the invite is still usable after.
  - `test_another_device_joins_the_same_guest`: one guest, two devices, same chats key.
  - `test_the_file_is_owner_only`: `stat.S_IMODE(path.stat().st_mode) == 0o600`.
  - `test_an_unknown_bot_is_refused`: `invite(..., bots=("nobody",))` raises `GuestRecordError("unknown_bot")`.
  - `test_revoked_is_not_active`
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_records.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `guest_records.py`.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guest records: guests, devices and one-time invites"`

---

### Task 4: Turn ledger

**Files:**
- Create: `guest_ledger.py`
- Test: `tests/test_guest_ledger.py`

**Interfaces:**
- Produces:
  - `STATES = ("running", "waiting", "done", "failed", "lost")`.
  - `@dataclass(frozen=True) class Turn: id: str; guest_id: str; chat_id: str; profile: str; run_id: Optional[str]; state: str; last_n: int; text: Optional[str]; failure: Optional[str]; tools: tuple[tuple[str, str, str], ...]` (call id, name, state: `started`/`done`/`failed`, in run order); `retry_of: Optional[str]; started_at: int; ended_at: Optional[int]; usage: dict`.
  - `@dataclass(frozen=True) class Chat: id: str; profile: str; started_by: str` (a guest id, or `"owner"`), `mode: str` (`"shared"`/`"private"`, fixed at start), `created_at: int`.
  - `class Ledger(root, *, clock=time.time)` over `conduit-guests/turns.db` (SQLite, WAL, `busy_timeout` 5000, 0600), with:
    - `begin(turn_id, guest_id, chat_id, profile, *, retry_of=None) -> tuple[Turn, bool]`. The bool is True only when this call created the turn. A turn id already present returns the existing turn and False: this is the duplicate-send guard.
    - `set_run(turn_id, run_id)`, `waiting(turn_id)`, `resumed(turn_id)`, `tool(turn_id, call_id, name, state)`: one record per call, keyed by the stream event's `tool_call_id`, or by the call's index in the turn when the event has none (an ended event then matches the oldest started call of that name). Written on `tool.started` before the tool runs, then updated on `tool.completed` or `tool.failed`, so a crash in between leaves that call `started`. The lost report works call by call, so a tool run twice with only the first result saved reports one `done` and one `unknown`.
    - `batch(turn_id, n, kind, body)`: kept for Reconnect while the turn runs.
    - `batches_after(turn_id, n) -> list[tuple[int, str, dict]]`.
    - `end(turn_id, state, *, text=None, failure=None, usage=None, last_n)`. It drops the turn's batches.
    - `get(turn_id) -> Optional[Turn]`.
    - `active_guest_turn(session_id) -> Optional[Turn]`: the running or waiting turn in that Hermes session. Read by the hooks.
    - `add_chat(chat: Chat)`, `chat(chat_id) -> Optional[Chat]`, `chats_of(guest_id) -> list[Chat]`, `private_chat_ids() -> frozenset[str]`.
    - `reply(guest_id, req) -> Optional[dict]` and `remember_reply(guest_id, req, body)`: the request dedupe, keyed by both (guests choose `req`, so two guests may pick the same one), kept 7 days.
    - `usage_today(guest_id) -> dict`, `usage_month(guest_id) -> dict` (turns, input_tokens, output_tokens).
    - `orphaned(alive: set[str]) -> list[Turn]`: running or waiting turns not in `alive`.
    - `forget_guest(guest_id, *, chats: bool)`.
  - Ended turns are kept `KEEP_DAYS = 30`. A prune runs on open.
  - Module function `guest_turn_for_session(home: Path, session_id: str) -> Optional[Turn]`. It caches its read 2 s per session and is safe to call from the gateway's hooks (a read-only connection that never creates the file).

- [ ] **Step 1: Write the failing tests**
  - `test_begin_twice_returns_the_same_turn`: second call `(turn, False)`, state unchanged.
  - `test_batches_after_returns_only_later_ones_and_end_drops_them`
  - `test_restart_marks_orphaned_turns_lost`: begin two turns, a fresh `Ledger` on the same file, `orphaned(set())` lists both. The caller then ends them `lost` (Task 6 does).
  - `test_the_hook_read_sees_a_running_guest_turn_and_not_an_ended_one`
  - `test_the_hook_read_never_creates_the_database`: a call on an empty home leaves no file.
  - `test_replies_are_remembered_per_guest`: guest A's reply for `req` "r1" is not returned for guest B's "r1".
  - `test_usage_counts_turns_and_tokens_by_day`
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_ledger.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement. Use the existing `sqlite_journal.py` helpers if they fit the WAL setup; otherwise use plain `sqlite3` with the pragmas above.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guest turn ledger: turns, chats, batches, request dedupe and usage on disk"`

---

### Task 5: Chats a guest may see (lists and pages)

**Files:**
- Create: `guest_chats.py`
- Modify: `guest_turns.py` (adds `list_sessions`, `read_messages`)
- Test: `tests/test_guest_chats.py`, `tests/test_guest_turns.py`

**Interfaces:**
- Consumes: `Ledger.chat`, `chats_of`, `private_chat_ids`; `Guest`; and `guest_turns.api_endpoint(home, profile)`.
- Produces:
  - In `guest_turns`:
    - `list_sessions(api_url, api_key, *, limit=50, offset=0) -> list[dict]` calls `GET /api/sessions` (no `include_children`). It returns `{id, title, updated_at, source}`.
    - `read_messages(api_url, api_key, session_id, *, before: Optional[int], limit=40) -> dict` calls `GET /api/sessions/{id}/messages` and returns `{messages: [{id, role, text, at, author?}], more: bool}`. Only user and assistant text goes out: tool calls are named by tool, never their arguments or results.
  - In `guest_chats`:
    - `can_see(guest: Guest, chat: Optional[Chat], session: Optional[dict], ledger) -> bool`. This is the rule, in one place:
      - Private: the chat exists and `chat.started_by == guest.id`.
      - Shared: the chat's profile is one of `guest.bots` and the chat is not Private. A session the ledger doesn't know is the owner's own and visible if it is a plain chat. Room, child, cron, workstream and Bot Chat sessions are never visible (use `room_rules.in_a_room`, and the same marks the app's chat list hides).
    - `list_for(guest, profile, ledger, home) -> list[dict]` returns `{id, title, updated_at, started_by: {id, name}|"owner", mine: bool}`.
    - `page_for(guest, chat_id, before, ledger, home) -> dict`. It raises `GuestRefused("not_yours")` before any Hermes read when `can_see` is False for the ledger's view. For a Shared chat the ledger doesn't know, it reads the session's metadata first.
  - `class GuestRefused(Exception)` has a `code`. It lives in `guest_chats` and every handler uses it.

- [ ] **Step 1: Write the failing tests** (fake API server: the `http.server` thread pattern from `tests/test_guest_turns.py`)
  - `test_a_private_guest_cannot_read_another_chat`: a Private guest asks for an owner's chat, then for another guest's. Both raise `not_yours`, and the fake server saw zero requests.
  - `test_a_shared_guest_sees_the_owners_chats_and_shared_guests_but_not_private_ones`
  - `test_a_shared_guest_never_sees_a_room_or_cron_session`
  - `test_pages_carry_text_and_tool_names_only`: an assistant message with a tool call shows `tools: ["web_search"]` and no arguments.
  - `test_a_bot_not_shared_with_the_guest_is_not_yours`
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_chats.py tests/test_guest_turns.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement. Run `python3 upstream/contract.py write`: the session list and the messages routes are new integration points (notes: "guest lane: chat lists and pages").
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guest chats: who may see which chat, lists and pages"`

---

### Task 6: The serving loop and turns

**Files:**
- Create: `guest_loop.py`
- Modify: `guest_turns.py` (`run_turn` reports `run_id`, the approval event and tool names; `stop_run`)
- Test: `tests/test_guest_loop.py`

**Interfaces:**
- Consumes: `GuestLane.read_once/send/admit/forget`; `GuestRecords`; `Ledger`; `guest_chats`; `StreamPump(turn_id, send, interval_s=0.25)` (stage 1), which now also gets `on_batch=ledger.batch`; `guest_protocol` v2.
- Produces:
  - `guest_turns.run_turn` gains `on_event: Callable[[str, dict], None]`, which hears `run.started` (its `run_id`) and `approval.request` (the event dict).
  - `guest_turns.stop_run(api_url, api_key, run_id) -> bool` calls `POST /v1/runs/{run_id}/stop`.
  - `class GuestLoop(root, *, home, clock=time.time)` has `start() -> GuestLoop` (a daemon thread), `stop()`, `poll_once(wait: int) -> int` (the number handled; tests drive it) and `running: bool`.
    - **The lease** is `conduit-guests/loop.lock`, an `fcntl` lock taken non-blocking, the same pattern as `LinkLoop.lease`. Without it the loop doesn't read.
    - **On start** it ends every `Ledger.orphaned(alive=set())` turn as `lost`, with its ledger tool records as the outcome: `done`/`failed` as recorded, `started` reported `unknown`. The transcript (`read_messages`) only upgrades a `started` tool to `done` when it holds that call's result; it never downgrades one.
    - **Dispatch by kind** goes to handlers in `guest_handlers.py` (Task 7 to Task 9). Unknown kinds are dropped.
    - **Every request is checked against the record first:** a revoked or unknown guest gets `guest.revoked` and nothing else, even for a request answered before.
    - **Then it is dedupe-checked:** `Ledger.reply(guest.id, req)` already answered means the loop sends the same `guest.reply` again and does nothing else.
  - `guest_loop.start(root, home) -> GuestLoop` is a per-process singleton, like `room_links.start`.
  - The send handler (in this task, `guest_handlers.on_send`) works like this:
    - It refuses `slash_refused` (text starts with `/`), `cap_reached` (`usage_today.turns >= cap_per_day`), `not_yours`, and `busy` (a turn of this guest is already running in that chat).
    - `chat: "new"` → `create_chat` in `bot`'s profile, then `add_chat(Chat(..., started_by=guest.id, mode=guest.mode))`.
    - `Ledger.begin` decides: if it says the turn exists, the send answers that turn's state through Task 7's sync path and stops there.
    - Turns run on a worker thread, at most `MAX_CONCURRENT_TURNS = 4` across all guests. The rest queue in order.
    - `author = {"id": guest.id, "name": guest.name, "kind": "guest"}`. The framing line goes first in the message: `f"[{guest.name} is writing.]"`. For a retry, the framing also says what the earlier attempt did (Task 7).
  - The thread is started from `dashboard/api/guests.py` at import, as `linked_rooms._start_room_links` does, only when `"hermes_cli.web_server" in sys.modules`.

- [ ] **Step 1: Write the failing tests** (fake mailbox via the `room_mailbox` test fakes stage 1 uses; fake API server)
  - `test_a_send_streams_and_closes_with_done_parts`
  - `test_a_repeated_send_starts_no_second_turn`: the same `guest.send` delivered twice; the fake API server saw one `chat/stream`; the guest got one close.
  - `test_slash_text_is_refused_without_a_turn`
  - `test_the_daily_cap_refuses_the_next_send`
  - `test_a_cached_reply_is_never_sent_to_another_guest`: guests A and B both send `guest.chats` with `req` "same1"; each gets its own list.
  - `test_a_revoked_guests_repeat_request_gets_revoked`: a request answered, the guest revoked, the same request again → `guest.revoked`, not the cached reply.
  - `test_a_second_process_without_the_lease_reads_nothing`
  - `test_a_tool_run_twice_reports_each_call`: started, completed, started, then a restart → one `done` and one `unknown`.
  - `test_restart_ends_orphans_as_lost_with_their_tools`: a turn whose `book_table` started and never ended comes out `{name: "book_table", state: "unknown"}`; one whose result is in the transcript comes out `done`.
  - `test_turns_past_the_limit_wait_their_turn`: 6 sends; at most 4 streams open at once.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_loop.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement `guest_loop.py` and `guest_handlers.on_send`. Add `/v1/runs/{run_id}/stop` to the contract (notes: "guest lane: Stop").
- [ ] **Step 4:** Run the same command, then the full plugin suite: `python -m pytest --rootdir=tests tests -n auto --dist worksteal -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guest loop: lease, dispatch, dedupe, and turns that stream to the guest"`

---

### Task 7: Recover, Reconnect, Retry

**Files:**
- Modify: `guest_handlers.py` (`on_sync`, `on_send` with `retry_of`)
- Test: `tests/test_guest_recovery.py`

**Interfaces:**
- Consumes: `Ledger.get/batches_after`; the live pump registry the loop keeps (`GuestLoop.live: dict[str, StreamPump]`); `guest_protocol.done_parts`.
- Produces:
  - `on_sync({req, turn, after})`:
    - unknown → `REPLY ok:false code:"unknown"`. The app may then resend its `guest.send` with the same id, which is safe because of the ledger.
    - running or waiting → **Reconnect**. Resend `batches_after(turn, after)` with their own ids (the mailbox dedupes by id), and the live pump carries on. A waiting turn also resends its `guest.prompt`.
    - done → **Recover**. Resend `done_parts` from the ledger's text, starting at `turn.last_n - parts + 1`, so the ids match the first close.
    - failed → resend the `guest.failed`.
    - lost → `guest.failed` with `code: "lost"` and `tools` (each `done`, `failed` or `unknown`).
  - `on_send` with `retry_of`:
    - It is refused `not_ended` unless the old turn is `failed` or `lost`.
    - It is refused `not_yours` unless the old turn is the same guest's, in the same chat.
    - The new turn's framing adds `"[An earlier attempt at this message stopped before it finished.`, then `" It finished: {done}."`, `" It failed: {failed}."` and `" It started these, and whether they went through is unknown: {unknown}. Check whether each happened before doing it again."` for the groups that have tools, then `"]"`. When no tool ran: `"[An earlier attempt at this message stopped before it finished, before running any tools.]"`.
  - Rule: the owner never re-runs a turn by itself. Only a guest's explicit retry starts a new one.

- [ ] **Step 1: Write the failing tests**
  - `test_sync_of_a_running_turn_resends_what_came_after`: after=2, batches 3..5 resent, then the live stream continues.
  - `test_recover_resends_parts`: a done 300 KB turn; sync after=-1 resends the exact same message ids and texts.
  - `test_sync_of_a_lost_turn_lists_its_tools`: `done`, `failed` and `unknown` each come through as recorded.
  - `test_retry_framing_names_unknown_tools_as_unknown`
  - `test_sync_of_an_unknown_turn_says_unknown`
  - `test_retry_of_a_turn_still_running_is_refused`
  - `test_retry_after_a_lost_turn_tells_the_bot_what_ran`: the fake API server's received message starts with the framing and names `book_table`.
  - `test_a_retry_is_its_own_turn_with_retry_of_set`
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_recovery.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guest turns: Recover, Reconnect and Retry from the ledger, never a silent re-run"`

---

### Task 8: Approvals, questions and Stop

**Files:**
- Modify: `guest_handlers.py` (`on_answer`, `on_stop`); `guest_loop.py` (forwards `approval.request` as `guest.prompt`)
- Modify: `__init__.py` (`_pre_approval_request`, `_post_approval_response`)
- Test: `tests/test_guest_approvals.py`

**Interfaces:**
- Consumes: `run_turn(on_event=…)`, `Ledger.waiting/resumed/active_guest_turn`, and `guest_ledger.guest_turn_for_session`.
- Produces:
  - When the stream says `approval.request`, the loop:
    - sets the ledger to `waiting`;
    - sends `guest.prompt {turn, n, prompt: request_id, kind:"approval", text: description, choices: ["once","always","deny"]}`, which takes the next n so the order holds;
    - records the batch so Reconnect resends it.
  - `on_answer`:
    - It checks that the guest owns the turn and that the prompt is the turn's open one (`prompt_closed` otherwise).
    - For an approval, `choice` must be `once`, `always` or `deny` (`bad_choice` otherwise). It posts `POST /v1/runs/{run_id}/approval {choice, request_id}` once, with `always` sent to Hermes as `once`; the ledger's request dedupe makes a repeat answer with the first reply. Then the ledger goes back to `resumed`.
    - `always` also adds the request's `pattern_key` (or, without one, its redacted command) via `Ledger.allow(guest_id, profile, pattern)`. A later `approval.request` in that guest's turn on that bot whose pattern is allowed is answered `once` by the loop at once, with no `guest.prompt`, and a `{"t":"tool","name":"approval","state":"completed"}` stream item says so.
    - `Ledger.allowed(guest_id, profile) -> list[dict]` and `Ledger.disallow(guest_id, profile, pattern)` back the owner's Guests list; revoke and Leave drop them.
  - Questions: Hermes v1.0.4's session stream emits no clarify event (clarify answers go through `/v1/runs/{id}/clarify` on authority runs only). So stage 2 leaves a question to the model: it asks in its reply text, and the guest answers by sending. The prompt kind `"question"` is reserved in the protocol. This is recorded as a gap in the Guest access map entry.
  - `on_stop` calls `stop_run` for the guest's own running turn, and is idempotent by `req`. The turn closes through its stream as `failed` with code `stopped`.
  - In `__init__.py`, when `guest_turn_for_session(home, session_id)` is a guest turn, `_pre_approval_request` sends no owner push, starts no alert call and doesn't add the item to the owner's Needs you list. It still updates live steps. It returns early after `live_steps`. `_post_approval_response` is unchanged apart from skipping `calls.cancel_alerts` for a guest turn.
  - A guest's turn sends the owner no "response ready" push: the `quiet` test in `_post_llm_call` adds `_guest_turn(session_id)` (a ledger read), so the desktop's notification (quiet_turns.py) stays quiet too. The four-guest test on .52 showed each guest reply pushing the owner's devices.

- [ ] **Step 1: Write the failing tests**
  - `test_an_approval_reaches_the_guest_not_the_owner`: drive `_pre_approval_request` with a session the ledger holds as a guest turn; `enqueue` and `calls.alert` are not called. The guest gets `guest.prompt`.
  - `test_always_is_kept_for_that_guest_only`: guest A answers `always`; Hermes got `once`; A's next turn with the same pattern is answered without a prompt; guest B's turn with the same pattern still prompts; the owner's own turn is untouched (no Hermes config write).
  - `test_an_unknown_choice_is_refused`: `choice: "session"` → `bad_choice`, no POST.
  - `test_a_repeated_approval_answer_posts_once`
  - `test_another_guest_cannot_answer`: a different guest's answer → `not_yours`.
  - `test_stop_closes_the_turn_as_stopped`
  - `test_the_owners_own_approvals_still_push`: a non-guest session is unchanged (`enqueue` called).
  - `test_a_guest_reply_sends_the_owner_no_push`: `_post_llm_call` for a guest turn enqueues no `response.ready`; the owner's own turn in the same Shared chat still does.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_approvals.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement. Add `/v1/runs/{run_id}/approval` to the contract notes ("guest lane: approvals").
- [ ] **Step 4:** Run the same command, then `tests/test_plugin_hooks*.py`. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guest approvals go to the guest who started the turn; Stop"`

---

### Task 9: The guest-turn sandbox (owner-tool block, Private filters, memory guard)

**Files:**
- Create: `guest_rules.py`
- Modify: `__init__.py` (`_pre_tool_call`, the `transform_tool_result` search filter, the memory/skill guard)
- Test: `tests/test_guest_rules.py`

**Interfaces:**
- Consumes: `guest_turn_for_session`, `Ledger.chat`, `private_chat_ids`, `room_rules.LEARNING_BLOCK`, and the pattern of `room_rules.filter_search`.
- Produces:
  - `GUEST_CONDUIT_TOOLS: frozenset[str]` is the Conduit tools a guest turn may run. Stage 2 names only `show_tool` and `chat_done_tool`'s tools (cards and the reply's own marks); later stages add theirs. Every other tool `__init__.register` adds (`call_tool`, `settings_tool`, `phone_tool`, `location_tool`, `health_tool`, `room_tool`, `work_tool`, `pulse_tools`, `notify_tool`, `inbox_tool`, `page_tool`, `present_tool`, `pc_control_tool`, `maps_tool`, `feed_tool`, `directory_tool`, `studio_tool`, `event_routes_tool`, `link_ask_tool`, `pet_say_tool` and the rest) is blocked.
  - `conduit_tool_names() -> frozenset[str]`: every tool name the plugin registers, collected at `register` time, so the block covers new tools without a list to keep.
  - `tool_block(tool_name, turn) -> Optional[str]` returns the block message `"{tool} isn't available to guests."` for a Conduit tool not on the allowlist, and None for Hermes' own tools.
  - `filter_search(result, home, turn) -> Optional[str]`:
    - In a Private guest turn, past-chat search results keep only sessions in `chats_of(turn.guest_id)`.
    - In any other turn (the owner's, a Shared guest's), results drop every `private_chat_ids()` session.
  - `learning_block(tool_name, turn) -> Optional[str]` blocks the memory and skill writes in a Private guest turn (the same tool set and wording as `room_rules.LEARNING_BLOCK`).
  - In `__init__.py`, `_pre_tool_call` checks `guest_rules.tool_block` and then `learning_block` right after `_room_tool_block`. Both fail closed: an error reading the ledger in a session that has one blocks Conduit tools.

- [ ] **Step 1: Write the failing tests**
  - `test_a_guest_turn_cannot_call_the_owner_or_read_their_phone`: one tool each from `call_tool`, `phone_tool`, `location_tool` and `settings_tool` (by the names they register) is blocked.
  - `test_every_registered_conduit_tool_is_blocked_unless_allowed`: iterate `conduit_tool_names()`, assert blocked for all but `GUEST_CONDUIT_TOOLS`.
  - `test_hermes_tools_follow_the_bot`: `terminal`, `web_search` → None.
  - `test_private_search_sees_only_the_guests_chats`
  - `test_the_owners_search_never_sees_a_private_guests_chat`
  - `test_a_private_turn_writes_no_memory`; `test_a_shared_turn_writes_memory`
  - `test_a_ledger_read_error_blocks_conduit_tools`
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_rules.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the same command, then the full plugin suite. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guest turns: Conduit tools on an allowlist, Private search and memory kept apart"`

---

### Task 10: Join, Leave, Revoke

**Files:**
- Modify: `guest_handlers.py` (`on_join`, `on_leave`, `revoke`), `guest_lane.py` (the invite sender)
- Test: `tests/test_guest_join.py`

**Interfaces:**
- Consumes: `GuestRecords.invite/take_invite/add_device/revoke/forget`, `GuestLane.admit/forget`, `Ledger.forget_guest`, `stop_run`.
- Produces:
  - `invite_link(root, name, mode, bots, *, guest_id=None) -> dict` returns `{url, invite: {id, name, bots, mode, expires_at}}`.
    - The URL is `conduit://guest#` plus base64url JSON `{v:1, owner, mailbox, inbox, sign, seal, invite, token, secret, exp, bots:[{id,name}]}`. `owner` is the dashboard's owner name, the same field `Links.invite` uses.
    - It puts a one-time sender `gi-{invite_id}` with a fresh `token` (`room_mailbox.new_token()`) on the lane's inbox, so the guest can leave the join envelope; the invite carries that token, as `Links.invite` does. The URL carries `secret` to the guest's device; the join repeats it sealed, and `take_invite` checks it against the stored hash. Ids use dashes (`room_mailbox.SENDER_ID`, `room_envelope.LINK_ID` refuse dots), and the invite id is base64url short enough for the 48-character link id.
  - `on_join`:
    - It is accepted only from sender `gi-{invite}`.
    - It runs `take_invite`, builds the `GuestPeer` from the envelope, then `admit` and `add_device`.
    - It deletes the `gi-` sender and sends `guest.welcome`.
    - A repeat join with the same `req` answers the same welcome (ledger dedupe).
  - `on_leave`: the same cleanup as `revoke`, started by the guest.
  - `revoke(root, guest_id, *, delete_chats: bool = False) -> None`:
    1. Mark the guest revoked.
    2. `stop_run` every running turn of theirs.
    3. Send `guest.revoked` to each device, best effort.
    4. `GuestLane.forget` each device.
    5. `Ledger.forget_guest(chats=delete_chats)`; with `delete_chats` it also runs `delete_chat` for each Private chat.
    6. `GuestRecords.forget`.
    The steps run in that order, so a crash midway leaves a guest who is revoked and can't send.
  - `remove_device(root, guest_id, device_id)` sends that device `guest.revoked` and forgets it only.

- [ ] **Step 1: Write the failing tests**
  - `test_a_guest_joins_and_lists_their_bots`: the guest sends the join with the invite's `token` against the mailbox's real sender check (the `mailbox/` server, as `tests/test_room_links.py`'s mailbox tests run it), not a fake handler.
  - `test_an_invite_cannot_join_twice`: the second join gets `REPLY ok:false code:"invite_used"`.
  - `test_a_join_from_another_sender_is_dropped`
  - `test_revoke_stops_a_running_turn_and_refuses_after`: a turn running; `revoke`; the fake API server saw `/stop`; a later `guest.send` from that device was refused at the mailbox (sender gone), and an envelope read before the delete gets `guest.revoked`.
  - `test_revoke_keeps_private_chats_unless_asked`
  - `test_leave_is_revoke_from_the_guest`
  - `test_removing_one_device_keeps_the_other`
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_join.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guests join with a one-time invite; Leave and Revoke end every device at once"`

---

### Task 11: Owner routes and CLI

**Files:**
- Create: `dashboard/api/guests.py`; add it to `MODULES` in `dashboard/api/__init__.py` and to `dashboard/plugin_api.py`'s list
- Modify: `cli.py` (`guests list|revoke`; `probe` stays hidden), `README.md` (a Guests section, for owners)
- Create: `changes/guest-access.md`
- Test: `tests/test_api_guests.py`, `tests/test_cli_guests.py`

**Interfaces:**
- Consumes: Task 3 and Task 10.
- Produces (every route on `core.router`, behind `core._note_conduit_request`):
  - `POST /guests/invites {name, mode, bots, guest_id?}` returns `invite_link`'s answer. Bots it names that are not profiles answer `400 unknown_bot`.
  - `GET /guests` returns `{guests: [{id, name, mode, bots, cap_per_day, devices:[{id,name,last_seen}], usage:{today, month}, allowed:[{bot, pattern, at}], revoked}], private_sessions: [id]}`. `DELETE /guests/{id}/allowed?bot=&pattern=` clears one. The owner's apps hide `private_sessions` from their chat lists.
  - `PATCH /guests/{id} {name?, mode?, bots?, cap_per_day?}`.
  - `DELETE /guests/{id}?delete_chats=0|1` calls `revoke`. `DELETE /guests/{id}/devices/{device}` calls `remove_device`.
  - `GET /guests/chat-authors?ids=a,b` returns `{id: {guest, name}}` for Shared chats a guest started, so the owner's app can mark "started by Mei".
  - CLI `hermes conduit-push guests list [--json]` and `hermes conduit-push guests revoke <id|name> [--delete-chats]`.
  - The `changes/guest-access.md` note, under "New and improved", says: "Share a bot with family or friends who don't have Hermes. They join by scanning a code in Conduit, and you can revoke them at any time (Conduit app update needed)."
  - The module imports `guest_loop` and starts it (Task 6).

- [ ] **Step 1: Write the failing tests**
  - `test_invite_route_returns_a_guest_url`
  - `test_list_shows_usage_and_private_sessions`
  - `test_revoke_route_revokes`
  - `test_cli_list_and_revoke_by_name`
  - `tests/test_api_layout.py` passes with the new module.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_api_guests.py tests/test_cli_guests.py tests/test_api_layout.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement. Run `python3 upstream/contract.py write`.
- [ ] **Step 4:** Run the full plugin suite, `python -m pytest --rootdir=upstream upstream/test_install_scan.py`, and `(cd mailbox && npm test)`. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "Guests: owner routes, CLI list and revoke, README and change note"`

---

### Task 12: Measure on .52 (after release)

This task is not code. It runs over Remote Control on Asuka, as stage 1's Task 6 did, once release.yml cuts the version.

- [ ] Update the plugin on .52 to the released version, and note the rollback sha.
- [ ] Extend the probe or run a scripted guest that does the following, with rei idle (Hindsight not running):
  - join with an invite;
  - Private: new chat, 3 turns;
  - Shared: read an owner chat page;
  - kill the guest's reader mid-stream and sync (Reconnect);
  - sync a done turn (Recover);
  - restart the gateway mid-turn and sync (lost, with tools, a started one shown unknown);
  - four guests streaming long replies at once, each to its own inbox, with no `rate_limited` and each guest's send rate under 600 a minute (the mailbox counts `send:{inbox}:{sender}`, so guests don't share one allowance; this checks it). The Asuka RC is running a first pass of this now with a temporary harness;
  - revoke.
- [ ] Write the result to `C:\dev\Hermes Conduit\guest-stage-2-2026-12-xx.md` and to the design doc's Risks section.
- [ ] Clean up: Revoke the test guest with delete_chats.
- [ ] Watch the host's DNS during the four-guest run (it must keep answering), now that Task 1 reuses connections.

---

## Siblings: the app and desktop plans (outline)

These are written as their own plans once Task 2 has merged, so they build on the real protocol. Stage 2 ships when all three are merged.

**iPhone/iPad, owner side** (`docs/superpowers/plans/…-guest-access-stage-2-app.md` in hermes-conduit):
- Share with a guest on Bots Home, Edit Bot and the bot's ⋯ menu. It has a name field and the Shared/Private choice, worded per the doc: Shared includes every past chat with the bot, and the owner can still read everything. It lists the bot's riskier toolsets that are on. It then shows the QR code and Copy invite.
- Settings > Multiplayer > Guests lists each guest's devices, bots, mode, last seen, usage and cap. It has Invite another device, Remove device and Revoke (with "also delete their private chats").
- The bot's page lists its guests.
- Shared chats show "started by Mei".
- The chat list hides `private_sessions`.
- Settings search, Settings captions and 13-language strings.
- The feature map's Guest access entry is updated, with Desktop lines.

**iPhone/iPad, guest side:**
- Join as guest on the first screen.
- Scanning shows "Eric is sharing Furina with you", the disclosure that the owner can read anything sent, and Join.
- The guest home shows bot avatars, the chat list, and the gear (appearance, notifications, Leave).
- Chats:
  - text only in stage 2;
  - streaming placed by n, with a gap held open;
  - done parts replace the streamed text;
  - "Checking on this reply…" and Check again;
  - Retry only for failed or lost, with "Try again anyway?" listing the tools, unknown ones said as unknown ("We don't know if it went through").
- The approval card answers Allow once, Always allow or Deny; the owner's Guests list shows each guest's always-allowed actions with Clear.
- The composer is the text field and Send/Stop.
- "Eric stopped sharing Furina" returns to the first screen and wipes the owner's data.
- Keychain identity; more than one owner, each in its own group.
- The App Review note gets a standing guest invite to the review host.

**Desktop** (`hermes-conduit-desktop`): the same two sides, standalone. Desktop pastes the invite instead of scanning, and keeps keys in the OS secret store.

**Mailbox:** no change. Stage 1 sent at most 39 lane messages a minute, and the proxy limit is gone for rooms.milim.dev. Registrations stay 10 an hour per network: each guest device registers one inbox, so a household joining four devices fits.

## Builder's calls made in this plan (change any)

- The questions gap: Hermes' session stream has no clarify event on v1.0.4, so a question is asked in the reply text until it does (Task 8).
- Always allow is the plugin's per-guest, per-bot list, not Hermes' allowlist (Hermes' `always` and `session` would widen the owner's and every guest's turns). Eric asked for always (2026-12-18).
- `MAX_CONCURRENT_TURNS = 4` across guests, `MAX_GUESTS = 50`, `MAX_INVITES = 10`, ledger kept 30 days, request dedupe kept 7 days.
- A bot on a local model answers one request at a time, so a guest's first words can take 10-18 s while another guest or the owner is being answered (four-guest test, `rei`). Stage 2 adds no queue status to the protocol: the guest app shows "Rei is taking a moment…" after 4 s with no first words (it can't know whether someone else is ahead). The Share screen notes this for a bot on a local model.
- The stage 2 guest refreshes an open Shared chat when it opens, and every 30 s while it stays on screen, to see turns the owner or another guest ran. Live streaming of other people's turns waits for a later stage.
- Owner-side hiding of Private chats is done by the apps, from `private_sessions`. Hermes' own session list is unchanged (no core change).
