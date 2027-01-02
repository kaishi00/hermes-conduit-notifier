"""Capabilities: the features this plugin serves, as Conduit reads them."""

from __future__ import annotations

import hashlib
import os
import secrets
import sys
from contextlib import nullcontext
from typing import Any, Dict, Optional

from fastapi import Response

from . import core, plugin_channel, self_update

router = core.router


# --- Capabilities ------------------------------------------------------------
#
# Conduit reads this once per connection to tell which of its features this
# plugin serves, and nudges an update when one it uses is missing. A plugin
# without this route predates it, which Conduit reads as "update". Names are
# stable feature ids, one per route family; add one with every new route.

ROUTE_CAPABILITIES = (
    "gemini-live",
    "qwen-live",
    "web-search",
    "memory",
    "personality",
    "gpt-live",
    # POST /gpt-live/session takes a custom voice's ID (voice_…) as `voice`
    # (hermes-conduit-desktop#2301).
    "gpt-live-custom-voice",
    # POST /gpt-live/session and the Watch's audio grant take billing "nous";
    # POST /gpt-live/release ends such a call.
    "gpt-live-nous",
    "grok-live",
    "voice-sessions",
    "voice-tags",
    "voice-summary",
    "voice-chat-calls",
    # POST /voice/sessions takes `side_chat_id`: a call that ran its requests
    # in a side chat recaps them to its chat at hang-up (notifier#1247).
    "voice-side-chat-recap",
    # POST /voice/sessions takes a row call's `chat_id` and `side_chat_id`:
    # a resumed call from a long chat runs its new requests in a new side
    # chat and recaps those turns to its home (hermes-conduit issue 3916).
    # A chat call's later save may name a new side chat for the same reason.
    "voice-resume-side-chat-recap",
    "session-takeover",
    "e2e-notifications",
    # POST /e2e/rotate: keys rotate inline through a key exchange.
    "e2e-inline-rotation",
    "watch-tools",
    "watch-memory-v1",
    "watch-jobs",
    "watch-job-follow-ups",
    "watch-live-token",
    "watch-chats",
    "watch-audio",
    "watch-local-live",
    "watch-local-live-approvals",
    # POST /watch-tools/grant takes `fresh_chat`: the call runs in a chat of
    # its own instead of the bot's Bot Chat.
    "watch-fresh-chat",
    "local-live-read-back",
    "desktop-views",
    # POST /sessions/last-visible: when each chat last got a row it shows, so
    # hidden rows don't make a chat unread (hermes-conduit#3594).
    "last-visible",
    # POST /sessions/last-visible takes `hold_running`: a running turn's
    # progress notes are left out and its chat named (hermes-conduit#5359).
    "last-visible-running",
    # POST /sessions/latest-preview: each chat's newest shown message, for
    # the chat list's preview line (hermes-conduit#3717).
    "latest-preview",
    "turn-surface",
    # POST /turn-surface/discard: forgets a report whose send failed.
    "turn-surface-discard",
    # POST /turn-surface takes `windows`: Conduit for desktop on a Windows PC.
    "turn-surface-windows",
    # POST /turn-surface takes `linux`: Conduit for desktop on a Linux PC.
    "turn-surface-linux",
    # POST /turn-surface takes `android`: Conduit for Android, the community's app.
    "turn-surface-android",
    # POST /turn-surface takes `browser`: the page Conduit for desktop's shared
    # browser shows beside the chat, for that message's turn.
    "turn-surface-browser",
    # The report's `browser` takes `marks`: what the user marked on that page
    # for the bot, by number (Conduit for desktop's Mark).
    "turn-surface-browser-marks",
    # POST /browser/closed: what a bot's close of a tab did in Conduit for
    # desktop's shared browser, which the bot's result waits a moment for.
    "browser-closed",
    # POST /sessions/history-page: Hermes' page of a chat's rows, the ones
    # Conduit holds sent as their fingerprints.
    "history-page",
    # GET /sessions/usage: one chat's tokens and cost, its compressions and
    # subagent runs included (hermes-conduit#2699).
    "session-usage",
    # GET /context/baseline: a new chat's context before its first message,
    # measured as `hermes prompt-size` does, against the model's window.
    "context-baseline",
    # GET /sessions/reply-speeds: each reply's tokens per second, measured by
    # the plugin from Hermes' model calls (reply_speed.py).
    "reply-speeds",
    # GET /sessions/kanban-tasks: the Kanban tasks a chat handed to the
    # board, on every board (hermes-conduit-desktop#553).
    "chat-kanban-tasks",
    # GET/POST /chats/done: the chats the user or their agent marked done
    # (chat_marks_store), and the conduit_chat_done tool.
    "chat-done",
    # GET/POST /chats/sync: composer drafts and starred chats synced across
    # every device signed in to this profile (chat_sync_store).
    "chat-sync",
    # GET/POST /bots/read: how far the user has read each Bot Chat and group
    # chat, so a dot cleared on one device clears on the others
    # (bots_read_store, hermes-conduit issue 5584).
    "bots-read",
    # POST /sessions/replaced: /new made a chat in place of another, so Hermes'
    # on_session_reset hook runs for the two (hermes-conduit issue 5498).
    "new-chat-reset",
    # GET /directory/holds, POST /directory/holds/remove and /visibility,
    # GET/POST /directory/policy: the bot directory's Holds list and its
    # category policy table, and the work_directory tool.
    "bot-directory",
    # GET/POST /profiles/plugin: whether a bot's profile has this plugin on,
    # and turning it on there (New Bot and Edit Bot, hermes-conduit#2803).
    "bot-plugin",
    # GET /profiles/avatars: a revision for each bot's picture file, so
    # Conduit reads a picture again once the host changes it (desktop issue 2086).
    "bot-picture-revisions",
    "hermes-calls",
    "hermes-call-presence",
    "hermes-call-outcomes",
    # GET /calls/waiting, POST /calls/waiting/answer, and answer_call on a
    # Watch grant: a call reads and answers what Hermes waits on.
    "hermes-call-answers",
    # POST /waiting/approval: Approve or Deny on an approval's notification,
    # for the command it showed (hermes-conduit issue 3548).
    "approval-push-answers",
    "conduit-settings",
    "conduit-prefs",
    # GET/PUT /dictation/vocabulary, POST /dictation/corrections: the user's
    # dictation words and corrections, which Hermes' speech to text reads too
    # (pre_transcription, hermes-conduit issue 4858). POST
    # /dictation/vocabulary/edits is advertised separately, only when this
    # host has an install identity (hermes-conduit issue 4877; see
    # DICTATION_VOCABULARY_EDITS below).
    "dictation-vocabulary",
    # POST /voice-messages, GET /voice-messages/{id}: a recording already in its
    # chat's files, written out here and sent into the chat, with nothing left
    # for the device to wait on (hermes-conduit issue 5291).
    "voice-messages",
    "pulse",
    # The Pulse screen: cards, ratings and lessons (/pulse/feed, /rate, /learned, /levels).
    "pulse_feed",
    # PUT /pulse takes "model": the model Pulse's turns run on.
    "pulse_model",
    # PUT /pulse takes "nudge" and the daily token budgets.
    "pulse_nudge",
    "pulse_done",
    "pulse_acted",
    # /pulse/acted takes "chat": the chat Do it used for a card from no chat
    # (a bot's Bot Chat), which the Do it check reads.
    "pulse_acted_chat",
    # /pulse/acted's "chat" counts for a card from a chat too (a Bot Chat Do
    # it opened in its place), it takes "new_chat", and the feed's cards carry
    # "do_it_elsewhere" for a chat Do it goes past by default (issue 3827).
    "pulse_do_it_elsewhere",
    # Feed cards carry "do_it_like": where Do it last got a card of the kind done.
    "pulse_do_it_like",
    # /pulse/learned's "preferences" list a kind's habits (scope "habit":
    # "quiet" parts of the day its pushes wait past, "acts_in", "parts"), and
    # /pulse/learned/reset takes scope "habit" with the kind.
    "pulse_habits",
    # POST /pulse/dismiss, cards' "brief" and "dismissed_at", Pulse push labels with a count.
    "pulse_dismiss",
    # The morning brief at PUT /pulse's brief_time comes every day with what's still open.
    "pulse_daily_brief",
    # /pulse/done and /acted take every report item, one Pulse found on its
    # own included, and one it found in a chat points at that chat.
    "pulse_found_actions",
    # PUT /pulse takes "note", the user's note to Pulse, which its reports,
    # brief and checks read.
    "pulse_note",
    # POST /pulse/asks {"what", "when"}: something the user asks Pulse to
    # bring up later (Conduit's + on the Pulse screen); GET /pulse/memory's
    # items say "asked" ("chat", "screen" or "").
    "pulse_asks",
    # /pulse/dismiss takes "until" (later today, tomorrow, next week): the
    # card comes back as new then.
    "pulse_rest",
    # /pulse/dismiss's "until" also takes "half_hour": the card comes back as
    # new exactly 30 minutes on (pulse_followup.HALF_HOUR). Conduit offers
    # +30 minutes only to a plugin that reports this.
    "pulse_half_hour",
    # /pulse/feed's "due": how many cards are urgent or due (pulse_due.py),
    # which a Pulse push carries too ("pulse_due", sealed), for the app icon's
    # number under Conduit's "Urgent and due only".
    "pulse_due",
    # A report card's "why" is its reason (why now, where it came from),
    # for Why? on the Pulse screen; "" when it has none.
    "pulse_card_why",
    # PUT /pulse takes "quiet_days" and "quiet_until" (quiet times: weekends,
    # a vacation, quiet for today), and the state and feed say when it's quiet.
    "pulse_quiet",
    # Pulse learns from thumbs, Do it and Done what to bring up and how
    # loudly (pulse_prefs); a kind's level is the loudest it gets, and
    # thumbs no longer move it.
    "pulse_learns",
    # Learning shown: a card's "learned" (the biggest part learning played
    # in bringing it up, for Why?), /pulse/left_out (what reports left out,
    # and why) with /pulse/left_out/bring_up, and /pulse/learned's
    # "preferences" with /pulse/learned/reset.
    "pulse_explains",
    # PUT /pulse takes "night" (nothing pushes in it), the state and feed
    # say it (the feed with the brief's time, for Not now at night), and
    # /pulse/rate takes "wrong_time": the card comes back at a better time,
    # and that part of the day pushes no more for its kind.
    "pulse_hours",
    # Pulse brings up the picked people's birthdays and the yearly dates
    # memory keeps, and looks two weeks ahead once a day (pulse_ahead): PUT
    # /pulse takes "look_ahead", and /pulse/left_out's entries say which
    # part left each out ("from": "report" or "look_ahead").
    "pulse_dates",
    # Pulse memory keeps deadlines from the Shortcuts inbox (a trial ending,
    # a bill due): PUT /pulse takes "inbox_deadlines", /pulse/memory lists
    # them as kind "deadline" with "from_inbox", "sender" and "logged_at",
    # and their cards' topic is "deadline", with a level of its own.
    "pulse_inbox",
    # Pulse's turns may look things up first (pulse_tools): GET /pulse says
    # "look_first" and PUT /pulse takes it; a card's "looked" lists what its
    # turn looked at ("calendar", "phone", "contacts", "maps", "web").
    "pulse_look",
    # A Pulse turn's calendar adds are suggestions (pulse_proposals): GET
    # /pulse/feed?proposals=1 lists their cards (kind "proposal"), and POST
    # /pulse/proposals/<id>/add, /dismiss and /undo act on them.
    "pulse_proposals",
    # Pulse reads where the user is with Where you are on (pulse_places): GET
    # /pulse says "where" and "where_ready" and PUT /pulse takes "where"; a
    # remembered item said for a place has "place"; a card's "looked" may
    # list "location".
    "pulse_where",
    # Hide private reminders on the Lock Screen (pulse_push): GET /pulse says
    # "private_pushes" and PUT /pulse takes it. With it on, a Pulse push about
    # a gift, a surprise, someone's birthday, health or money has the body
    # "Pulse has something for you." and `private: true` in its sealed content.
    "pulse_private",
    # Pulse brings up next steps after something got done or an event ended
    # (pulse_candidates): their cards' topic is "next", and /pulse/learned's
    # "levels" has "next", held for the morning brief until the user turns
    # it up.
    "pulse_next",
    # Pulse cards come from structured picks (pulse_picks): GET
    # /pulse/feed?looks=1 gives each card "look" ({shape, facts, actions,
    # line, detail}; shape one of date, due, runs, promise, status,
    # steps, drawn, plain, and number, waiting, found once every Conduit
    # says "pulse-more-shapes"), "card_ref" ("pc_<id>"), "subject" and
    # "updated_at"; an action that "ask"s leaves its "say" in the chat's
    # composer. A calendar entry's card whose pick names no step has
    # "reminder": true in its look (no Do it, plugin 0.226.0+), and a
    # meeting link adds a "Join" action that "open"s its "url". The morning brief's parts come in its "look" (shape "brief").
    "pulse_looks",
    # Walking past (pulse_spots): a /location/ingest batch carrying
    # "spot_entries" (the watched shops the user came near, maybe none) and
    # "spots_room" gets "reply" back, sealed (spots_aad): {"spots": [{"id",
    # "query", "until", "intent", "radius": {"walk", "drive"}}]}, the shops
    # to watch now. GET /pulse says
    # "spots" and PUT /pulse takes it.
    "pulse_spots",
    # Single profiles left out of what Pulse reads (hermes-conduit issue
    # 3241): GET /pulse lists "excluded_profiles" beside "other_profiles",
    # and PUT /pulse takes "excluded_profiles", the whole list.
    "pulse_profile_exclusions",
    # PUT /pulse also takes "exclude_profile" or "include_profile", one
    # name, changing the stored list in place (hermes-conduit issue 3269).
    "pulse_profile_exclusion_toggle",
    "present-v1",
    "health-sync",
    "voice-tools",
    # sharing.voice_readers in the location and phone stores, a health batch's
    # "voice_readers", and the signed-in reads they allow: GET
    # /voice-tools?reader=, POST /voice-tools/read and GET /voice-context
    # (Conduit for desktop's calls).
    "voice-readers",
    "phone-sync",
    "phone-alarms",
    "phone-contacts",
    # sharing.shortcuts and a batch's "shortcuts" (the Shortcuts Hermes may
    # run, by name), the run_shortcut change and a result's "result" text.
    "phone-shortcuts",
    # sharing.contacts_edit and the add_contact, update_contact and
    # delete_contact changes.
    "phone-contact-edits",
    # A contact's "dates": a birthday in another calendar, or an anniversary,
    # shared by the user for that person (phone_store._contact_dates).
    "phone-contact-dates",
    # sharing.photos, a batch's "photos" ({full, upsert, delete}) and
    # "photo_files" (a picture the user said yes to), and the send_photo change.
    "phone-photos",
    # sharing.turn_status: the phone's battery, Low Power Mode, CarPlay and
    # Focus go with each message sent from Conduit, on one line (issue 888).
    "phone-turn-status",
    "location-sync",
    "location-locate",
    # sharing.other_profiles: the host's other profiles paired with the
    # same iPhone read the location (location_profiles).
    "location-profiles",
    # sharing.other_profiles in a phone batch and "other_profiles" in a
    # health batch: the host's other profiles paired with the same iPhone
    # read that device's calendar, phone data and health (profile_sharing).
    "phone-health-profiles",
    # /inbox: events the user's Shortcuts automations log (Log to Hermes).
    "shortcut-inbox",
    "pairing",
    # POST /pair with "also", /pair/remove, /pair/main and GET /e2e's
    # "devices": a profile paired with several devices, each notified
    # (hermes-conduit#2758).
    "pairing-devices",
    "self-restart",
    # POST /self/update runs the whole update on the host and notifies.
    "self-update",
    # GET /self/gateway-work names what a gateway restart waits on; POST
    # /self/gateway-work/restart-now ends the update's wait for it.
    "gateway-work",
    "cron-notifications",
    # "act" on /cron/notifications: a job delivered to a Bot Chat just shows
    # its report there unless it lets the bot act on it (cron_bot_chat).
    "cron-bot-chat-reports",
    # GET /cron/push-outcomes: what each scheduled run's push came to
    # (cron_push_outcomes.py, notifier issue 1490).
    "cron-push-outcomes",
    "reply-sources",
    "chat-on-screen",
    # PUT /notifications/computer-in-use: Conduit for desktop in use, so the
    # phone gets no reply push meanwhile (chat_on_screen.py).
    "computer-in-use",
    # GET/PUT /notifications/muted-chats: a chat muted for a while or until
    # unmuted sends no reply or failure push (chat_mute.py).
    "chat-mute",
    # GET /notifications/quiet-turns: whether a chat's last reply was one the
    # plugin sent no push for, so Conduit for desktop stays quiet too
    # (quiet_turns.py).
    "quiet-turns",
    # POST /notifications/clear and GET /notifications/clears: content-free
    # clears recorded on the host and pushed to every paired device
    # (notifications_clear.py).
    "notifications-clear",
    # POST /predict, GET /predict: Conduit's Predictive features, answered
    # by a no-tools fork of the chat for the asking device only.
    "predict",
    # POST /predict's "custom_instructions": the user's own guidance for
    # one kind of guess, in the question as a marked preference section
    # (hermes-conduit#2970). Older plugins ignore the field.
    "predict-custom-instructions",
    # POST /side-question: Conduit's step summaries, answered as Hermes' /btw
    # answers but only to the asking device (no "[btw …]" note in Desktop).
    "side-question",
    # GET /live-steps: each running chat's step (thinking, a tool's category, waiting), for the
    # bots lists (live_steps.py).
    "live-steps",
    # GET /pet-said: the line a bot said through its pet with conduit_pet_say, for Conduit's pet
    # bubble (pet_say.py).
    "pet-said",
    # GET /sessions/live-work: the open chat's turn running in the gateway (an API chat's, another
    # app's), its step and delegate agents, and the messages queued behind it (live_work.py).
    "chat-live-work",
    "room-files",
    # GET /room-files/data-url: a picture sent into a room, read back so
    # Conduit draws it instead of its file name.
    "room-file-pictures",
    # The same route reads any file sent into a room (up to 16 MB), so
    # Conduit opens and plays them as a chat does.
    "room-file-reads",
    # Linked Rooms carry each file sent into a room to its guests' hosts
    # (room_files_link), and the same route reads a home's path from this
    # host's copy, so a guest's Conduit draws a room someone else hosts too.
    "room-files-linked",
    "room-images",
    "speech-server",
    "local-live-agent",
    # Local Live omni front model: raw input_audio WAV soft tokens, vision
    # frames and direct HTTP /audio/speech synthesis (local_live_omni.py).
    "local-live-omni",
    # Local Live live video (1 fps camera or screen) and still photos on
    # /local-live/socket (conduit.video.state, conduit.video.frame) and
    # MiniCPM-o 5.5 map.realtime speech servers (local_live_minicpm.py).
    "local-live-video",
    "artifacts",
    # GET /artifacts?kind=videos|audios: the video and audio kinds on their
    # own, beside Images and Files (hermes-conduit#3856). Older Conduits
    # keep the images/files groups they know.
    "artifact-video-audio",
    # /artifacts/pins: artifacts saved in Conduit, with a copy of each file
    # kept on the host (hermes-conduit#2467).
    "artifact-pins",
    # POST /artifacts/removed and GET /artifacts?removed=show: Remove from
    # Artifacts, which takes one out of the lists and leaves its file alone.
    "artifact-remove",
    # POST /artifacts/files/check and /delete: Delete from Host, the file
    # itself, once the user has seen which files go.
    "artifact-delete",
    # /pages: the HTML documents Hermes published with conduit_page_publish, each
    # version's HTML and each page's data for window.hermes.storage (page_store,
    # page_tool; hermes-conduit: Pages).
    "pages",
    # POST /pages, GET /pages/{id}/card and POST /pages/{id}/refresh: a card
    # of a reply kept as a page, its live values asked again (page_card).
    "card-pages",
    # /canvas: Conduit Canvas live shared vector diagram store, SSE stream,
    # snapshots, undo/redo, PNG rasterization and dual-model steering.
    "canvas-v1",
    "canvas-handoff-v1",
    "canvas-drawing-v1",
    "canvas-ink-scene-v1",
    # GET /artifacts/file: whether a file is in the profile's Artifacts, for a
    # page's window.hermes.openFile (hermes-conduit: Pages).
    "artifact-file",
    # /feeds: Inbox feeds, the streams the user's scripts post reports to
    # through the plugin's feed listener (feed_store, feed_listener,
    # feed_tool; hermes-conduit: Inbox feeds).
    "feeds",
    # /event-routes: connector event rules, an incoming email or Slack message that also reaches
    # the bot's Bot Chat as a notice or a turn (event_routes; hermes-conduit: Connector events
    # in a Bot Chat). GET's "supported" says whether this Hermes' gateway can fire them.
    "event-routes",
    # /workspace/*: the Folder tab's listings, search, recent files and file actions.
    "workspace-files",
    # GET /workspace/resolve: where a file a reply names by its name is, from
    # the chat's folder, its repository's top, the terminal's folder and its
    # own tool calls (hermes-conduit#1809).
    "workspace-resolve",
    # The same lookup finds folders too (a link to `.agents/skills/x/`, or a
    # folder a file the chat wrote is in) and says `isDirectory` (desktop
    # issue 686).
    "workspace-resolve-folders",
    # GET /review-changes: what each self-improvement review of a chat
    # changed in memory and skills, with the file each change landed in
    # (review_changes.py, hermes-conduit-desktop#1757).
    "review-changes",
    # POST /workspace/duplicate with "to": a copy pasted into another folder,
    # keeping its name there when free (hermes-conduit#1438).
    "workspace-copy",
    # /project-pins: a project's pinboard, notes, files and links kept in
    # <folder>/.conduit/pinned/ that every chat in the folder starts with
    # (project_pins.py, FEATURE_MAP "Project pinboard").
    "project-pins",
    # /workspace/git/*: Git in a Folder root (status, diffs, history, branches,
    # stage, commit, switch, pull, push), for the desktop's Changes view.
    "workspace-git",
    # /terminals and its socket: shells on the host in a Folder root, kept
    # running while nothing shows them, for the desktop's terminal drawer.
    "terminals",
    # /workspace/preview/{port}/...: a page a dev server on this host serves,
    # wrapped, for the desktop's Browser tabs; follows the terminals switch.
    "workspace-preview",
    "local-live",
    # GET/PUT /rooms/choices and /rooms/defaults: an agent's choices in rooms
    # with other people's agents, enforced on this host (Linked Rooms).
    "room-rules",
    # DELETE /rooms/sessions: this profile's hidden chats for a room.
    "room-forget",
    # /rooms/identity and /rooms/links: Links between this installation and
    # other people's, for Linked Rooms (no profile: they're the installation's).
    "room-links",
    # PUT /rooms/links/own: a Link between your own Hermes; a room whose
    # other installations all came over Links both sides marked runs without
    # the owner's room rules (multi-instance plan, Rooms 1).
    "room-own-links",
    # GET/PUT /rooms/own-peers: a Hermes peer in a room this Hermes hosts
    # marked as your own on this Hermes; a room of only those (and own Links)
    # runs without the room rules here (notifier#1644).
    "room-own-peers",
    # /guests: people the owner shares bots with, who have no Hermes (guest access, stage 2).
    "guests",
    # GET /rooms/own-bots and /rooms/drafts' bring: your other Hermes' bots
    # over an own Link, listed in New Group Chat and joining by themselves.
    "room-own-bots",
    # GET/POST /rooms/setup: this Hermes' API server, a profile's room
    # ceiling and approvals, set up for Linked Rooms.
    "room-setup",
    # /rooms/drafts, /rooms/invites and /rooms/people: rooms with people
    # you've linked, from the draft to the start (Linked Rooms).
    "room-invites",
    # POST /rooms/invites/remove: a finished invite taken off Group Chats on
    # every phone, shown with removed true (hermes-conduit#2644).
    "room-invites-remove",
    # ?conduit_profile= on the routes that need the dashboard process (Local
    # Live, the speech server and Grok Live sockets, Watch grants, chat
    # takeover, Desktop views, predictions): any profile's, on a Hermes that
    # hosts other profiles' plugins apart (hermes-conduit#1336).
    "dashboard-profiles",
    # POST /rooms/leave and /rooms/drafts/remove: taking agents out of a
    # room with people you've linked, yours or theirs, and its fresh grants
    # while it goes on (Linked Rooms).
    "room-leave",
    # GET /rooms/approvals and POST /rooms/approvals/answer: your agents'
    # approvals from rooms other people host (Linked Rooms).
    "room-approvals",
    # GET/DELETE /rooms/copies and GET /rooms/copies/log: this Hermes' copies
    # of rooms other people host, sent by their home (Linked Rooms).
    "room-copies",
    # POST/GET /rooms/copies/messages: posting in rooms other people host,
    # through this Hermes, and GET /rooms/people's posts on the home: who
    # wrote what (Linked Rooms).
    "room-posts",
    # GET/PUT /rooms/looks: your bots' pictures and glow colors and yours,
    # sent to the people in your rooms over Links, and theirs (Linked Rooms).
    "room-looks",
    # GET /rooms/looks without room_id: your own picture for rooms, kept on
    # this Hermes for all your devices; PUT /rooms/looks keeps what a body
    # leaves out (a device's bots' looks without a person keep yours).
    "room-looks-you",
    # GET/PUT /rooms/pushes: whether only the lead's replies in a room push.
    "room-lead-pushes",
    # GET/PUT /rooms/chats: a room's private chat with one of your agents,
    # told which room it's about, with notes on rooms it Listens in
    # (Linked Rooms).
    "room-chats",
    # ?conduit_profile= on POST /rooms/drafts and GET/POST /rooms/setup: a
    # room made for, and this Hermes set up for rooms on, any profile's, on a
    # Hermes that hosts other profiles' plugins apart (hermes-conduit#1336).
    "room-dashboard-profiles",
    # ?conduit_profile= on POST /self/update: another profile's update runs in
    # this dashboard, with both restarts and the push to that profile, not in
    # that profile's plugin host, which restarts nothing.
    "update-dashboard-profiles",
    # PUT /rooms/choices' Use my data lets a room's agent say when you're
    # busy (conduit_free_busy), times only (Linked Rooms).
    "room-free-busy",
    # PUT /rooms/choices' run_work: Run work, a room's agent starting work
    # for it, each start OKd on the owner's phone (a room's work ask, the
    # present store's room-work feature; Linked Rooms).
    "room-run-work",
    # /links/rules and /links/asks: asks between linked agents, answered by
    # each Link's rules or its owner (link_asks), and the present store's
    # prompts for them (Linked Rooms).
    "link-asks",
    # /workstreams: a bot's work for the Work panel and the user's own actions
    # on a workstream (Reply, Stop, Continue, Check first), ?conduit_profile=
    # included (Bot workstreams).
    "bot-workstreams",
    # GET /waiting: every chat with an approval or a question waiting on the
    # user, for the Needs you list, the profile strip's counts and the
    # in-app banner (Hermes is waiting on you, issue 1705).
    "waiting-list",
    # GET /waiting lists the bot's workstreams that wait on the user too (a
    # wait in one names its `work`; one cut off, or asking for the screen, is
    # a "workstream" row), the ones its Work strip counts: Conduit counts a
    # bot's "needs you" from the list (Eric, 2026-12-04).
    "waiting-workstreams",
    # GET /waiting?after= lists the profile's recent finished replies whose
    # push decision was not quiet (quiet_turns), for a Direct Connection
    # phone polling for reply-ready notifications with a cursor.
    "waiting-replies",
    # GET/POST /workstreams/settings: the bot's work settings, which Edit Bot
    # > Work shows and changes (on or off, what the Bot Chat does itself, which
    # settings this plugin takes (`policies`), running at once, after a
    # restart, the workstreams' approvals).
    "bot-work-settings",
    # The same route takes `managed_work` (on or off, this bot's own pick of the
    # new way of working) and `managed_work_host` (on, what Conduit 2.8.0 and later
    # sends: every bot that never picked, unless this Hermes already has one).
    "managed-work",
    # POST /workstreams/adopt: a voice call's job kept in its bot's registry,
    # in the Work panel marked as a call's (Bot workstreams M5).
    "work-adopt",
    # GET /calls/rings: the calls that just went out, so Conduit on a
    # computer rings for them beside the iPhone (Calls from Hermes).
    "call-rings",
    # POST /calls/test: Settings' Try a test call rings the device calls ring
    # now, at once, and answers where it went or where it stopped.
    "call-test",
    # GET /pc/next, POST /pc/result, /pc/stop, DELETE /pc/computer: Conduit
    # on a computer runs a bot's conduit_user_computer actions there
    # (Control from Hermes).
    "pc-control",
    # GET/POST /pc/ask, GET /pc/state: a computer's ask goes to the phone as
    # a confirm prompt too (first answer counts), and the phone shows which
    # chat is controlling which computer, with Stop (Control from Hermes).
    "pc-asks",
    # POST /pc/asks, DELETE /pc/ask, scope on /pc/ask: Run on this
    # computer's ask (Hermes' device.authorize) kept for the phone by the
    # computer, answered there with Allow Once, Allow in This Chat or Don't
    # Allow; the first answer counts (notifier#1748).
    "run-asks",
    # GET /studio/next, POST /studio/result, GET/POST /studio/blob, DELETE
    # /studio/computer: Conduit for desktop runs a bot's conduit_studio calls
    # against a production on the user's computer (Conduit Studio).
    "studio",
    # /studio/films: each film's record, small previews and the phone's
    # inbox kept on the host for the computer it lives on, so the phone
    # follows a film while the computer is off (Conduit Studio, 2026-12-14).
    "studio-films",
    # GET /studio/engine: whether Studio's engine can run on this host (and
    # why not) and whether it runs; it is the computer `hermes-host`, where a
    # film a bot makes lives (Conduit Studio on iPhone, stage 3).
    "studio-host",
    # /studio/moves: a film moved between the person's computer and this
    # host, a copy they ask for, reusing what the host has by hash (stage 4).
    "studio-move",
    # POST /workstreams/call-ended: a call kept with the Bot Chat ended in
    # any voice mode, so the updates its workstreams held go out.
    "work-call-ended",
    # GET/POST /boards/checklists: a checklist card's ticks, kept on the host
    # for every Conduit, and heard by Hermes at the chat's next turn (Cards
    # Hermes shows).
    "board-checklists",
    # GET/POST /boards/card-state: an interactive card's state, saved once the
    # user stops changing it, for every Conduit, and heard by Hermes at the
    # chat's next turn (Cards Hermes shows).
    "card-state",
    # POST /boards/ui: the cards a reply's ``ui`` blocks write, compiled as
    # the reply streams (Cards Hermes shows).
    "ui-cards",
    # POST /boards/export: a card's Markdown and its tables as CSV, as the
    # user has it on screen (Cards Hermes shows).
    "card-export",
    # GET /boards/rooms: the boards agents showed in a room this host runs,
    # which Conduit draws under their messages (Cards Hermes shows).
    "room-boards",
    # GET /boards/desktop and POST /boards/desktop/seen: the boards the
    # plugin's Desktop half draws in Hermes Desktop chats (Cards Hermes shows).
    "desktop-boards",
    # GET /boards/diffs: the whole of a diff card too long for conduit_show's
    # answer, read when the user opens a file (Cards Hermes shows).
    "diff-cards",
    # POST /boards/taps: a tap on a card's tap button, heard by Hermes with
    # the user's message about it (Cards Hermes shows, issue 1946).
    "card-taps",
    # DELETE /boards/taps?id=: forgets a tap whose message Conduit didn't
    # send (Cards Hermes shows).
    "card-tap-drop",
    # GET /boards/reviews: a review card's round with the pages its options
    # open; its marks go as a tap with action review (Cards Hermes shows).
    "review-cards",
    # POST /config/unset: keys under stt and tts taken out of a profile's
    # config.yaml, which Hermes' own save can't do (hermes-conduit#3155).
    "config-unset",
    # GET/PUT /media-models/{image_gen,video_gen}: the active image or video
    # backend's models, and a pick saved where that backend reads it, with
    # the env var overriding it named (Image and video generation models).
    "media-models",
    # GET /plugin-catalog: the plugin catalog built once and kept, slimmed to
    # the fields the apps read (hermes-conduit #3545).
    "plugin-catalog",
    # GET /desktop-plugins and /desktop-plugins/source: the host's Hermes
    # Desktop plugins, for Conduit for desktop to run (notifier issue 1409).
    "desktop-plugins",
)


def _plugin_version() -> Optional[str]:
    """The version in the plugin's plugin.yaml, or None if unreadable."""
    path = os.path.join(core._plugin_root(), "plugin.yaml")
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                key, _, value = line.partition(":")
                if key.strip() == "version":
                    return value.strip().strip("\"'") or None
    except (OSError, UnicodeDecodeError):
        return None
    return None


# The version this process imported. Hermes imports this file once per
# dashboard process, so after `hermes plugins update` the version on disk
# moves ahead of the code that is serving until the dashboard restarts.
# A package an older load left (an update mounted in place, notifier#1642) still
# answers with its own files: its version is the one serving.
LOADED_VERSION = _plugin_version() if core.STALE_PACKAGE is None else core.STALE_PACKAGE[1]
# Changes with every dashboard process, so Conduit can tell a restart landed.
BOOT_ID = os.urandom(8).hex()
# Conditional: only advertised when this Hermes has an install identity for
# the edit to name (see get_capabilities).
DICTATION_VOCABULARY_EDITS = "dictation-vocabulary-edits"


# A host that installs and upgrades the plugin itself (an image that bakes a
# pinned version, a config manager) sets CONDUIT_PUSH_MANAGED: "1" (or
# true/yes/on) for a plain "managed", or a short text naming who manages it.
# Conduit then asks nobody to update it, and /self/update refuses.
MANAGED_ENV = "CONDUIT_PUSH_MANAGED"
MANAGED_BY_MAX = 80


def managed_by() -> Optional[str]:
    """None when the plugin isn't managed; "" for a plain managed host, or the
    host's own name for whoever manages it (printable, at most 80 chars)."""
    raw = (os.environ.get(MANAGED_ENV) or "").strip()
    if not raw or raw.lower() in {"0", "false", "no", "off"}:
        return None
    if raw.lower() in {"1", "true", "yes", "on"}:
        return ""
    text = "".join(ch for ch in raw if ch.isprintable()).strip()
    return text[:MANAGED_BY_MAX].strip()


def _hermes_is_managed() -> bool:
    """Whether Hermes itself reports a managed install (hermes_cli.config.is_managed)."""
    try:
        from hermes_cli import config as hermes_config
        return bool(getattr(hermes_config, "is_managed", lambda: False)())
    except Exception:  # noqa: BLE001 — an older or partial Hermes has no is_managed
        return False


def is_managed() -> bool:
    """Whether this host is managed: either CONDUIT_PUSH_MANAGED is set or
    Hermes' own config reports a managed install."""
    return managed_by() is not None or _hermes_is_managed()


def hermes_id() -> Optional[str]:
    """This Hermes install's id for Conduit: the same on every profile and at
    every address it's reached at, so Conduit knows one Hermes saved twice
    (issues 2741, 2761) rather than guessing from a chat both lists share.
    Made from Hermes' own install identity (hermes_cli.install_identity, one
    for every profile of an install), hashed so the id Hermes keeps for
    itself isn't handed out. None on a Hermes without one."""
    try:
        from hermes_cli.install_identity import get_install_id
        raw = get_install_id()
    except Exception:  # noqa: BLE001 - an older Hermes has no install identity
        return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    return hashlib.sha256(f"conduit-hermes-id:{raw.strip().lower()}".encode()).hexdigest()[:32]


@router.get("/capabilities")
async def get_capabilities(response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    installed = _plugin_version()
    hermes = hermes_id()
    listed = list(ROUTE_CAPABILITIES)
    if hermes:
        listed.append(DICTATION_VOCABULARY_EDITS)
    body = {"ok": True, "version": installed, "loaded_version": LOADED_VERSION,
            "restart_needed": installed != LOADED_VERSION, "boot_id": BOOT_ID,
            "capabilities": listed}
    managed = managed_by()
    if managed is not None or _hermes_is_managed():
        body["managed"] = True
        if managed:
            body["managed_by"] = managed
    name = instance_name()
    if name:
        body["name"] = name
    if hermes:
        body["hermes_id"] = hermes
    if _room_chats_kept():
        body["room_chats_kept"] = True
    channel = plugin_channel.view()
    if channel is not None:
        # Which plugin versions this host installs, for Conduit's Update notices
        # setting; left out where Hermes moves the plugin another way.
        body["update_channel"] = channel
    degraded = _degraded()
    if degraded:
        body["degraded"] = degraded
    if sign_in_ends_on_restart():
        body["sign_in_ends_on_restart"] = True
        # Why no secret could be saved, so Conduit names the right fix: "env" when
        # HERMES_DASHBOARD_BASIC_AUTH_SECRET holds an unusable one (Hermes reads it
        # over config.yaml, so a secret there would do nothing), else "unsaved".
        body["sign_in_ends_on_restart_reason"] = "env" if _SECRET_IN_ENV_AT_START else "unsaved"
    return body


# Hermes' password sign-in (its `basic` dashboard auth provider) signs sessions
# with dashboard.basic_auth.secret (or HERMES_DASHBOARD_BASIC_AUTH_SECRET).
# Without one, or with unexpanded shell text in its place, it signs them with
# a key made for each dashboard process, so every restart (an update, a
# plugin update) signs everyone out. Since the Webapp moved the dashboard into
# the gateway, that is every gateway restart. Hermes' own password setup
# (`hermes dashboard password`) saves a secret; one set any other way has none.
# So as Hermes loads the plugin, it saves one the same way, and from Hermes'
# next start sign-ins survive restarts. Where it can't (a managed config, an
# unwritable one, a secret given in the environment), Conduit says why on its
# sign-in screen.
_BASIC_SECRET_ENV = "HERMES_DASHBOARD_BASIC_AUTH_SECRET"
_UNEXPANDED_SHELL_MARKERS = ("$(", "`", "openssl rand")


def _secret_in_env() -> bool:
    """Whether the environment gives the password sign-in's secret, usable or
    not: Hermes then reads it over config.yaml, and the plugin saves none."""
    return bool((os.environ.get(_BASIC_SECRET_ENV) or "").strip())


def _secret_is_missing() -> Optional[bool]:
    """Whether the password sign-in's secret is unset or unusable, as Hermes
    reads it (env wins over config). None when the config can't be read."""
    raw = (os.environ.get(_BASIC_SECRET_ENV) or "").strip()
    if not raw:
        try:
            from hermes_cli.config import load_config
            dashboard = (load_config() or {}).get("dashboard")
        except Exception:  # noqa: BLE001 - an unreadable config says nothing
            core.logger.debug("Conduit plugin: couldn't read the password sign-in's secret", exc_info=True)
            return None
        basic = dashboard.get("basic_auth") if isinstance(dashboard, dict) else None
        raw = str((basic or {}).get("secret") or "").strip() if isinstance(basic, dict) else ""
    return _unusable(raw)


def _unusable(secret: str) -> bool:
    """Whether Hermes' basic provider would ignore *secret*: empty, or holding
    any of its markers for unexpanded shell text (plugins/dashboard_auth/basic
    _resolve_secret tests the same substrings), so a secret it uses is never
    replaced."""
    return not secret or any(marker in secret for marker in _UNEXPANDED_SHELL_MARKERS)


def _config_lock() -> Any:
    """The lock Hermes' config routes hold across a read and its save, in the
    dashboard's process; none elsewhere (save_config still takes its own).
    config_unset has the same helper, but this runs as the plugin loads,
    before config_unset (later in MODULES) has."""
    config_backend = sys.modules.get("hermes_cli.config_backend")
    lock = getattr(config_backend, "CONFIG_MUTATION_LOCK", None)
    if hasattr(lock, "__enter__"):
        return lock
    web_server = sys.modules.get("hermes_cli.web_server")
    if web_server is not None and config_backend is None:
        try:
            from hermes_cli.config_backend import CONFIG_MUTATION_LOCK as lock
        except Exception:  # noqa: BLE001 - older Hermes kept the lock on web_server
            lock = None
        if hasattr(lock, "__enter__"):
            return lock
    lock = getattr(web_server, "_CONFIG_MUTATION_LOCK", None)
    return lock if hasattr(lock, "__enter__") else nullcontext()


def save_missing_secret() -> bool:
    """Saves a random dashboard.basic_auth.secret in this profile's
    config.yaml when Hermes' password sign-in is set up there (a username and
    a password or its hash) with no usable secret, as Hermes' own password
    setup does. True when it saved one. Hermes reads it at its next start, so
    this process's sign-ins still end at that restart, and none after it.
    Nothing is written when the environment gives the secret (it wins over the
    config, so a saved one would never be read), when the config is managed,
    or when it can't be read or written."""
    if _secret_in_env():
        return False
    try:
        from hermes_cli import config as hermes_config
    except Exception:  # noqa: BLE001 - not inside Hermes, or a broken install
        return False
    try:
        if getattr(hermes_config, "is_managed", lambda: False)():
            return False
        # The strict read refuses a file it can't parse, where the plain one answers {}.
        read = getattr(hermes_config, "require_readable_config_before_write", None) or hermes_config.read_raw_config
        with _config_lock():
            config = read()
            dashboard = config.get("dashboard") if isinstance(config, dict) else None
            basic = dashboard.get("basic_auth") if isinstance(dashboard, dict) else None
            if not isinstance(basic, dict) or not str(basic.get("username") or "").strip():
                return False
            if not (str(basic.get("password_hash") or "").strip() or str(basic.get("password") or "").strip()):
                return False
            if not _unusable(str(basic.get("secret") or "").strip()):
                return False
            basic["secret"] = secrets.token_urlsafe(32)
            hermes_config.save_config(config)
    except Exception:  # noqa: BLE001 - the plugin still loads; Conduit keeps saying why
        core.logger.warning("Conduit plugin: couldn't save a dashboard sign-in secret", exc_info=True)
        return False
    core.logger.warning(
        "Conduit plugin: Hermes' password sign-in had no dashboard.basic_auth.secret, so every restart "
        "signed everyone out. Saved a random one in config.yaml: from Hermes' next start, sign-ins "
        "survive restarts.")
    return True


# Read as Hermes imports the plugin, which is as the dashboard starts: Hermes
# reads the secret then too, so a secret added since doesn't keep this
# process's sign-ins. One the plugin saved ends them only at the next restart,
# and none after it, so the flag says so only when none could be saved.
def _read_secret_at_start():
    """(missing, saved): whether the dashboard starts with no usable secret, and
    whether the plugin saved one for its next start."""
    missing = _secret_is_missing()
    return missing, bool(missing) and save_missing_secret()


_SECRET_MISSING_AT_START, _SECRET_SAVED = _read_secret_at_start()
_SECRET_IN_ENV_AT_START = _secret_in_env()


def sign_in_ends_on_restart() -> bool:
    """Whether this dashboard's password sign-ins end when it restarts: Hermes'
    basic provider is serving and started with no stable signing secret, and
    the plugin couldn't save one for its next start. No when that can't be read
    (an older Hermes, no provider registry, an unreadable config)."""
    if not _SECRET_MISSING_AT_START or _SECRET_SAVED:
        return False
    try:
        from hermes_cli.dashboard_auth import registry
    except ImportError:  # a Hermes from before dashboard sign-in providers
        return False
    except Exception:  # noqa: BLE001 - a broken install never fails the capabilities answer
        core.logger.debug("Conduit plugin: couldn't import the dashboard's sign-in providers", exc_info=True)
        return False
    try:
        # Asked each time: the provider registers as the dashboard starts,
        # which may be after this module is imported.
        return registry.get_provider("basic") is not None
    except Exception:  # noqa: BLE001 - never worth the capabilities answer
        core.logger.debug("Conduit plugin: couldn't read the dashboard's sign-in providers", exc_info=True)
        return False


def instance_name() -> str:
    """Conduit's default name for this Hermes' saved dashboard
    (client.instance_name), "" when it has none."""
    try:
        return self_update._plugin_client().instance_name()
    except Exception:  # noqa: BLE001 - a name is never worth the capabilities
        core.logger.debug("Conduit plugin: no name for this Hermes", exc_info=True)
        return ""


def _degraded() -> list:
    """What the plugin can't do on this Hermes right now (degraded.py's
    codes: `workstream-recovery`, `workspace-files`), so Conduit's plugin
    page says what otherwise only the host's log does. None when that
    can't be read."""
    try:
        return [code for code in core._plugin_package_module("degraded").current() if isinstance(code, str)]
    except Exception:  # noqa: BLE001 — the capabilities answer never fails for it
        return []


def _room_chats_kept() -> bool:
    """Whether this host keeps a disbanded Conduit room's hidden chats
    (cleanup_disbanded_rooms: off, room_settings), so Disband's warning
    doesn't say they're deleted. Only Conduit's rooms have that warning, and
    conduit_rooms_only never leaves them out. No when that can't be read."""
    try:
        return core._plugin_package_module("room_settings").cleanup_disbanded() == "off"
    except Exception:  # noqa: BLE001 - the warning Conduit shows by default
        return False
