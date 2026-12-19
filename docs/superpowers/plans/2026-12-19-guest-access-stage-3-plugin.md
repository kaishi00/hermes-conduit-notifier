# Guest access, stage 3: everything a chat has (plugin) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A guest can send pictures, files and voice messages to a shared bot. They see the bot's pictures, files and cards in its replies and in past chats, and see each bot's real picture. Their phone or computer gets a notification when a reply, an approval or a question waits for them.

**Architecture:** Stage 2's lane carries new request kinds.
- **Uploads:** the guest pushes a file to the owner as `guest.upload` chunks. The owner assembles each file under `<hermes home>/conduit/guest-files/<folder>/<name>` (outside the guest ledger root, so the bot's file tools can read it), checks it against its digest, and records who uploaded it in the turn ledger. `guest.send` names uploaded files. Pictures reach the model as image parts. Other files reach it as `@file:` references, the way room files do. A voice message carries its words, or the owner transcribes it.
- **Downloads:** files the guest is shown (attachments in pages and in a turn's close, and bot pictures) are *offers*. An offer is an opaque id the ledger maps to a path for that guest. The guest fetches one with `guest.file`, which the owner answers with `guest.chunk` envelopes.
- **Cards:** `conduit_show`'s tool results ride on the assistant message they belong to.
- **Notifications:** the guest's device registers with the push relay itself and hands the owner a pairing code and an end-to-end key over the lane. The owner claims the code and keeps that pairing in the guest's device record, apart from the owner's own pairings, and pushes only that guest's turns to it.

**Tech Stack:** The Python 3.11 plugin, stdlib only. It reuses `room_files_link`'s chunk and folder rules, `client._post_outgoing`, `client.build_outgoing`, `events.push_event` and `e2e.seal_event`. It targets Hermes' API server (v1.0.4, 3158e07), which takes multimodal `message` content on `POST /api/sessions/{id}/chat/stream`.

**Spec:** Claude Doc "Guest access to shared bots", https://claude.ai/artifact/Dd6L8Hhb9eLtvv5okLNVAR (rev 35). This plan implements Stage 3, "Everything a chat has: pictures, files, voice messages, cards, notifications". It also carries stage 2's builder's call that bot pictures wait for a fetch path. It argues from these sections:
- What the owner and guest see and do: "In: chats … (text, pictures, files, voice messages) … cards the bot draws, notifications for replies".
- The guest protocol: "send (text, voice message, files up to the rooms' 16 MB) … register for notifications".
- Notifications.
- Decisions: "Bots show their configured avatars everywhere".

Stage 2's plugin plan is `docs/superpowers/plans/2026-12-18-guest-access-stage-2-plugin.md`.

**Siblings:**
- The iPhone/iPad app and the desktop get their own stage 3 plans once Task 1 fixes the protocol (outline at the end).
- The relay needs no change: a guest pairing is an ordinary pairing whose credential only the guest lane holds, and the `guest` marker is sealed.
- The mailbox needs no change: chunks are ordinary envelopes under its 262,144-byte cap.

## Global Constraints

- No Hermes core change, no relay change, no mailbox change.
- Every envelope is sealed with `room_envelope.seal`, at most `room_envelope.MAX_BYTES` (262,144) bytes. A reply body stays within `guest_protocol.DONE_PART_BYTES` (150,000).
- Raw bytes per chunk: `CHUNK_BYTES = 96 * 1024` (as `room_files_link.CHUNK_BYTES`). Largest file: `MAX_FILE_BYTES = 16 * 1024 * 1024` (the rooms' 16 MB, design doc).
- File and folder names follow `room_files_link`: folder `YYYYMMDD-<32 hex>`, names checked by `room_files_link._name_ok` rules (no separators, controls, quotes or bidi marks).
- A guest reaches only files offered to them. An offer id unknown to that guest, or whose file changed (size or mtime) since it was offered, is refused `not_yours` or `gone` with nothing read.
- An offer never names a file under the guest ledger root (`guest_ledger.ledger_root`). It never names another guest's upload unless the chat it appears in is visible to this guest (Shared). It never names a path Hermes' `gateway.platforms.base.validate_media_delivery_path` refuses.
- Pictures go to the model as `image_url` data-URL parts only for `.jpg .jpeg .png .webp .gif` files of at most `IMAGE_PART_BYTES = 5 * 1024 * 1024`. Any other file, or a bigger picture, goes as an `@file:` reference line ahead of the words, as rooms do.
- Uploads: at most `MAX_FILES_PER_SEND = 10` files on one send. A guest may hold at most `GUEST_INCOMING_BYTES = 64 * 1024 * 1024` of unfinished uploads and upload at most `GUEST_DAY_BYTES = 256 * 1024 * 1024` a day. Unfinished uploads are swept after `INCOMING_TTL_S = 24 * 3600`.
- A guest pairing's relay URL passes `relay_urls.check_claim_base`. A pairing's e2e key is `{kid: 32 lowercase hex, secret: 32 bytes base64url}` (as `POST /e2e`). A guest push is always sealed. A device without an e2e key gets no pushes.
- Guest pushes go only to the device records of the guest whose turn it is. They never go to the owner's pairings. The owner's pushes never go to a guest pairing.
- Revoke, Leave and Remove device drop the device's pairing on the relay (`DELETE /v1/gateways/current` with that credential), best effort, and forget it locally whether or not the relay answers.
- Never log tokens, keys, secrets, file names, paths or message text. Log codes, sizes and timings.
- No plugin version bump. Add `changes/guest-access-files.md` in the last task: a New and improved line for owners and a Security line about what guests can fetch.
- After adding a Hermes import, run `python3 upstream/contract.py write`, commit it, and say what it feeds in `notes` ("guest lane: …").
- Branch `claude/project-thread-g52zra`, restarted from main. No Co-Authored-By or AI attribution lines in commits.
- The "Guest access" feature map entry (hermes-conduit `docs/FEATURE_MAP.md`) is updated by the app plan's PR. This plan's PR names it in Siblings and has a Desktop section.

## Review Focus

1. **An offered file changes or vanishes before the guest fetches it** (the bot overwrote `chart.png`, or Hermes cleaned its cache). The fetch answers `gone`. It never streams a different file under an old offer's digest. Test in Task 3 (`test_a_changed_offer_answers_gone`).
2. **A reply names a file outside what a guest should see**: a key file in the owner's home folder, a path into `conduit-guests/`, or another Private guest's upload. No offer is made: the page shows the file's name as text and no id. Test in Task 3 (`test_unsafe_references_get_no_offer`).
3. **An upload interrupted halfway, then sent again after the guest app relaunched.** The chunks already held count. `guest.attach` answers `missing` with the chunk numbers still owed, and a repeated chunk is a no-op. A send naming an unfinished upload is refused `upload_incomplete` and runs no turn. Test in Task 2 (`test_a_resumed_upload_completes_without_resending_held_chunks`) and Task 4 (`test_a_send_naming_an_unfinished_upload_runs_nothing`).
4. **A guest pairing on the relay is gone** (the guest reinstalled, or the relay forgot the device): `/v1/events` answers 401. The device's `push` is forgotten and the turn's close still goes over the lane. A push failure never fails a turn. Test in Task 6 (`test_a_refused_guest_push_forgets_the_pairing`).
5. **A Private guest's Shared-chat offer leaks to another guest**: guest B asks for guest A's offer id. Refused `not_yours`, since offers are per guest. Test in Task 3 (`test_offers_are_per_guest`).

---

### Task 1: Protocol v3 bodies and vectors

**Files:**
- Modify: `guest_protocol.py`
- Modify: `scripts/guest_vectors.py`, `tests/fixtures/guest_vectors.json`
- Modify: `dashboard/api/capabilities.py` (add `"guest-files"` beside `"guests"`)
- Test: `tests/test_guest_protocol.py`

**Interfaces:**
- Produces:
  - Kind constants `UPLOAD = "guest.upload"`, `ATTACH = "guest.attach"`, `FILE = "guest.file"`, `CHUNK = "guest.chunk"`, `PUSH = "guest.push"`. Add UPLOAD, ATTACH, FILE and PUSH to `KINDS_FROM_GUEST`. CHUNK is owner to guest.
  - `CHUNK_BYTES`, `MAX_FILE_BYTES`, `MAX_FILES_PER_SEND`, `FILE_WINDOW = 16` (most chunks one `guest.file` answers).
  - `upload_id(value) -> str` checks the folder shape `^\d{8}-[0-9a-f]{32}\Z`.
  - `parse_request` learns the new kinds:
    - `guest.upload`: `{req, upload, name, size, sha256, i, of, data}`. `data` is base64 of at most CHUNK_BYTES. `of == ceil(size / CHUNK_BYTES)` and `0 <= i < of`.
    - `guest.attach`: `{req, upload}`.
    - `guest.file`: `{req, file, from}`, where `file` is `^f\.[0-9a-f]{32}\Z` and `from >= 0`.
    - `guest.push`: `{req, relay_url, code, installation_id, e2e: {kid, secret}}`.
  - `send_body(turn_id, chat_id, text, files=(), voice=None)` and `parse_send`. `files` is a list of `{upload, name}`, at most MAX_FILES_PER_SEND. `voice` is `{upload, name, words?}`. Text may be empty when files or voice are present, never otherwise. `GuestSend` gains `files: tuple[tuple[str, str], ...]` and `voice: Optional[tuple[str, str, Optional[str]]]`.
  - `file_entry(offer, name, size, mime, kind) -> dict`, where `kind` is one of `image audio video file`, and `cards_entry(value) -> Optional[dict]`. A message dict may carry `files: [file_entry…]` and `cards: cards_entry`. `done_body(turn_id, n, text, usage, files=(), cards=None)`. The fields go on the last part only.
  - `chunk_body(req, i, data: bytes) -> dict` with envelope id `chunk_id(req, i) = f"c.{req}.{i}"`.
  - `bot_body(..., avatar)`: avatar is now `{file, revision}` or absent.

- [ ] **Step 1: Write the failing tests.**
  - `test_upload_chunk_round_trips`: of 2 for a 100,000-byte size.
  - `test_upload_refuses_a_chunk_past_of`: `i == of` raises EnvelopeError.
  - `test_send_with_files_and_no_text`.
  - `test_send_refuses_eleven_files`.
  - `test_send_refuses_empty_text_without_files`.
  - `test_file_request_needs_an_offer_id`: `"f.abc"` refused.
  - `test_push_request_checks_the_key`: a kid of 31 hex is refused, and so is a secret of 31 bytes.
  - `test_done_carries_files_and_cards_on_its_last_part_only`: a 400 KB text gives 3 parts, and only the last has `files`.
  - `test_chunk_id_is_c_dot_req_dot_i`.
  - `test_bot_avatar_is_an_offer_and_revision`.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_protocol.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement the bodies in `guest_protocol.py`. Mirror `room_files_link._chunk_from` for base64 and size checks. The module docstring gets a "Files, cards and notifications (stage 3)" paragraph.
- [ ] **Step 4:** Extend `scripts/guest_vectors.py` with one vector each for:
  - an upload chunk
  - an attach
  - a file request and its reply plus 2 chunks
  - a send with 1 file and a voice message
  - a done whose last part carries `files` and `cards`
  - a push request

  Use the test-only `_ephemeral` and `_nonce` seam, as stage 2 did. Regenerate the fixture: `python3 scripts/guest_vectors.py write`.
- [ ] **Step 5:** Run `python -m pytest --rootdir=tests tests/test_guest_protocol.py tests/test_guest_vectors.py -q`. Expected: PASS.
- [ ] **Step 6:** Commit "Guest access: protocol v3 bodies for files, cards and notifications".

### Task 2: Uploads (`guest_files.py`, owner side)

**Files:**
- Create: `guest_files.py`
- Modify: `guest_ledger.py`: table `uploads (folder TEXT PRIMARY KEY, guest TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, at INTEGER NOT NULL)`, plus `day_bytes(guest, day) -> int`
- Modify: `guest_handlers.py`: `on_upload` and `on_attach`, wired in `guest_loop`'s kind table
- Test: `tests/test_guest_files.py`

**Interfaces:**
- Consumes: Task 1's parsed `guest.upload` and `guest.attach`. Folder and name rules and `disk_lock` come from `room_files_link`.
- Produces:
  - `GuestFiles(root)` with:
    - `take_chunk(guest_id, chunk: dict) -> None`
    - `status(guest_id, upload) -> dict`, which returns `{"stored": True, "size", "name"}` or `{"missing": [i…]}`
    - `stored_path(guest_id, upload, name) -> Path`. It raises `GuestFileError("not_yours" | "upload_incomplete")`.
  - `files_root(home) = <hermes home>/conduit/guest-files`.
  - Incoming chunks wait in `<ledger root>/incoming/<guest>/<upload>/<i>`.

- [ ] **Step 1: Write the failing tests.**
  - `test_a_whole_upload_is_stored_under_guest_files`: a 200,000-byte file in 3 chunks. Attach then answers `stored`, the bytes match, the file mode is 0600, and the ledger row names the guest.
  - `test_a_resumed_upload_completes_without_resending_held_chunks`: chunks 0 and 2 arrive, attach gives `missing [1]`, chunk 1 arrives, and attach gives `stored`.
  - `test_a_repeated_chunk_is_a_no_op`.
  - `test_a_digest_mismatch_discards_the_upload`: attach answers code `bad_upload` and the incoming folder is gone.
  - `test_another_guests_upload_is_not_yours`.
  - `test_the_day_budget_refuses_past_256_mb`: use a patched `GUEST_DAY_BYTES = 300_000`. The code is `upload_budget`.
  - `test_unfinished_uploads_are_swept_after_a_day`.
  - `test_an_unsafe_name_is_refused`: `"../x"` and `"a\u202eb"`.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_files.py -q`. Expected: FAIL (no module).
- [ ] **Step 3:** Implement `guest_files.py`.
  - A file whose `size` exceeds MAX_FILE_BYTES is refused `too_large` on its first chunk.
  - Unfinished bytes count against GUEST_INCOMING_BYTES.
  - Assembly writes to a temp file in the target folder and renames it.
  - The `uploads` row is written before the reply, under the ledger's lock.
  - `on_upload` answers nothing on success (no reply envelope per chunk). A refused chunk answers its `v.{req}` refusal.
  - `on_attach` answers `status`.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit "Guest access: guests upload files to the owner in chunks".

### Task 3: Offers and downloads

**Files:**
- Modify: `guest_files.py`: offers and chunk reads
- Modify: `guest_ledger.py`: table `offers (id TEXT PRIMARY KEY, guest TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL, at INTEGER NOT NULL, UNIQUE(guest, path))`
- Modify: `guest_handlers.py`: `on_file`
- Test: `tests/test_guest_offers.py`

**Interfaces:**
- Consumes: `uploads` (Task 2) and `guest_chats.can_see`.
- Produces:
  - `offer(guest, path, *, chat: Optional[guest_ledger.Chat], ledger) -> Optional[dict]`. It returns a `file_entry` or None. The same guest and path give the same id while size and mtime hold, and a new id once they change.
  - `read_window(guest_id, offer_id, start: int) -> tuple[dict, list[bytes]]`. The dict is `{file, name, size, mime, sha256, of, from}`; the list holds at most FILE_WINDOW chunks.
  - `kind_of(name) -> str`: image for jpg jpeg png webp gif heic, audio for m4a mp3 wav ogg opus aac, video for mp4 mov m4v webm, otherwise file.

- [ ] **Step 1: Write the failing tests.**
  - `test_a_safe_reply_file_gets_an_offer_and_reads_back`: a 300,000-byte png in tmp under a profile's `cache/images`. The window from 0 holds 4 chunks whose bytes join to the file and whose sha256 matches.
  - `test_a_changed_offer_answers_gone`: rewrite the file and the window raises `gone`.
  - `test_unsafe_references_get_no_offer`: three cases, the ledger root, a host file outside every allowed folder (refused by a patched `validate_media_delivery_path`) and a path over 16 MB.
  - `test_offers_are_per_guest`.
  - `test_another_private_guests_upload_gets_no_offer`.
  - `test_a_shared_chats_upload_is_offered_to_its_shared_guests`.
  - `test_a_window_past_the_end_is_empty`.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_offers.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement the module code.
  - Resolve with `os.path.realpath` before every check. Accept only a regular file.
  - Import `validate_media_delivery_path` from `gateway.platforms.base`. If the import fails, offer only files under the profile's own folder and `guest-files`.
  - Compute the sha256 on the first window and cache it on the offer row (add a `sha256` column, nullable).
  - `on_file` sends the reply `v.{req}` first, then the chunks as `guest.chunk` envelopes with ids `c.{req}.{i}`. A repeated request sends the same ids, which the mailbox dedupes.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit "Guest access: guests fetch the files they are shown, by offer".

### Task 4: Files and voice messages into a turn

**Files:**
- Modify: `guest_handlers.py` (`on_send`), `guest_turns.py` (`start_turn` takes `message: str | list[dict]`)
- Create: `guest_voice.py`: `words_for(path) -> Optional[str]`
- Test: `tests/test_guest_send_files.py`

**Interfaces:**
- Consumes: Task 2's `stored_path` and Task 1's `GuestSend.files` and `voice`.
- Produces: `turn_message(framed_text, files: list[Path], voice: Optional[tuple[Path, str]]) -> str | list[dict]`. The result is a plain string when no picture part is needed. Otherwise it is `[{"type": "text", "text": …}, {"type": "image_url", "image_url": {"url": "data:image/…;base64,…"}}…]`.

- [ ] **Step 1: Write the failing tests.**
  - `test_a_picture_goes_as_an_image_part`: one 10 KB png. The posted body's `message` is a list whose second part is an image_url data URL. Use the stream server fake from stage 2's turn tests.
  - `test_a_pdf_goes_as_a_file_reference_line`. The text starts with ``@file:`/…/guest-files/<folder>/report.pdf` `` and then the framed words.
  - `test_a_big_picture_goes_as_a_file_reference`: 6 MB.
  - `test_a_voice_message_sends_its_words`. The text is ``(Voice message) <words>`` plus the audio's `@file:` line.
  - `test_a_voice_message_without_words_is_transcribed`. Patch `guest_voice.words_for` to return "hello".
  - `test_a_voice_message_that_cant_be_transcribed_still_goes`. The text is `(Voice message, no words could be made out)` plus the `@file:` line.
  - `test_a_send_naming_an_unfinished_upload_runs_nothing`: code `upload_incomplete`, no ledger turn.
  - `test_a_send_naming_another_guests_upload_is_not_yours`.
  - `test_a_resend_of_the_same_turn_reads_no_files_again`: duplicate protection still wins first.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_send_files.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement.
  - Files are resolved and checked before the ledger's `begin`. A refusal starts nothing.
  - `guest_voice.words_for` tries `speech.transcription.transcriber.transcribe_audio`, then `tools.transcription_tools.transcribe_audio`, both late-imported. It returns the transcript on `success` and None otherwise, never raising.
  - Run `python3 upstream/contract.py write` for the new imports, with notes "guest lane: voice message words when the guest's device sent none" and "guest lane: which reply files a guest may fetch".
- [ ] **Step 4:** Run the same command plus `tests/test_guest_turns.py tests/test_guest_handlers.py`. Expected: PASS.
- [ ] **Step 5:** Commit "Guest access: pictures, files and voice messages go into a guest's turn".

### Task 5: Files and cards out (pages, closes, bot pictures)

**Files:**
- Modify: `guest_turns.py` (`read_messages`, `_message`, and the close's text from `run.completed` messages), `guest_chats.py` (`page_for` adds offers), `guest_handlers.py` (`bot_list` adds avatars; close bodies carry files and cards)
- Test: `tests/test_guest_media_out.py`

**Interfaces:**
- Consumes: Task 3's `offer` and `kind_of`, Task 1's `done_body(files, cards)`, and `card_schema`'s normalizers.
- Produces:
  - `references_in(text) -> list[str]` covers `MEDIA:<path>`, `@file:` (all of `room_files_link._REFERENCE`'s quotings) and `@image:` lines.
  - `shown_text(text) -> str` is the text with reference lines and `![…](data:…)` images removed, and the "Mei is writing" framing stripped as stage 2 does.
  - A page message gains `files` (offers for its references) and `cards` (its turn's `conduit_show` results).
  - `CARD_BYTES = 64 * 1024`: a message's cards past this encoded size go as `{"markdown": …}` only.

- [ ] **Step 1: Write the failing tests.**
  - `test_a_reply_with_a_media_tag_pages_with_an_offer`. The shown text has no `MEDIA:`.
  - `test_a_guest_upload_in_a_user_message_pages_with_an_offer_and_its_words`.
  - `test_conduit_show_results_ride_on_the_assistant_message`: a tool row whose content is the tool's JSON answer with `cards`, followed by the assistant row. The page message has `cards.cards[0].kind`.
  - `test_cards_past_64_kb_go_as_markdown`.
  - `test_the_close_text_keeps_media_tags_and_offers_them`. `assistant.completed` content holds a data-URL image and `run.completed` messages hold the raw `MEDIA:/…png`. The done text has neither, and the done has one file offer.
  - `test_bots_carry_their_picture_offer_and_revision`: a profile with `assets/avatar.png`. The revision is `bot_pictures.picture_revision`'s.
  - `test_a_bot_without_a_picture_has_no_avatar`.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_media_out.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement.
  - `read_messages` keeps tool rows only to pair `conduit_show` results with the next assistant row in the same turn. It never sends a tool's arguments or another tool's result (stage 2's rule stands).
  - Read the picture revision from `dashboard/api/bot_pictures.picture_revision` through a small shared helper moved to `guest_files.picture_revision(home)`. Keep `bot_pictures` importing it, so there is one rule.
  - `_fitted` still applies. A message's `files` and `cards` count toward its size, and cards are cut to markdown before text is cut.
- [ ] **Step 4:** Run the same command plus `tests/test_guest_chats.py tests/test_guest_turns.py tests/test_bot_pictures*.py`. Expected: PASS.
- [ ] **Step 5:** Commit "Guest access: guests see the bot's files, cards and pictures".

### Task 6: Notifications

**Files:**
- Modify: `guest_records.py`: `Device.push: Optional[dict]` (`{installation_id, gateway_id, credential, relay_url, e2e: {kid, secret}}`), saved in guests.json; `set_push(guest_id, device_id, push)` and `drop_push(...)`
- Create: `guest_push.py`: `claim(request) -> dict`, `send(root, guest, kind, *, chat, title, body, bot) -> None`, `forget(device) -> None`
- Modify: `guest_handlers.py` (`on_push`; closes and prompts call `guest_push.send`; revoke, leave and remove_device call `forget`), `e2e.py` (`INNER_FIELDS` adds `"guest"`)
- Test: `tests/test_guest_push.py`

**Interfaces:**
- Consumes: `client.claim_pairing`'s relay call, `client._post_outgoing`, `client.build_outgoing`, `events.push_event`.
- Produces:
  - A guest push is an ordinary event: `response.ready`, `turn.failed`, `approval.needed` or `input.needed`, with `session_id` = the chat id, `profile_name` = the bot's name, and `guest` = the owner's guest inbox, so the app routes the tap into the guest app.
  - `claim` saves no state file. It returns the device's `push` dict, and the handler stores it with `set_push`.

- [ ] **Step 1: Write the failing tests.** Use a fake relay that captures posts.
  - `test_a_push_request_claims_and_keeps_the_pairing_on_the_device`. Nothing is written to `pairing.json`, and the reply is `{"push": true}`.
  - `test_a_guest_turns_close_pushes_only_that_guests_devices`: two guests with push, one turn, one post, sealed (`e2e` present, no plain `body`).
  - `test_an_owner_reply_never_reaches_a_guest_pairing`: the owner's `push_event` path posts nothing to the guest credential.
  - `test_a_device_without_an_e2e_key_gets_no_push`.
  - `test_a_refused_guest_push_forgets_the_pairing`: 401, `push` is None afterwards, and the turn still closed over the lane.
  - `test_revoke_drops_every_device_pairing_on_the_relay`: DELETE `/v1/gateways/current` with each credential, then `push` is gone even when the DELETE fails.
  - `test_a_push_relay_url_off_the_allowlist_is_refused`: code `relay_refused`.
- [ ] **Step 2:** Run `python -m pytest --rootdir=tests tests/test_guest_push.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement.
  - Pushes go from a worker thread with a 15 s timeout, after the close envelope is sent. They never delay or fail the close.
  - Title and body follow `events.push_event`'s cleaning: the reply's first words, the bot's name and the chat title.
  - The claim's gateway name is `"<owner name>'s guest access"`.
  - Stage 3 does no key rotation for guest pairings. A device sends `guest.push` again to replace its key.
- [ ] **Step 4:** Run the same command plus `tests/test_e2e*.py tests/test_guest_handlers.py`. Expected: PASS.
- [ ] **Step 5:** Commit "Guest access: guests get notifications for their replies, approvals and questions".

### Task 7: Docs, CLI, notes

**Files:**
- Modify: `README.md` (the guest access section: files, what a guest can fetch, notifications, the 256 MB daily upload budget), `cli.py` (`guests list` shows each device's notifications on or off), `upstream/contract.yml` (already written in Task 4; check it)
- Create: `changes/guest-access-files.md`
- Test: `tests/test_cli_guests.py`

- [ ] **Step 1:** Write the failing test `test_guests_list_shows_notifications_per_device`. Run it, and expect a FAIL.
- [ ] **Step 2:** Implement the CLI change, and write the README and the changes note. The note has a New and improved line ("Guests can send and receive pictures, files and voice messages, see cards and bot pictures, and get notifications") and a Security line ("A guest can fetch only the files shown to them in chats they can see, never files under the guest records or ones Hermes won't deliver").
- [ ] **Step 3:** Run the full suite: `python -m pytest --rootdir=tests tests -n auto --dist worksteal -q`. Expected: PASS. Also run `python3 upstream/contract.py check`. Expected: no diff.
- [ ] **Step 4:** Commit "Guest access: README, CLI and change note for files and notifications".

---

## Siblings: the app and desktop plans (outline)

Written once Task 1 merges, mirroring stage 2's pair. One plan each, the desktop's following the app's.

- **Guest composer:** the + menu (Photos, Camera, File on the phone; File and paste on desktop), a strip of picked files, and hold the mic for a voice message (the phone sends its own words from on-device speech; desktop sends none and the owner transcribes). Uploads run before the send and resume from `guest.attach`'s `missing`. A send waits for every file to be stored.
- **Guest chat:** pictures inline, files as rows that download on tap (`guest.file` windows, checked against sha256 and kept in the app's cache), voice messages with a play bar, and cards drawn by the existing card views (`RichCardSchema`, desktop's card components) with `next` follow-ups sent as messages.
- **Bot pictures:** fetched by offer, cached by revision, everywhere the starter face shows today.
- **Notifications:**
  - Phone: register with the relay (token proof), make a pairing code and an e2e key, and send `guest.push` after join.
  - Desktop: its own notification path, the same request.
  - A tap opens the guest app at that chat.
  - The Settings rows Notifications (and the + and mic in the composer) come back, so stage 2's "text-only" rulings in the map are replaced.
- **Strings:** new strings in all 13 languages, gender-neutral.
- **Map:** the Guest access entry's stage 3 lines, Code paths, rulings and Checked.

## Builder's calls made in this plan (change any)

- Guest uploads live in `<hermes home>/conduit/guest-files/`, beside room files, so the bot's file tools can read them. Their folders are unguessable (32 hex), and the ledger says who uploaded each.
- Uploads are kept until the guest's chats are deleted. Stage 3 adds no 30-day sweep, so an old chat's picture still opens.
- 256 MB a day and 64 MB unfinished per guest.
- A voice message's words come from the guest's device when it has them, otherwise from Hermes' own speech to text on the owner's host.
- Guests get notifications only for turns they started and the approvals and questions in them, not for other people's posts in a Shared chat.
- Card actions that call the owner's routes (card_actions) aren't offered to guests yet. A card's follow-ups send as plain messages.
- No end-to-end key rotation for guest pairings in this stage.
