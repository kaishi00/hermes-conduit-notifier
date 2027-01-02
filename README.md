# Hermes Conduit Notifier

[![iPhone app](https://img.shields.io/badge/iPhone-Hermes_Conduit-blue)](https://github.com/kaishi00/hermes-conduit)
[![Desktop](https://img.shields.io/badge/Desktop-Mac_%C2%B7_Windows_%C2%B7_Linux-blue)](https://github.com/kaishi00/hermes-conduit-desktop)
[![Website](https://img.shields.io/badge/Website-hermesconduit.app-blue)](https://hermesconduit.app)
[![Ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/agrias)

Hermes Conduit Notifier is the open-source Hermes plugin that connects a Hermes host to the [Hermes Conduit](https://github.com/kaishi00/hermes-conduit) iPhone, iPad and Apple Watch app. [Conduit for desktop](https://github.com/kaishi00/hermes-conduit-desktop) on Mac, Windows and Linux uses it too. It started as the notification sender and now carries most of what Conduit needs from the host:

- **Notifications and calls**: approval, input, reply, failure and background-task notifications, Hermes calling you (CallKit on the phone and Watch), and Lock Screen progress while a turn runs, all delivered through the Conduit push relay in [`relay/`](relay/), end-to-end encrypted where APNs allows.
- **Live voice**: single-use Gemini Live tokens, temporary Qwen Live credentials, GPT-Live sessions on the host's ChatGPT subscription or API key, Grok Live relayed with the host's xAI sign-in, Local Live and Classic voice through your own speech server, voice web lookups, memory and personality for voice, saved call transcripts, and your dictation words and corrections, which Hermes' own speech to text reads on every recording.
- **Apple Watch**: short-lived grants that let a Watch call run lookups and Hermes jobs, answer what Hermes waits on in a call from Hermes, and stream GPT-Live, Grok and Local Live audio, through the relay, sealed end to end.
- **Phone data the user opts into**: Apple Health, location, maps, calendar, reminders, Focus, phone status, contacts, alarms and the Shortcuts Hermes may run, sent by the phone straight to this host and sealed end to end, with the `conduit_health`, `conduit_location`, `conduit_maps`, `conduit_calendar`, `conduit_phone` and `conduit_contacts` tools for the agent, and events from the user's Shortcuts automations through `conduit_inbox`.
- **Conduit extras**: rich cards and on-screen cards during calls, Artifacts and the chat's Folder, Pages Hermes publishes and keeps updating (`conduit_page_publish`), group pictures, chat takeover, cron notification settings, Conduit settings the agent can change, and one-tap pairing and updates from the app.

Every route sits behind the Hermes dashboard's own auth. The plugin holds no Apple Push Notification service key and no dashboard credentials: Apple credentials stay on the push relay, so self-hosted users never need to copy a shared signing key onto their gateway, and provider keys and sign-ins never leave this host. What each party can see is in the [privacy policy](https://kaishi00.github.io/hermes-conduit-notifier/privacy/).

**New to workstreams?** [Understanding Bot Mode](https://github.com/kaishi00/hermes-conduit/blob/main/docs/UNDERSTANDING_BOT_MODE.md) explains what they are, how they differ from Hermes' own delegation, and when to use which.

## Install

Run these commands on the machine where Hermes is installed:

```bash
hermes plugins install kaishi00/hermes-conduit-notifier --enable
hermes gateway restart
```

The plugin follows the current Hermes release, and every change is checked
against Hermes' own install scan. A Hermes from before v0.21.6 (the
date-numbered releases, v2026.9.24 and older) has an older scan that reads
the plugin's test fixtures as live code, and it refuses the install as
dangerous or asks you to confirm it. Run `hermes update` first, then install.

An update from Conduit that the scan holds for confirmation (a caution
verdict) shows the scan's top findings and an Update Anyway button, which
accepts that verdict for this update only. A dangerous verdict can't be
accepted: update Hermes on the host, then update the plugin again.

In Hermes Conduit, open **Settings > Notifications**, enable notifications, and create a pairing code. Claim it from the matching Hermes profile:

```bash
hermes conduit-push pair XXXXX-XXXXX
```

Pair additional profiles independently. Turn the plugin on for the profile,
restart the main gateway, whose copy of the plugin links the profile to it,
then restart the profile's own gateway if it runs one, so its chats load it:

```bash
hermes -p coder plugins enable conduit_push
hermes gateway restart
hermes -p coder gateway restart
hermes -p coder conduit-push pair YYYYY-YYYYY
```

`plugins enable` finds only a plugin in the profile's own `plugins/` folder.
A profile made without `--clone` has none until the dashboard links it, which
it does only for a profile that turned the plugin on, so for such a profile
add `conduit_push` to `plugins.enabled` in its `config.yaml` instead (and take it
out of `plugins.disabled` if it is there), then
restart as above. Until then Hermes answers that profile's plugin requests
with "Plugin not found", and Conduit says so on the screen that asked.

Conduit can do this for you (plugin 0.181.0+): a bot made with Conduit's New
Bot gets the plugin turned on, and Edit Bot shows Turn On for a bot that has
it off. The dashboard links the profile to the main install and runs `hermes
-p <name> plugins enable conduit_push` for it (`POST
/api/plugins/conduit_push/profiles/plugin`). Hermes' enable has the running
gateway load the plugin, so no restart is needed.

A profile's chats load plugins from that profile's own `plugins/` folder
only, so with plugin 0.122.2+ the dashboard links every profile that turns
the plugin on (lists it in `plugins.enabled`; a config with no list turns no
plugin on, and its profile is left alone) to the main install
(`~/.hermes/plugins/conduit_push`) when it
starts, and again when Conduit updates the plugin; the main gateway does
the same when it loads the plugin. Every profile then runs the version you
updated to. A profile with its own gateway runs it once that gateway
restarts, and until then may fail or mix versions, so restart it after an
update. As the profile's folder is a link, `hermes -p <name> plugins remove
conduit_push` removes only the link, and `plugins update` updates the main
install. A copy a profile had of its own (`hermes profile
create --clone` copies the plugins folder) is moved to the profile's
`plugins-backup/` folder, never deleted, unless it's newer than the main
install, which leaves the profile alone. Where the host can't make a link,
the main install is copied in instead and replaced at the next update.

### A host that manages the plugin (plugin 0.146.0+)

When something other than Conduit installs and upgrades the plugin (an image
that bakes a pinned version, a configuration manager), set
`CONDUIT_PUSH_MANAGED` in the dashboard's environment: `1` (or `true`, `yes`, `on`)
for a plain "managed", or a short text naming who manages it, such as
`CONDUIT_PUSH_MANAGED="Family farm"`. The capabilities route then reports
`"managed": true` (and `"managed_by"` for a text), Conduit asks nobody to
update the plugin on that host and says who keeps it up to date, and
`POST /self/update` pulls nothing: it answers 409, or, when the copy the host
put on disk waits for its restart (plugin 0.147.2+), runs only the gateway's
and the dashboard's restarts, as an update would. `POST /self/restart` and
`POST /self/gateway-work/restart-now` also run only when the host's new copy
awaits restart (otherwise 409), and profile plugin linking/enabling
(`POST /profiles/plugin` and startup profile sweeps) are refused on a managed
host. Hermes' own managed mode (`HERMES_MANAGED` / `.managed`) is treated as
managed the same way as `CONDUIT_PUSH_MANAGED`.
Leave it unset (or `0`) for a plugin you update from Conduit.

### A host without direct internet access (plugin 0.172.0+)

On a network where only this plugin should reach the internet, set
`CONDUIT_PUSH_PROXY` in the gateway's and the dashboard's environment to an
HTTP proxy and restart them, such as `CONDUIT_PUSH_PROXY=http://proxy.internal:3128` (an
`https://` proxy and a `user:password@` in the URL work too). The plugin's
own HTTPS and WSS traffic then goes through it: the relay (notifications,
calls, Lock Screen progress, pairing), the Watch's relay socket, the rooms
mailbox, Apple Maps lookups, and the voice providers the host calls (Gemini,
Qwen, GPT-Live, Grok, an `https://` Local Live front model or `wss://`
speech server). The rest of Hermes doesn't use it, unlike a process-wide
`HTTPS_PROXY`, which the plugin also follows when this is unset.

Plain HTTP and WS never go through it (loopback, a LAN or Tailscale
pairing claim, a speech server on your LAN), and a host named in `NO_PROXY`
is reached directly. SOCKS proxies aren't supported; most proxy clients also
offer an HTTP port. A value that isn't an `http://` or `https://` proxy URL
is ignored with a warning in the log, and
`hermes conduit-push status` shows the proxy in use (without its password)
or why it was ignored. WSS through the proxy needs websockets 15 or newer
in Hermes' environment; when `CONDUIT_PUSH_PROXY` is set to a valid proxy URL
on an older `websockets` (or if `push_proxy.py` cannot be loaded), proxied
HTTPS/WSS connections fail closed rather than bypassing the proxy. Proposed by aminrpg (#746).

### Pinning the relays a host uses (plugin 0.199.2+)

A host whose egress allows only known relays can say so with
`CONDUIT_RELAY_ALLOWLIST` in the gateway's and the dashboard's environment:
relay origins separated by commas or spaces, such as
`CONDUIT_RELAY_ALLOWLIST=https://push.milim.dev`. Pairing from Conduit,
`hermes conduit-push pair` and every request that carries the relay
credential then go only to those origins (scheme, host and port), and a
relay the claim answers with that isn't on the list isn't saved. A
self-hosted relay paired over the LAN needs both its LAN address and its
HTTPS `PUBLIC_URL` on the list. A value with no valid origin allows none.
Unset, any relay works as before. Suggested by malaiwah (#156).

Pairing codes expire after ten minutes and can only be claimed once.

With plugin 0.24+ Conduit pairs the active dashboard's profile by itself: it
creates the code and hands it to `POST /api/plugins/conduit_push/pair?profile=`
over your signed-in dashboard connection (see [Pairing from Conduit](#pairing-from-conduit-plugin-024)).

## Manage the pairing

```bash
# Show status without printing the credential
hermes conduit-push status

# Send a local test event through the relay
hermes conduit-push test

# Redact chat text from pushes (see Privacy and security)
hermes conduit-push redact on

# Revoke this profile's credentials, on every device it notifies
hermes conduit-push unpair
```

Update the plugin and restart Hermes:

```bash
hermes plugins update conduit_push
hermes gateway restart
```

The dashboard imports the plugin's routes once, so restart the dashboard as
well (or let Conduit do it: Settings > Conduit plugin > Update runs Hermes' own
plugin update, the gateway restart and [the dashboard restart](#updating-from-conduit-plugin-024)).

### On the Hermes dashboard (plugin 0.74+)

The dashboard's Sessions page shows a Conduit card at the top, once Conduit
has used this host. Hermes' own Connected Platforms card lists only the
gateway's messaging adapters (Matrix, the API server), and Conduit talks to
the dashboard instead, so it gets its own card:

- **App**: Connected while a Conduit gateway socket that opened a chat is
  open, or within 5 minutes of Conduit's last request to this plugin; Idle
  after that, with when it was last seen.
- **Push notifications**: Delivering (with the last push's time), Failing
  (with a short reason: the relay unreachable, its answer, a certificate),
  Refused or Blocked (the same marks `status` reports), Paired with nothing
  sent yet, or Not paired.
- **Conduit on iPhone** and **Conduit for desktop** (plugin 0.207+): whether
  each app has reached this host, on any profile, with a link to get the one
  that hasn't. Listed once an app that names itself (`X-Conduit-Platform:
  ios` or `desktop`, beside `X-Conduit-Client`) has connected, since older
  builds don't say which they are. Each app reads the same record to point
  you to the other once, only when the other has never reached this host.

It reads `GET /api/plugins/conduit_push/link-status` every 30 seconds. The
times live in `conduit-link-status.json` in the profile's Hermes home, written
at most once a minute each; which apps reached the host is kept in the root
Hermes home's copy. It holds no credential, relay address or device name.

## Events

The plugin currently emits notifications for:

- approval needed
- clarification or other input needed
- response ready, once the turn has ended: a turn that failed sends only its failure notice, not Hermes' error text as a reply (plugin 0.35+)
- failed turns
- completed background tasks: a delegated task that ends while the turn that started it is still running is part of that turn's reply and sends nothing of its own (plugin 0.35+)
- notification clears: a content-free signal that a chat's completion notification, or a waiting notification, was read or answered on another device (relay 0.35+, capability `notifications-clear`; see [Cleared on every device](#cleared-on-every-device-relay-035))
- calendar and reminder changes Hermes asks your phone to make (see [Calendar, Reminders, Focus and phone status](#calendar-reminders-focus-and-phone-status-from-conduit-plugin-027)): a notification to approve, or a silent wake for adds you let Hermes make without asking
- call requests: a job you asked to be called about has ended, Hermes asked to call you, or (alert calls) Hermes has waited a minute on your approval or answer, or a turn failed (see [Hermes calls you](#hermes-calls-you-plugin-013))
- room invites, to a Conduit that shows them: someone you've linked invited you to a room (plugin 0.105+, relay 0.21+; see [Rooms with people you've linked](#rooms-with-people-youve-linked-plugin-089)). Your agents' turns in a room someone else hosts send no reply or failure notification, since the room shows them. In a room this Hermes hosts, a turn's reply, failure, finished background task and approval open the room, titled with its name, not the bot's hidden chat there (plugin 0.150.1+), and a lead's pick of who answers sends nothing. A room where a lead picks who answers can push only the lead's replies (Group Settings in Conduit): the other members' replies stay in the room, while their approvals, questions and failed turns still push.

A turn in a session Hermes doesn't list as a conversation sends no reply, failure or background-task notification and shows no Lock Screen progress (plugin 0.153.7+): a script's `hermes chat --source tool`, a one-shot `hermes chat -q` or `-z`, and a Kanban worker. Their answers go to whoever ran them, and Conduit's chat lists hide those sessions. An approval or question from one still notifies, and so do a call you asked for and a notification the run wrote with `conduit_notify`.

A fork of a chat never notifies as the chat (plugin 0.119.1+): Conduit's predictions (`/predict`), a step summary's `/btw` and the self-improvement review each answer from a fork that runs under the chat's session id, and on a Hermes that runs plugin hooks for forks (0.21 among them) the plugin keeps the fork's answer from going out as a reply and off the chat's Live Activity. An exact `[Silent]` assistant response does not emit a completion notification. Reply and task bodies are sent as plain text: Markdown fences, emphasis, headings, link targets and table rules are dropped (plugin 0.35+). No notification shows a file's path on the host (plugin 0.71.2+): a `MEDIA:` tag in a reply, a question, an approval, a call or a phone change, and in the answer card or call screen that comes with it, reads as 📎 and the file's name, or its type (`📎 PPTX`) when the name is only a hash, and `[[audio_as_voice]]` and `[[as_document]]` are dropped. A page the reply writes in HTML (a line starting with `<div>`, `<table>`, `<svg>` and the like, which Conduit draws in a page card) reads as `🗂 Page`, and the reply's other tags are dropped. A Hermes Desktop directive reads the same way (plugin 0.120.4+): a page shown with `::preview{file="…"}` as its file, and a Desktop plugin's card, such as hermes-rich-ui's `::richui{id="…"}`, as `🗂 hermes-rich-ui card`. Code in a reply's fenced block stays as written.

### Cron runs (plugin 0.33+)

A cron run notifies like any other turn, with two exceptions:

- A run whose reply is Hermes' cron silence marker doesn't notify, by the same rule Hermes uses to skip delivering it: `[SILENT]` (or `SILENT` / `NO_REPLY`) as the whole reply, on its own first or last line, or opening the reply (`[SILENT] No changes since yesterday`). A marker mid-sentence is real content and still notifies.
- You can turn a job's notifications off in Conduit's Cron tab. Its runs then send no reply or failure notification (and no automatic alert call; a call you asked for on the job still rings). The muted job ids live in the profile's `conduit-cron.json`; `GET /api/plugins/conduit_push/cron/notifications` lists them (`{"ok": true, "muted": [...], "act": [...], "shows_reports": true}`) and `PUT` with `{"job_id": "...", "notify": false}` changes one. Capability `cron-notifications`.

The plugin tells a cron run by its task id (`cron:<job id>:…`) or its classic session id (`cron_<job id>_<date>_<time>`).

Each run's own turn records what became of its notification, kept 30 days (the newest 500 runs) in the profile's `conduit-cron-push.json`, with no message text, credentials or device names. `GET /api/plugins/conduit_push/cron/push-outcomes?job_id=<id>` lists them newest first (capability `cron-push-outcomes`; leave out `job_id` for every job's), and Conduit shows them in the job's Run history. Each row names its run by `execution_id` (the run record's `cron_execution_id`, the `<execution>` in its task id) and `session_id`, and says:

- `outcome`: `delivered` (the relay handed it to Apple for at least one paired device, which doesn't mean it was seen), `muted` (held back on purpose), `failed` (a technical failure on every device), `uncertain` (it may have arrived), or `pending` while a device's retries run. `final` is true once every device's retries have ended. Across devices, delivered wins, then pending, uncertain, muted, and failed last, so `failed` means no device got it or may have.
- `reason`: one word, or null. Muted: `job_muted`, `nothing_to_report` (the silence marker), `chat_muted`, `on_screen`, `source_off`, `device_preferences`, `warnings_off`, `held_back` (another of the plugin's rules held it). Failed: `unreachable`, `relay_refused:<status>[:<word>]`, `relay_forgot_host`, `blocked_before_relay`, `clock_ahead`, `certificate`, `paused_after_refusal`, `unpaired`, `paired_again`, `relay_not_ready`, `no_chat_to_open`, `plugin_stopped` (the plugin was unloaded first), `queue_full`, `error` (anything else). Uncertain: `timed_out` (an attempt timed out after the request went out, even if a later one was refused), `host_stopped` (the process ended before its retries did), `call` (a call rang in its place), `unfinished` (the push was built but never reached a device's queue), `bot_chat` / `bot_chat_turn` (a run delivered to a Bot Chat: the note's push replaces this once it goes; when the bot acts on the report, its own reply is the notification, which the plugin can't tie to the run).
- `devices`: how many devices came to each outcome.

The newest push of a run is its outcome: a run whose turn failed after its reply was written reports its failure notice's push.

### Cron jobs delivered to a Bot Chat

Hermes delivers a job set to `deliver: bot-chat` (or `bot-chat:<profile>`) as a turn: the bot reads the report, acts on what needs action and summarizes it, a model call every run. With the plugin, such a job **just shows its report** in that bot's Bot Chat instead: it's written into the chat as a note, the way Hermes writes a cron result into a local chat, with no turn and no model call, and the bot sees it as context on its next turn. Pick **Let the bot act on it** for a job in Conduit's job editor to keep Hermes' turn for it. The choice is kept in the job's profile's `conduit-cron.json` beside the muted jobs: `GET /api/plugins/conduit_push/cron/notifications` lists the jobs that let the bot act under `act`, and `PUT` with `{"job_id": "...", "act": true}` changes one. Capability `cron-bot-chat-reports`; the route's `shows_reports` says whether this Hermes can write the note (Hermes v0.22.5 can't, its canary from late October can), and without it every job keeps Hermes' turn and Conduit offers no choice. A report shows only in a Bot Chat that exists. A run delivered to this profile's Bot Chat notifies once (plugin 0.195.5+): the note's push, titled `Cron job "<name>"`, opens the Bot Chat and takes the place of the run chat's reply or failure push (for a job the bot acts on, the Bot Chat's own reply is the notification). Only the run's own turn stands down: a question you ask in the run's chat afterwards notifies like any reply. A report that couldn't be written into the Bot Chat (none yet, or its owner kept refusing for a minute) still notifies, with a push that opens the run's own chat, or the Bot Chat when the run ended in another process than the one delivering it; with neither chat to open, nothing is sent. A picture or file the report delivers on a line of its own (`MEDIA:/path`) is written as `@image:/path` or `@file:/path`, which Hermes Desktop and Conduit show in a note as the picture or the file, and the Artifacts list shows as the run's deliveries; a tag inside a sentence or in a code block stays as written.

### Connector events in a Bot Chat

An email, a Slack mention or a message on any other platform Hermes serves opens a chat of its own there. With a rule for the bot (Conduit's Edit Bot > Events, or ask the bot: it keeps them with its `conduit_event_routes` tool), a matching one also reaches the bot's Bot Chat. A rule names its source (`email`, `slack`, `telegram`, `discord` and the rest) and, optionally, senders (an address, a user id or name, or `@domain.com`), chats (a channel or chat by name or id) and words (any of them in the text). The first rule a message matches wins. **Notice**, the default, writes it into the Bot Chat as a note with no turn and no model call, and sends a push that opens the Bot Chat; **Wake** starts a Bot Chat turn on it through Hermes' own delivery, so the reply is in that chat (a muted Bot Chat, a bot that isn't running, or a turn Hermes refuses, gets the notice instead). The note names the rule, the source, the sender and the subject or first line, says the words are outside content, not yours and no approval to act, and fences them as the sender's data: the subject and the first 500 characters, or up to 4,000 with **The message too**. The message's own chat keeps running unless the rule says **Bot Chat only**, which skips its turn so nobody there gets a reply (not while the bot has no Bot Chat yet or the rule is past its hour's limit: then the message's own chat answers it as usual). Only messages Hermes admitted reach a rule (an unknown sender's never do); a bot's own posts, Bot Chats, the terminal and the API never do. A rule for `webhook` brings a webhook route's deliveries (a signed Linear or GitHub webhook, an MCP event subscription), filtered by route and by event type (`Issue`, `pull_request`, or with its action, `Issue.create`): the note names the route (an MCP subscription's server), the event, its title and its link, from the payload Hermes hands `pre_gateway_dispatch` just before (the plugin only reads it there, and never changes or drops a delivery). Only routes that start an agent run reach a rule (not a `deliver_only` or `cron_job` one), each for the profile it serves (`profile`, else `default`, which is where MCP event subscriptions go); the route list rides in the answer as `webhook_routes`, and the bot's tool lists them with `routes`. **Bot Chat only** skips the route's own run. A message Hermes hands over twice reaches the Bot Chat once, and a rule hands over at most 20 an hour, saying once in the Bot Chat when it holds the rest. Each rule's log (`GET /api/plugins/conduit_push/event-routes`, the last 50 matched events, never an unmatched one) says whether each was delivered, queued, held, blocked or failed; `POST` adds a rule, `PATCH /event-routes/<id>` changes one and `DELETE` removes it. The rules live in the bot's profile, in `conduit-event-routes.json`, and Hermes' own platform config is never touched. Capability `event-routes`; the route's `supported` says whether this Hermes' gateway can fire them (the `post_gateway_admission` hook, Hermes v1.0+).

Beside notifications, the plugin keeps a Live Activity up to date while a turn you sent from Conduit runs (see [Lock Screen progress](#lock-screen-progress-plugin-032)).

Each notification is titled with the session's title when it has one (for example a Telegram topic name), so you can tell which chat it came from: a reply shows the session title, and the others prefix it (`Approval needed · Infra`). A Conduit Bot Chat, whose title is always `Bot Chat`, is titled with its bot's name instead, as Conduit's Bots list shows it (its Bot Mode title, else its display name, else its profile id capitalized, and Hermes for the main bot), so you can tell which bot replied. Conduit shows a name you gave the main bot on the phone instead. Every push also carries that name, so a call from the bot names it too. Untitled sessions keep the generic copy. Plugin 0.211+ also says where the chat lives, ahead of its title: the scheduled job a run belongs to (`Daily digest`, before Hermes titles the run), the workstream a Bot Chat's answer to a work update is about (`W3 · Fix the export`), or the project the chat's folder is in (`Conduit · Fix the login bug`: a project made in Hermes, else the git repository's folder name). How much shows is Conduit's Settings > Notifications > Show in notifications: Generic shows neither the title nor the text, Chat names (the default when you first turn notifications on; an older setup on Generic stays Generic) shows the session's title, where it lives and the profile without Hermes' words, and Full previews shows them and the text, with the profile as the subtitle. `redact on` or end-to-end encryption keeps the title from reaching the relay.

Hermes can write a reply's notification itself with the `conduit_notify` tool (plugin 0.112+), when you asked to be told something is done or a scheduled job reports: a title of a few words and a sentence or two, sent instead of the reply's opening when the turn ends (plugin 0.177.30+ shortens a title past 60 characters or text past 300 with "…" rather than refusing it). It sends no push of its own, so the turn still sends one, under the same settings, and a reply that sends none (`[SILENT]`, a muted job, a Bot Chat's answer to a work update that only says a workstream waits on you) sends none with it. A turn that ends with only a routine progress update while Hermes keeps working can send none too (plugin 0.231+): Hermes calls `conduit_notify` with `progress_only` as the turn's last tool call, and the reply still shows in the chat. An answer, a question, an approval or a failure always notifies, and a turn Hermes doesn't mark notifies as before. The title rides as `headline`, sealed with the rest, and Conduit shows it only with Full previews; Chat names and Generic never show it. To update a notification instead of adding another ("Report in progress", later "Report ready"), Hermes gives both the same `key` (plugin 0.123+): the profile's chats and scheduled jobs share it, and `quiet` sends the update without a sound or banner (relay 0.26+). Each scheduled job also keeps one notification of its own, so a new run replaces the last one. A chat keeps one notification for its replies too, also after Hermes compresses it into a new session: the push names the chat's first session as `chat` (plugin 0.218.1+, relay 0.28.9+), and the phone replaces by that.

An approval's notification can be answered without opening Conduit (plugin 0.216+ and a Conduit build that offers it): with end-to-end encryption on and Show in notifications on Full previews, touch and hold it to see the command Hermes wants to run, then Approve (once, after unlocking the phone) or Deny. The command rides only in the sealed push, never in a plaintext one or with `redact on`, and Approve names it by its SHA-256: this profile passes the answer on (`POST /waiting/approval`) only while Hermes still waits on that exact command in that chat, whether or not alert calls are on. A command longer than 600 characters, or one that doesn't fit the push, isn't shown, and its notification offers Deny and Review only, as every approval's does without encryption, with `redact on` or below Full previews (on a pairing without encryption, from relay 0.28.6). Review opens the approval in its chat.

A reply's notification says up to 1,000 characters of it (touch and hold it to read them all), 500 when a sealed push or the relay's plain copy can't fit more, and offers Reply: type or dictate, Send, and Conduit opens that chat and sends your words there as if typed (a turn still running gets them as the next one). Not on a group room's reply, whose words would reach every agent in it. Every other notification says up to 500.

The iOS app controls which categories are enabled, how much a notification shows, whether completion sounds play, whether approval and input-needed notifications play a sound (on by default), and which sound they play: iOS's own, or one of the six tones Conduit ships (Settings > Notifications > Notification sound; relay 0.32+ names it in each push, and a sealed push plays it on any relay).

## Privacy and security

- Pairing creates a revocable, profile-scoped credential.
- The credential is stored in the profile-aware Hermes home as `conduit-push.json` with mode `0600` on supported systems.
- Authorization credentials are never written to logs or printed by `status`.
- Hook callbacks enqueue bounded events; HTTPS delivery runs on a background worker and does not block the agent loop. Two waits are bounded instead (plugin 0.81.2+), for a process that exits right after its turn, such as a restart-safe cron job's worker: a turn end that sends a call request waits up to 3 seconds for it to reach the relay, and the process's exit waits up to 3 seconds for queued notifications and up to 10 for call requests still retrying (call requests first, so a fallback push they queue is among those notifications).
- A delivery that fails on the way (no connection, a timeout, `408`, `429` or a `5xx` from the relay) is sent again with the same event ID after 1, 2 and 4 seconds, for at most about 30 seconds per event; the relay drops the repeats it already accepted. One thread delivers the queue (up to 256 events, one per device a profile notifies), approvals and questions ahead of everything else, so they don't wait behind retries of finished-turn notices (plugin 0.177.15+). A queued event goes out only under the pairing that accepted it: pairing again drops what was queued before, and a key rotation doesn't. A sealed push the relay refuses as `e2e_clock_ahead` (this host's clock more than an hour ahead of the relay's) is sealed again once by the relay's clock, which that refusal's `Date` gives it. Other refusals are not retried. A `401` means the relay no longer knows this gateway (Conduit removed it, or the relay lost its data): the pairing is kept, and `status` says to pair again from Conduit until a delivery is accepted again. A `401` or `403` also parks notifications for that pairing (plugin 0.55.1+): events are dropped for 1 minute, doubling with each refusal in a row up to 30 minutes, then the next event goes out as the probe and an accepted one (or an accepted `test`) ends the pause; a clarify question asked meanwhile uses the native prompt at once (Live Activity reports pause 30 minutes on their own). A `403` with no JSON body comes from something in front of the relay (a firewall or rate limiter) blocking this host's address: `status` says so instead of telling you to pair again, since a pairing claim meets the same block, and Conduit's pairing status reports it as `relay_blocked`.
- Disabling or reloading the plugin (on a Hermes with plugin unload callbacks) stops its background work: notifications still queued and replies waiting for their turn's end are dropped, the delivery and Lock Screen threads end, and a call held until your call ends is kept for the next load instead of going out.
- The health, location, maps, calendar, phone, contacts, calls, display and inbox (`conduit_inbox`) tools refuse delegated subagents, including one whose session id a compaction replaced (`compression.in_place: false`): the plugin asks Hermes' delegation flag (Hermes 0.22+) and follows the compaction links in Hermes' session store back to the subagent it was (plugin 0.51.6+).
- Event titles and bodies are length-limited before delivery.
- Lock Screen previews are disabled by default in Hermes Conduit.
- **End-to-end encryption** (plugin 0.5+, relay 0.5+, a Conduit build with encrypted notifications): Conduit creates a secret for each pairing on the phone and hands it to this profile over your Hermes dashboard connection, so it never passes through the relay. From then on every notification's title, body, profile (and the bot's name), session and decision card is sealed with it (ChaCha20-Poly1305, keys derived with HKDF-SHA256), the phone decrypts it in a Notification Service Extension, and clarify answers come back sealed for this profile. The relay and APNs see only routing data: the event type, opaque ids, a keyed thread token and timing. Each sealed notification carries when it was sealed, and the phone opens one for a day; dated more than an hour ahead of the phone, it shows only generic text. A host whose clock runs ahead of the relay's seals by the relay's clock instead (plugin 0.127.5+, relay 0.26.1+), which the relay's answers give it, and logs how far off it is; set the host's time (NTP) to fix it. A pairing that has a key never sends plaintext content again, and only accepts clarify answers sealed by the phone: an answer it refuses ends the question at once, and Hermes is told the refused answer didn't count, so it can ask again; a form's other answers that the phone did seal still stand (plugin 0.177.32+). `hermes conduit-push status` shows whether it's on; Conduit turns it on by itself when it connects to this host. Run `hermes conduit-push test --corrupt` to check that the phone shows only generic text for a push it can't verify. The secret is only as private in transit as your dashboard connection (HTTPS or a private tunnel is recommended). Keys rotate (plugin 0.71+ and a Conduit build that rotates): Conduit hands over a new secret when the key is 30 days old (7 days with plugin 0.72+), when you tap Rotate in Conduit's Settings > Notifications, or after `hermes conduit-push e2e rotate` on this host, the next time it connects to the dashboard. Pushes are sealed with the new key at once; the old one still opens clarify answers for 7 days, so nothing in flight is lost. For a key that may have leaked, `hermes conduit-push e2e rotate --now` skips that overlap; the current key still seals notifications until Conduit next connects, so `hermes conduit-push unpair` is the way to cut it off at once. A key copied from a backup then stops opening new notifications, though it can still open ones captured while it was in use. From plugin 0.72 Conduit rotates inline instead, every 7 days (`POST /e2e/rotate`): its request, sealed with the current key, carries a fresh X25519 share and, on iOS 26 and later, an ML-KEM-768 encapsulation key; this profile answers with its share and the ML-KEM ciphertext, and both derive the new secret from the exchange mixed with the old secret (HKDF-SHA256). The new secret never crosses the dashboard connection, so only a pairing's first key depends on it, and with ML-KEM even a recording of that first handover can't open notifications after the first rotation. `hermes conduit-push status` says which kind of key is in use. ML-KEM needs `cryptography` with ML-KEM support (version 47 or later, built against OpenSSL 3.5); without it the profile offers X25519 only. To make the first handover quantum-safe too, let your HTTPS front end offer the hybrid TLS group X25519MLKEM768 (nginx 1.25+ with OpenSSL 3.5+: `ssl_ecdh_curve X25519MLKEM768:X25519:secp256r1:secp384r1;`); iOS 26 uses it automatically.
- `hermes conduit-push redact on` keeps chat content from leaving the gateway: events carry no title or body text, approval cards say "Hermes needs your approval. Open Conduit for details." and carry no command (so their notifications offer no Approve), and clarify cards replace question text with generic copy and omit clarify choice labels so chat text never transits the relay. The routing fields needed to recover the card stay (session key or request id, question ids, and for approvals the fixed `once`/`session`/`always`/`deny` vocabulary), and opening Conduit shows the full unredacted card locally. `status` shows the current setting; `redact off` restores full content, including for events still waiting in the local delivery queue.

- Besides notifications, the relay carries call pushes (sealed like notifications, except the "stopped ringing" notice), Lock Screen progress (phase, a tool category from a fixed list, tool count and context percentage, never chat text; `redact on` drops the category), Apple Watch grants and audio (sealed per call), the one-time codes that prove a phone holds its APNs token, and short-lived Apple Maps tokens for the host maps engine (the relay never sees the lookups). Health, location, calendar, phone and contacts data never pass through it.

The public relay URL is part of the client protocol. APNs signing material (the `.p8` key) is never committed — see the relay directory below for how to deploy your own.

## Push relay

The push relay is the server component that receives events from Hermes gateways and delivers them to iOS devices via APNs. The source lives in [`relay/`](relay/).

**Architecture:** Hermes plugin → HTTPS → relay → APNs → Conduit app

The relay handles device registration, pairing codes, per-installation preferences, rate limiting, and idempotent event delivery. It uses only the Node.js standard library (no npm dependencies).

### Self-hosting

**A self-hosted relay only works with a Conduit build you sign yourself.** APNs only accepts notifications for the App Store app (`com.milim.relay`) when they are signed with a key from its developer team, so a relay running anyone else's key can't reach the App Store build, even if you enter its address under Settings > Notifications > Push relay. To self-host end to end you need your own Apple Developer account, a build of [Hermes Conduit](https://github.com/kaishi00/hermes-conduit) under your own bundle id, and an APNs key for that bundle id in the relay below (`APNS_TOPIC` must be your bundle id). If you only want the relay operator to stop seeing your content, you don't need to self-host: with end-to-end encryption on (see Privacy and security) the shared relay only sees routing data.

```shell
cd relay/deploy

# 1. Copy and fill in environment
cp .env.example .env
# Edit .env with your PUBLIC_URL and Apple developer credentials

# 2. Place your APNs signing key
mkdir -p secrets
cp /path/to/AuthKey_XXXXXX.p8 secrets/apns-production.p8

# 3. Create the data directory, owned by the image's node user (uid 1000)
mkdir -p data
sudo chown 1000:1000 data

# 4. Build and run
docker compose up -d
```

Skip step 3 and Docker creates `data/` owned by root on a Linux host. The relay runs as `node`, can't write there, and exits at startup naming the directory. Docker Desktop on macOS maps ownership through its file sharing, which hides this.

The relay listens on port 9120. Put it behind an HTTPS reverse proxy (the relay validates that `PUBLIC_URL` uses HTTPS). If the proxy sends `X-Forwarded-For`, set `TRUST_PROXY` to the number of proxies in front of the relay (`1` for one): the relay rate-limits by the address the outermost trusted proxy appended, never by an entry the client sent itself. That holds only when every request comes through the proxy, so don't publish port 9120 or share its network with anything else. `APNS_MODE`, `APNS_CAPTURE_PATH` and `APNS_VOIP_FAILURE` are test settings; a relay refuses to start with them.

The plugin sends relay credentials only over HTTPS with a trusted certificate (plain HTTP only to the same machine), and never follows a redirect. You can pair over plain HTTP against a LAN or Tailscale address, for example `hermes conduit-push pair XXXXX-XXXXX --relay-url http://100.x.y.z:9120`: the relay answers with its HTTPS `PUBLIC_URL`, and the plugin saves and uses that from then on. Pair that way only on a network you trust: whatever answers on that address chooses the HTTPS relay this host uses from then on.

**What stays secret:**

| File | Contents | Gitignored |
|------|----------|------------|
| `.env` | APNs key ID, team ID, topic, public URL | Yes |
| `secrets/*.p8` | Apple Push Notification signing key | Yes |
| `data/relay.json` | Installation records, gateway credentials | Yes |
| `data/crash-reports/` | Crash and freeze reports testers sent | Yes |

See [`relay/deploy/.env.example`](relay/deploy/.env.example) for all required environment variables.

Check retained installation capacity without changing the data file. From the
repository root, pass the mounted JSON path directly:

```shell
node relay/src/storage-status.mjs relay/deploy/data/relay.json
```

Or, from `relay/deploy`, inspect the running Compose service:

```shell
docker compose exec conduit-push npm run --silent storage:status
```

The command prints only total, active, inactive, and maximum installation
counts. Inactive installations remain in the store and still consume slots:
automatic APNs deactivation and repeated uninstall/reinstall cycles count
toward the installation limit (50,000 by default, `RELAY_MAX_INSTALLATIONS`),
which the printed maximum reflects. Review counts before scheduling offline data
maintenance. `DELETE /v1/installations/:id` deactivates an installation and
does not free its slot right away. When the relay is full, a new
registration takes the slot of the longest-inactive installation (with its
pairing codes and parked decisions): an inactive installation can never be
used again, since its credential no longer authenticates and its hosts'
events are refused. Only a relay full of active installations refuses new
ones.

### Crash and freeze reports

After Conduit crashes or freezes, iOS hands it a MetricKit diagnostic on the
next launch, and Conduit asks the user once whether to send it. Send posts
the diagnostic (call stacks, exception and termination codes, version, build,
iOS version and device model; never an exception's message text) to
`POST /v1/crash-reports` on the developer's relay (`push.milim.dev`), even
when the user's notifications use another relay. A report can also carry a
chat trace (relay 0.25+): the lines Conduit's chat screen recorded just
before (sizes, offsets, row counts and what moved the chat; never message
text), at most 2,000 lines of at most 160 characters, each only letters,
digits, spaces and `()._,:;+=<>/#%[]-`. A user who sees a chat jump or stop
responding sends the trace on its own from Settings > Connection >
Diagnostics & logs (kind `chat`), and the trace says what saved it: `jump`,
`stall`, `storm`, `rebuild`, `blank` (rows on screen that no cell drew, relay 0.27+) or
`manual`. The relay answers a post whose trace it kept with `"trace": true`, so the app deletes its copy only then. A post holds at most 1,000,000
characters, and the relay keeps only the diagnostic keys it names
(metadata codes, exception type and name, stack frames, 512 levels of a
stack), at most 600,000 bytes of them, with the trace, so the folder stays under about 1 GB. The relay keeps each as a file under
`data/crash-reports/`, at most 1,000 and for 90 days, and takes at most 10
an hour from one address and 500 a day in all. The route takes posts from
anyone, so a flood from many addresses can spend the day's 500 or push the
oldest reports past the 1,000; the stacks are what matter, and a crash that
keeps happening comes back. It takes reports only when
`CRASH_REPORTS_TOKEN` (32 characters or more; a shorter one leaves reports
off) is set in `.env`; the same token reads them, in place of `<token>`:

```shell
curl -H "Authorization: Bearer <token>" "$PUBLIC_URL/v1/crash-reports?build=236"
curl -H "Authorization: Bearer <token>" "$PUBLIC_URL/v1/crash-reports/<id>"
```

The list gives each report's id, build, device, kind and `signature`, a hash
of its exception codes and top frames, so reports of one fault group. The
stacks are unsymbolicated MetricKit frames (binary name and offset); match
them to the build's dSYM with `atos`.

For offline reclamation, `storage:prune-inactive` previews the number of
eligible records by default. It removes only installations that have been
inactive and unchanged for at least 30 days, have no gateway credentials,
and have no pairing or pending-decision references. Active, recent, legacy
gateway-bound, and referenced records are preserved; other store sections
are left unchanged. Malformed state causes a generic failure without writes.

From `relay/deploy`, stop every relay writer before previewing or applying:

```shell
docker compose stop conduit-push
docker compose run --rm --no-deps conduit-push npm run --silent storage:prune-inactive
```

Review the counts, then explicitly apply and restart:

```shell
docker compose run --rm --no-deps conduit-push npm run --silent storage:prune-inactive -- --apply --relay-stopped
docker compose start conduit-push
```

The command creates an exclusive, exact-byte `relay.json.backup-*` beside
the data file before atomically replacing it. Backups contain credentials
and private messages: protect them like the original data file. The
`--relay-stopped` flag acknowledges the offline requirement; it does not
stop running writers. A byte comparison detects changes before replacement,
but cannot make concurrent maintenance safe. Preview and zero-eligible runs
create no backup and change no files. For a direct Node invocation, use
`node relay/src/storage-prune-inactive.mjs PATH_TO_RELAY_JSON` and the same
explicit flags when applying. Reclamation is operator-run, never automatic;
gateway-bound inactive records still require separately reviewed maintenance.

### Relay API

| Method | Path | Purpose |
|--------|------|---------|
| GET, HEAD | `/` | Says the relay is up (its version and where the health check is), for a person checking it in a browser |
| GET, HEAD | `/healthz` | Health check |
| GET | `/v1/meta` | The relay's version and capabilities, and with a phone's credential each paired gateway's plugin version and capabilities; a gateway's credential reads only the first two (0.21+), which the plugin checks before sending an event an older relay refuses |
| POST | `/v1/token-challenges` | Push a one-time registration nonce to `device_token` (`bundle_id`, `environment` as for registering); 0.16+ |
| POST | `/v1/installations` | Register a device; `token_proof` carries the pushed nonce (see "Registration proof") |
| PUT | `/v1/installations/:id` | Update device token (a new one needs `token_proof`), PushKit token (`voip_token`, `null` clears it), the paired Apple Watch's PushKit token (`watch_voip_token`, 0.10+), location push token (`location_token`, 0.12+) / preferences |
| DELETE | `/v1/installations/:id` | Deactivate a device |
| DELETE | `/v1/installations/:id/gateways/:gateway_id` | The device drops one of its pairings; Conduit does when a dashboard is removed, so its host is refused (401) whether or not it can be reached; 204 also for one already gone (0.28+, capability `device-gateway-removal`) |
| POST | `/v1/installations/:id/pairings` | Create a pairing code |
| POST | `/v1/pairings/claim` | Claim a pairing code (gateway side) |
| POST | `/v1/events` | Deliver a notification event; a reply's `level` (`passive`, `active` or `time-sensitive`) sets its interruption level (0.20+, capability `push-levels`); `notifications.clear` is a content-free background clear with a 3 s coalesce per installation, 120/hour rate limit and 400 `invalid_clear` (0.35+, capability `notifications-clear`) |
| DELETE | `/v1/gateways/current` | Revoke a gateway credential; `?replaced_by=<installation id>` names the phone a re-pair moved it to, so the Apple Watch's ring follows (0.23+) |
| PUT / DELETE | `/v1/installations/:id/live-activities` | Register (`push_token`, `session_ids`) or remove (`push_token`) the Live Activity the phone started for a chat (0.15+) |
| PUT / DELETE | `/v1/installations/:id/live-activities/start-token` | Keep (`push_token`, optional `language`) or remove the phone's ActivityKit push-to-start token, for cards of turns sent from another device (0.30+) |
| POST | `/v1/live-activity` | Report a running turn's progress (`session_id`, `state`, optional `end`, optional `start` with `sealed` and `started_ago` for a turn sent from another device, 0.30+); answers `tracked` (gateway side, 0.15+) |
| POST | `/v1/watch-tools/grants` | Open a Watch tool grant for one call (gateway side) |
| GET | `/v1/watch-tools/grants/:id/calls` | Long-poll for the grant's Watch tool calls (gateway side) |
| POST | `/v1/watch-tools/grants/:id/results/:rid` | Answer one Watch tool call (gateway side) |
| POST | `/v1/watch-tools/grants/:id/calls` | A Watch tool call, held open until the gateway answers (Watch side, the grant's relay key) |
| DELETE | `/v1/watch-tools/grants/:id` | Close a grant (either side; always 204, so a wrong key learns nothing) |
| GET (WebSocket) | `/v1/watch-audio/:id/host` | The gateway's side of a Watch call's audio (a grant opened with `audio: true`) |
| GET (WebSocket) | `/v1/watch-audio/:id/watch` | The Watch's side of it (the grant's relay key) |
| POST | `/v1/rings/:id/settled` | The phone or the Watch answered or declined a call that rings on both (0.10+; the ring's token from the call push). A computer may also settle `by: "computer"` with outcome `answered` or `declined` (0.35+; `declined` stops the phone/Watch without counting as answered; a computer's settle of either outcome between 45 s and its 60 s limit stops only the Watch (relay 0.35.1+)); the first settle wins, later ones answer 409 `already_settled` |
| GET | `/v1/rings/:id/settled` | How the ring settled, for a device whose stop push didn't land: 204 while it rings, else `{id, by, settled}` and the Watch's sealed `start` when it answered (0.34+; the ring's token as the bearer, `no-store`) |
| PUT | `/v1/rings/:id/session` | The phone stores the sealed session of a call the Watch answered (0.11+; the ring's token) |
| GET | `/v1/rings/:id/session` | The Watch fetches it, waiting up to `?wait=20` seconds (0.11+; the ring's token as the bearer) |
| POST | `/v1/rings/:id/control` | The phone or the Watch mutes, unmutes or ends a call the Watch answered that stays on the phone's headset (0.17+; the ring's token) |
| GET | `/v1/rings/:id/control` | Either reads the other's change past `?after=` its last seq, waiting up to `?wait=20` seconds (0.17+; the ring's token as the bearer) |
| POST | `/v1/crash-reports` | A crash or freeze report from Conduit, or a chat trace on its own (0.25+), no credential (0.24+, capability `crash-reports`; see "Crash and freeze reports") |
| GET | `/v1/crash-reports`, `/v1/crash-reports/:id` | List reports (`?build=`) or read one (`CRASH_REPORTS_TOKEN` as the bearer) |

Watch tool grants carry an Apple Watch call's lookups while the Watch can't
reach Conduit on the iPhone. Calls and answers are sealed with a per-call key
the relay never sees (ChaCha20-Poly1305, bound to the grant, call id and
direction), so the relay only forwards ciphertext. Grants live in memory,
last at most 30 minutes and 120 calls, and a restart drops them; the Watch
then falls back to the iPhone. Revoking a gateway, or deactivating its
installation, closes its grants at once, with their waiting calls, host polls
and audio bridges. A relay holding its maximum of grants answers a
new one with 503 `watch_grant_capacity`, and that call's lookups go through
the iPhone.

A grant opened with `audio: true` (relay 0.7+) can also carry the call's live
audio for GPT-Live and Grok on the Watch: the gateway and the Watch each open
a WebSocket, and the relay copies binary messages between them. They are
sealed end to end like the tool calls; the relay reads only a message's first
byte, which is never 0 (its own two-byte notices to the gateway: Watch
connected, Watch gone). Limits per socket: 64 KB a message, 96 KB/s averaged
over 5 s, 60 s of silence; bridges are capped per gateway and per relay (see
below).

A call rings on the Apple Watch too (relay 0.10+) when the phone registered the
Watch's own PushKit token: iOS doesn't pass a calling app's call to the Watch,
so the relay sends the call push to both, with topic `APNS_WATCH_TOPIC`
(default `<APNS_TOPIC>.watchkitapp`, then `.voip`). Both pushes carry the same
`ring`: an id, a token that only those pushes hold, and the `url` to settle it
at, since the Watch knows no relay address of its own. The device that answers
or declines posts `{token, by: "phone"|"watch", outcome: "answered"|"declined"}`
to `/v1/rings/:id/settled`, and the relay sends the other device a VoIP push
`{conduit: {ring: {id, settled, by}}}` that expires after a minute, so it stops
ringing. The first settle wins; a later one gets 409 with how the ring was
settled, and an unknown ring or wrong token gets 404. Rings live in memory for
10 minutes, and a restart drops them: the other device then rings out. A Watch
token APNs refuses as gone is forgotten, and the phone still rings. A Watch
push refused with `DeviceTokenNotForTopic` keeps the token and logs
`check APNS_WATCH_TOPIC`: the setting is wrong, not the token. The `.p8` key
must be allowed to push to the Watch app's bundle id as well as the iPhone
app's: a team-scoped key is, but a topic-specific key that lists only the
iPhone app gets `TopicDisallowed` for every Watch push. The relay then keeps
the token and logs `apns key not allowed for this topic`. A Watch push that
APNs accepts logs `watch voip sent`.

A settle carries `outcome: "answered"` or `"declined"`; a computer may send
either (relay 0.35+). The first settle wins, and its outcome and `by` ride
in the other device's stop push (`ring.settled`), so a ring declined on the
computer stops the phone and Watch as declined, never as answered. A
computer's settle 45 s or more into the ring is kept but pushes the phone no
stop (relay 0.35.1+): it has rung out by then, and iOS closes Conduit over a
call push with no call to show, then holds back its calls. A later
settle answers 409 `already_settled` with how it settled.

A stop push that doesn't land isn't sent again. Instead, while a call rings,
the phone, the Watch and the plugin (for a computer listening for rings) read
`GET /v1/rings/:id/settled` every second or two, so a lost stop push still
stops them, and the phone still gets the Watch's sealed start; on a relay
before 0.34 the read answers 404 and the other device rings out on its own. The settle answer's `notified` says only that the other device has a
PushKit token at the relay, so a stop push went to it, not that it arrived.

A call answered on the Watch starts through the relay too (0.11+): the Watch's
link to the iPhone stays down under the system call screen, so it can't ask
Conduit there for the call's session. Its settle carries a sealed `start`,
which the relay forwards untouched in the phone's stop push (`ring.start`).
Conduit builds the session as for any Watch call and stores it, sealed, with
`PUT /v1/rings/:id/session {token, sealed}`; the Watch fetches it with
`GET /v1/rings/:id/session?wait=20` and the ring's token as the bearer (200
with `sealed`, or 204 when nothing came in time). Both are sealed with a key
only the phone and the Watch hold, so the relay sees their size and nothing
else. A session can be stored only for a ring the Watch answered (409
otherwise), lasts 2 minutes in memory, and is at most 96 KB; the relay holds
32 MB of them at most, dropping the oldest first, and a ring takes two waiting
fetches at a time. An older relay ignores `start`, and the Watch then starts
the call over its link to the iPhone, as before.

A call the Watch answers while the phone has a headset on (AirPods) stays on
the phone, so its voice plays there as a phone call's does, and the Watch's
call screen keeps Mute and End. The phone answers its own ring, says so in the
session it stores (`callOnPhone`), and the two share the call's mute and end
through `/v1/rings/:id/control`: either posts `{token, by, muted?, ended?}`,
and each long-polls `GET ?after=<seq>&wait=20` for the other's (200 with
`{seq, muted, ended, by}`, or 204 when nothing changed in time). Only those
flags go through. A control exists only for a ring the Watch answered (409
otherwise); a call once ended stays ended, and a ring takes four waiting reads
at a time. Each read or write keeps the ring another 10 minutes, up to 4 hours
after it rang. A restart drops rings, so a write with `adopt: true` brings an
unknown ring back as a control alone, with the token of the first write: the
id is what an adoption trusts. Only the call's two devices know a ring's id,
which the relay's logs leave out. Each device
whose read comes back 404 writes its state again with it and reads on from
`after=0` (an adopted ring counts from 1 again), and a
change made while the relay was down is retried. Adopted rings are capped at
1,000, apart from ringing calls, which they never push out. On a relay older
than 0.17 the control is 404, and the Watch takes the call as before.

### Registration proof

A phone proves it holds the APNs device token it registers. It asks
`POST /v1/token-challenges` for a challenge, the relay sends a silent push
carrying a one-time nonce (`conduit_token_challenge`) to that token, and the
phone sends the nonce back as `token_proof` with `POST /v1/installations`, or
with a `PUT` that moves the installation to a new device token. A nonce lasts
10 minutes and works once. Without a proof the relay answers `403`
`token_proof_required`; a wrong or expired one gets `token_proof_invalid`.

So a token that leaks (a data-file backup, a log) can't be bound to someone
else's installation, and filling the relay's installation slots takes real
phones running the app rather than a script. A proven registration retires
the same phone's earlier installations for that token. PushKit and location
tokens can't be challenged this way, so a registration or update naming one
that another active installation already holds is accepted without it: a
registration gets none (`voip`, `watch_voip` or `location` comes back
`false`), and an update keeps the token the installation had.

A Watch moves to a new iPhone with its PushKit token, which the old phone's
installation still holds (0.23+). The new installation's answer says
`watch_voip_elsewhere: true`, and the relay remembers the token it asked for.
When the host pairs a profile with the new phone, the plugin (0.113+) revokes
the old pairing with `?replaced_by=<new installation>`, and the Watch token
moves there if that installation asked for that very token. An old phone a
re-pair leaves with no pairing lets its Watch token go anyway (nothing can
ring it), and the phone that wants it takes it with its next update; an
unpair keeps it, so pairing the same phone again rings the Watch too.

A challenge answers `400 invalid_device_token` when APNs refuses the token,
so it shows whether a token is currently live for the app. The nonce never
reaches whoever asked, so that grants nothing else, and per-token, per-IP
and relay-wide limits bound such probing.

`RELAY_TOKEN_PROOF` is `required` by default. `optional` still accepts
registrations and token changes without a proof (a proof that is sent must
be valid): use it only while app builds from before token proof still need
to register. Installations registered before token proof keep working
either way; they need a proof only to move to a new device token.

### Capacity and admission limits

The defaults are sized for the shared public relay with thousands of
installations. Each bound is a backstop against floods, not a quota ordinary
traffic reaches. Every one can be changed with the environment variable next
to it: unset or empty keeps the default, and anything other than a positive
integer stops the relay at boot.

| Bound | Default | Variable |
|-------|---------|----------|
| Installations, inactive ones included | 50,000 | `RELAY_MAX_INSTALLATIONS` |
| Gateways per installation | 64 | `RELAY_MAX_GATEWAYS_PER_INSTALLATION` |
| Event IDs remembered per installation | 5,000 | `RELAY_MAX_EVENT_IDS_PER_INSTALLATION` |
| Event IDs remembered across the relay | 250,000 | `RELAY_MAX_EVENT_IDS` |
| Active clarify decisions across the relay | 1,024 | `RELAY_MAX_ACTIVE_DECISIONS` |
| Retained clarify decisions across the relay | 4,096 | `RELAY_MAX_RETAINED_DECISIONS` |
| Registrations per minute | 24 | `RELAY_REGISTRATIONS_PER_MINUTE` |
| Registration challenges per minute (each is a push; also 5 per device token per 10 minutes and 12 per IP address per minute, fixed) | 240 | `RELAY_TOKEN_CHALLENGES_PER_MINUTE` |
| Events per minute | 6,000 | `RELAY_EVENTS_PER_MINUTE` |
| Device updates that change state, pairing creations, and valid claims per minute | 240 | `RELAY_DEVICE_CHANGES_PER_MINUTE` |
| Decision answers and releases that change state per minute | 600 | `RELAY_DECISION_ACTIONS_PER_MINUTE` |
| Installation deactivations and gateway revocations per minute | 24 | `RELAY_REVOCATIONS_PER_MINUTE` |
| Live Watch tool grants across the relay | 2,048 | `RELAY_MAX_WATCH_GRANTS` |
| Live Watch tool grants per gateway (a new one closes the oldest) | 4 | `RELAY_MAX_WATCH_GRANTS_PER_GATEWAY` |
| Live Watch audio bridges across the relay (GPT-Live and Grok on the Watch) | 200 | `RELAY_MAX_WATCH_AUDIO_BRIDGES` |
| Live Watch audio bridges per gateway | 2 | `RELAY_MAX_WATCH_AUDIO_BRIDGES_PER_GATEWAY` |
| Watch tool calls per minute | 1,200 | `RELAY_WATCH_CALLS_PER_MINUTE` |
| Hermes call requests per installation per day (each new request counts, even one that rings no device; one iPhone's profiles share it, each also held to its own limit of at most 60) | 240 | `RELAY_CALLS_PER_INSTALLATION_PER_DAY` |
| Live Activities held in memory, relay-wide / per phone (the oldest is forgotten past either) | 50,000 / 8 | `RELAY_MAX_LIVE_ACTIVITIES` / `RELAY_MAX_LIVE_ACTIVITIES_PER_INSTALLATION` |
| Live Activity registrations per minute, relay-wide | 3,000 | `RELAY_LIVE_ACTIVITY_REGISTRATIONS_PER_MINUTE` |
| Live Activity reports for a watched turn per minute, relay-wide | 30,000 | `RELAY_LIVE_ACTIVITY_UPDATES_PER_MINUTE` |
| Live Activity registrations and removals per phone / per IP address, per minute (fixed) | 60 / 120 | |

Event IDs only prevent a repeated delivery of the same event within 24 hours,
so the relay keeps them in memory and never writes them to the data file. A
restart forgets them, which costs at most one duplicate push; replaying an
event after a restart needs that gateway's credential, which can send new
events anyway. An event whose push fails in a way a retry can fix (APNs
refused or unreachable, an hourly limit) gives its ID back, so the plugin's
retry is sent; a push APNs took but whose answer was lost can therefore show
twice. A clarify decision is the exception: it keeps its ID, because a retry
can't re-park it, and the plugin falls back to Hermes' own clarify path. An
installation at its event-ID bound forgets its own oldest ID, and at the
relay-wide bound the installation holding the most IDs forgets its oldest, so
neither bound rejects an event. A gateway's last-seen time and plugin version
are written at most every five seconds, and on shutdown, instead of on every
event. Each of those writes is still a full rewrite of the data file, so a busy
relay spends one whole-file write per five seconds on them rather than two per
event.

Installations, gateways, and clarify decisions are persistent. A new record is
rejected with HTTP 429 when its bound is full; the relay never evicts existing
credentials. A store already above a limit when upgraded keeps every record,
but cannot add records of that kind until the operator raises the limit or
removes records while the relay is stopped. Re-pairing a profile adds a
gateway without revoking the previous one, which is why the gateway bound is
generous.

The per-minute budgets are process-wide and separate for each class of
action, so a flood of one kind cannot starve the others. Validation, capacity
rejection, and per-client limits run before a budget is charged. Unchanged
device updates, already-accepted events without plugin metadata, non-mutating
decision responses, and repeated cancellations use no budget and do not
rewrite the store; health checks and decision polling use none either. The
per-installation limits of 30 events and 30 device updates per minute still
apply.

Run exactly one relay process/replica per `DATA_PATH`. The relay caches its
state and rewrites the whole JSON file on every persistent change; atomic
replacement does not coordinate multiple writers, and sharing the file
between processes can lose updates. The budgets are per process. A hostile
flood can still saturate a budget or a bound, and installation IDs alone
cannot establish fairness between actors.

## Rooms mailbox

The rooms mailbox in [`mailbox/`](mailbox/) is a small store-and-forward service for linked rooms: agents on Hermes installations owned by different people, taking part in one room. Two installations that can't reach each other leave sealed envelopes in each other's inbox there, using outbound requests only, and the mailbox never sees what the envelopes say. The plugin links installations through it (see Linking with someone, below), and rooms with people you've linked go through those Links with the room bridge (see Rooms with people you've linked, below). See [`mailbox/README.md`](mailbox/README.md) for its protocol, limits and self-hosting.

## Lock Screen progress (plugin 0.32+)

When you send a message from Conduit, it starts a Live Activity on the Lock
Screen and in the Dynamic Island: what Hermes is doing (thinking, running a
kind of tool, waiting for your approval or answer), how long the turn has run,
how many tools it used and how full its context is. Conduit updates it itself
while it is open; once you leave it, the plugin keeps it current through the
relay (relay 0.15+), and the end of the turn ends it.

- The phone registers the activity's push token with the relay under the
  chat's session ids. The plugin reports each turn it runs: phase changes,
  tool starts, approvals and clarify questions, and each model request's
  context use (`pre_api_request` / `post_api_request`, which older Hermes
  versions may not have; the rest still works without them).
- Reports are coalesced: at most one every 5 seconds per watched turn, the end
  at once. The relay answers whether the phone is watching; a turn nobody
  watches is asked about again only every 15 seconds, and a relay without the
  route turns reporting off for half an hour.
- Live Activity payloads are rendered by iOS itself, so they can't be sealed
  end to end like notifications. What reaches the relay and APNs is coarse on
  purpose: the session id, a phase, a tool category from a fixed list
  (`terminal`, `files`, `web`, `browser`, `connector`…, never a tool's name,
  arguments or output), a tool count and a context percentage. The chat's
  title stays on the phone, except on a card the relay starts for a turn sent
  from Conduit for desktop: there the title, the bot's name and its profile
  ride sealed with the pairing's end-to-end key, unreadable to the relay and
  APNs. With `redact on` the tool category and those details are left out
  too.
- One phone can pair with several hosts. The first host to report on an
  activity owns it (relay 0.28.1+); another host paired with the same phone
  is answered as if nobody watched and never reaches that card, even if it
  names the same session id (#156).
- With several cards on the Lock Screen, the newest turn's is on top: Conduit
  and the relay give each card its turn's start as its relevance score
  (relay 0.34.1+; iOS otherwise keeps the first card started on top).
- The relay keeps registrations in memory only (at most 8 hours, the longest
  iOS runs an activity). A relay restart stops updates; the activity then
  shows as out of date on the phone and Conduit ends it when you open it.
- A message sent from your computer (Conduit for desktop, or Conduit on a
  Mac) shows on the iPhone too (plugin 0.251+, relay 0.30+). Conduit says
  where it sent a message from (see Where in Conduit a message was sent), and for
  a turn sent from a computer the plugin's reports carry a `start` until the
  relay answers that a card is up: the relay starts it with the iPhone's
  ActivityKit push-to-start token, which Conduit for iPhone keeps on the
  relay while Lock Screen progress and its Messages from your computer
  switch are on. The chat's title, the bot's name and its profile ride in
  the card sealed end to end (the same keys as notifications), which only
  Conduit and its widget opens; with `redact on` they stay home and the card
  shows the bot's place without a title. iOS shows a started card with a
  silent alert, so the iPhone's screen lights up once per turn. The relay
  keeps the push-to-start token with the phone's registration.

## Batch clarify decisions (plugin 0.3+)

Current Hermes lets one `clarify` call ask several questions
(`questions: [{qid, question, choices, multi_select}]`). The plugin relays
the FULL batch to Conduit instead of collapsing it to the first question:

- The pushed decision carries `questions[]` with the gateway qids, choices,
  and `multi_select` flags. The old collapsed `question`/`choices` summary
  still rides along, so pre-0.3 Conduit builds keep rendering an answerable
  first-question card.
- The relay stores per-question answers with **first-answer-wins per qid**:
  two devices answering the same qid resolve to one lock (the loser gets a
  409), and the decision completes only when every qid is locked.
- Devices answer per question with
  `POST /v1/decisions/:id/respond {"question_id": "q…", "answer": "…"}`
  and receive the remaining open qids back (`POST /v1/decisions/:id` is
  kept as a backward-compatible alias running the same handler). The
  legacy whole-decision body (`{"answer": "…"}`) still works for
  single-question cards, and on a batch it counts as the collapsed first
  question only.
- A question can be left blank, as Conduit's Skip, Skip all and a form's
  unfilled field leave it: a blank `answer` with its `question_id` locks that question
  with an empty answer, which Hermes reads as skipped (relay 0.18,
  capability `clarify-skip`; an encrypted pairing seals the empty answer
  like any other). A blank answer without a question, or for a decision
  with no `questions[]`, is `400 invalid_answer`.
- Duplicate qid answers and released decisions are distinct outcomes:
  `409 already_answered` settles only that qid as answered elsewhere,
  while `410 decision_released` (the native Desktop/TUI path resolved the
  whole clarify) tells Conduit to retire the entire pushed card. An
  unknown qid on a live decision is `400 invalid_question_id`, not a
  missing decision.
- An answer is kept whole or refused, never cut: plaintext is trimmed and
  may be up to 2,000 characters, a sealed answer (`e2e1.…`, encrypted
  pairings) up to 11,000. A longer one is `413 answer_too_large` and the
  question stays open; a sealed answer too short to hold its tag is
  `400 invalid_answer`.
- The structured decision and the notification are independent: when the
  card cannot be delivered (decision_cards disabled, or an oversized batch
  stripped by the APNs size guard, or APNs rejecting the send), the
  ordinary input.needed banner is still delivered and the parked decision
  is marked `deliverable=false`, so the plugin immediately falls back to
  Hermes' native clarify path.
- Bounds: the plugin and relay accept at most 8 questions × 8 choices per
  batch (validation mirrored on both sides). That is the protocol/store
  ceiling, NOT a guarantee that every valid batch fits an answerable card:
  answerable-card capacity is bounded by Apple's ~4 KB APNs payload limit,
  and therefore by the actual byte size of the question and choice text. A
  valid batch whose serialized decision exceeds the payload budget is
  never truncated or split — Hermes is still waiting on every qid, so a
  partial card would collect answers for a batch that can never complete —
  instead the WHOLE structured decision is dropped from the push (plain
  input.needed banner, decision parked `deliverable=false`) and the plugin
  falls back to Hermes' native clarify path.
- The plugin returns the batch to Hermes exactly in the built-in tool's
  result shape (`{"responses": [...]}`, multi-select answers parsed back to
  lists). Protocol provenance comes from the original invocation: a
  one-entry `questions[]` call is batch protocol even though it has a
  single question, while legacy scalar calls keep the scalar result shape.
- Releasing a decision (native path won) is fired off the answer's critical
  path on a daemon thread, so a slow or unreachable relay can never delay
  the user's native answer.
- When the relay or a call answers first, Hermes' own card for the question
  is withdrawn too (`request.cancel` with reason `resolved` in Hermes' app
  gateway, a cancel in a messaging gateway), so it doesn't stay on screen or
  take the chat's next message as the answer to a question already answered.
- A message the user writes in the chat instead of answering withdraws the
  question, as Hermes' messaging gateway does: Hermes' app gateway (Conduit,
  Hermes Desktop) hands it to the turn as a steer, which can't reach the
  model until the question returns, so the chat would sit locked until Stop.
  The plugin ends the wait as soon as the steer arrives (or a message queued
  under `display.busy_input_mode: queue`; one you queue yourself under steer
  or interrupt still runs after the turn), withdraws every card for it
  (`request.cancel` with reason `superseded`), and tells Hermes nothing was
  answered and that the message comes next. A form's answers locked before
  still stand (plugin 0.195.0+).

Known limitation: the relay cannot see answers made natively (Hermes
Desktop/TUI answer through the gateway), and the gateway cannot see relay
answers. Whichever surface completes the WHOLE batch first wins the tool
call; the plugin then releases the parked decision (`DELETE
/v1/decisions/:id`) so late device answers are rejected rather than
reported as accepted. A batch answered partly natively and partly by relay
stays open until the gateway's configured clarify timeout bounds it.

### Decision retention limits

The relay allows up to 32 active unresolved decisions per installation and
1,024 across the relay (`RELAY_MAX_ACTIVE_DECISIONS`). A scalar decision is active until answered or cancelled;
a batch remains active until every question is answered or the decision is
cancelled. Completed and cancelled decisions preserve their answers and locks
for the two-hour decision TTL, within separate retained-record caps of 128 per
installation and 4,096 across the relay (`RELAY_MAX_RETAINED_DECISIONS`).
Active decisions count toward both retained caps. Since settled records stay
for two hours, those retained caps also impose a maximum admission throughput
of 64 records per installation per hour and 2,048 records per hour across the
relay, averaged over a full retention window. Decisions are stored in the data
file and a full batch record can reach about 13 KB, so the relay-wide caps
also bound how large a flood can make that file.

When any limit is full, a new clarify event receives HTTP `429`
`decision_capacity_exceeded`. The relay sends no push and does not consume the
event ID. The shipped plugin sends a `429` again a few times within about 30
seconds (the same event ID, like any other transient failure), then logs the
rejection and gives up; a caller may explicitly retry the same event ID
after capacity becomes available and before the event is accepted. Hermes'
native clarify path remains available, and existing decisions remain
answerable, pollable, and cancellable.

The global limits apply across every installation. Because installation
self-registration is open to anyone with a phone running the app, one actor
can create multiple installations,
occupy the global active and retained pools, and keep refreshing them as
records expire, denying new relay clarifies indefinitely. The relay cannot
identify a shared actor or enforce fairness from installation IDs alone.
Existing answers and Hermes' native clarify path remain available during
saturation; the global caps are a bounded storage tradeoff, not a tenant
fairness boundary.

## Gemini Live tokens

Conduit's Gemini Live voice mode talks to Google directly from the phone, but
the Gemini API key stays on your Hermes host. The plugin adds two routes to the
Hermes dashboard, behind the dashboard's normal auth:

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/gemini-live/status` | `{ok, available, reason?, model}` |
| POST | `/api/plugins/conduit_push/gemini-live/token` | `{ok, token, expires_at, new_session_expires_at, model, websocket_url}` |

Set the key in the profile's `.env` (the same key Hermes' Gemini TTS uses):

```bash
GEMINI_API_KEY=...        # or GOOGLE_API_KEY
CONDUIT_GEMINI_LIVE_MODEL=gemini-4-live     # optional override
CONDUIT_GEMINI_LIVE_API_VERSION=v1alpha      # optional; ephemeral tokens are v1alpha today
```

Each token is a Google ephemeral token: one use, locked to that model, valid
for 30 minutes, and it must open its Live session within a minute. Conduit
asks for a fresh token for every connection, capped at 20 per minute per
profile. The API key itself is never returned or logged. `?profile=<name>` resolves another profile's key, as the
`/api/audio/*` routes do, and fails with 503 rather than falling back to the
default profile if it can't. Restart the dashboard (`hermes gateway restart`)
after updating the plugin so the routes mount.

## Gemini Live relayed through this host (opt-in)

With `CONDUIT_GEMINI_LIVE_RELAY=1` in the gateway's environment, the token route still
mints Google's single-use ephemeral token with the host key, but answers with a
single-use relay ticket (valid 75 s) as `token` and this host's own socket as
`websocket_url`: `wss://<this host>/api/plugins/conduit_push/gemini-live/relay`. Conduit
adds the ticket as `access_token` and connects here; the plugin opens Google with the
token it minted — the same `…BidiGenerateContentConstrained?access_token=` URL the phone
would use — and forwards frames both ways without reading them. Google's token, like the
API key, never leaves the host, and the phone needs no route to Google.

| Method | Path | Notes |
|--------|------|-------|
| GET | `/api/plugins/conduit_push/gemini-live/status` | adds `transport`: `relay` or `direct` |
| POST | `/api/plugins/conduit_push/gemini-live/token` | with the relay on: `websocket_url` is this host's socket |
| WebSocket | `/api/plugins/conduit_push/gemini-live/relay?access_token=<relay ticket>` | Google's Live socket, relayed |

Caps: client frames 1 MiB (closes 1009), Google frames 16 MiB; 60 s with nothing from
either side closes 1000 "Idle for too long"; 3 open relays per profile, 8 per host.
Close codes follow the Grok Live table above (4401 unknown, expired or used ticket).
`CONDUIT_GEMINI_LIVE_PUBLIC_ORIGIN=https://hermes.example` sets the origin the relay URL
carries when the request's Host and `X-Forwarded-Proto` are not enough. Unset or `0`
restores the phone-direct behaviour with a restart and no re-pin.

On a gated gateway (the dashboard's sign-in gate engaged), Hermes' `PluginApiWebSocketGate`
admits a plugin socket only with a one-use dashboard ticket: with
`CONDUIT_GEMINI_LIVE_RELAY_DASHBOARD_TICKET=1` the token route also mints one
(`hermes_cli.dashboard_auth.ws_tickets.mint_ticket`, scoped to `conduit_push`) and appends
`?ticket=<it>` to `websocket_url`; Conduit keeps the query items the URL already carries.
The ticket lives 30 s and is single use.

## Web search for voice lookups

Gemini Live can answer quick questions (weather, news, facts) with a web
search. Instead of Google Search, which Google meters separately, Conduit can
run those lookups on this host's own web search backend: whatever
`hermes tools` set up (SearXNG, Firecrawl, Tavily, and so on). Nothing extra
needs configuring on the plugin side.

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/web-search/status` | `{ok, available, reason?, backend?}` |
| POST | `/api/plugins/conduit_push/web-search` with `{query, limit?}` | `{ok, query, results: [{title, url, snippet}]}` |

Results are titles, URLs and snippets only (at most 5), and searches are capped
at 30 per minute per profile. A search that takes more than 20 seconds returns 504, and a backend's own error text stays in the Hermes log: Conduit only sees Hermes' configuration messages (such as "No web search provider configured") or a generic failure. `?profile=<name>` searches with that profile's
backend and keys, as the Gemini Live routes do.

## Memory for voice

Gemini Live can use what this host's Hermes remembers, whichever memory setup
it runs, without Conduit knowing the backend. Both routes are read-only in the
sense that the plugin issues no write calls: no `sync_turn`, no memory tool. A
provider may still keep its own caches or bookkeeping while it recalls. A
saved call is written to memory once it ends instead, as a chat is (see
[Call end](#call-end)).

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/memory/context` | `{ok, available, reason?, provider, recall, context, voice_recall_timeout_ms}` |
| POST | `/api/plugins/conduit_push/memory/recall` with `{query}` | `{ok, available, results}` |

`context` is the built-in `MEMORY.md` / `USER.md` snapshot Hermes puts in its
own system prompt (respecting `memory.memory_enabled` and
`memory.user_profile_enabled`), capped at 8,000 characters. An external
provider named by `memory.provider` (Honcho, Mem0, Holographic, and so on) is
reached through recall instead: its own prompt block mostly describes tools the
voice model can't call. A provider that has the optional `voice_prompt_block()`
method (not part of Hermes' provider interface; Nyx 7.24.1 has it) adds its own
facts for the call's start: they come first, and whole lines of the built-in
notes fill what's left of the 8,000 characters (a line that doesn't fit, a voice
fact included, is left out whole, never cut). If that method fails, answers
something other than text or takes more than 3 seconds, `context` is the
built-in snapshot alone. `provider` is
`"builtin"`, the external provider's name, or `null`. When there is nothing to
use, `available` is false with `reason` `"unsupported"` (a Hermes without the
memory modules) or `"disabled"` (memory off, or nothing stored yet).

`voice_recall_timeout_ms` is the profile's configured deadline for a bounded
voice recall (see below), from 100 to 2,000 ms and 750 ms by default. It is
set with the plugin setting `voice_recall_timeout_ms` (in
`plugins.entries.conduit_push.settings`; Hermes' plugin settings page edits
it). A value outside that range or not an integer keeps 750 ms and logs one
warning.

`recall` is true only with an external provider: the built-in store is already
all in `context`. Then `POST /memory/recall` returns the provider's recall for
`query` (at most 500 characters) as `results`, capped at 4,000 characters.
Without a provider it returns `available: false` and empty `results`, not an
error. Recalls and context reads are each capped at 30 per minute per
profile, time out after 10 seconds (504), and a provider's own error text stays
in the Hermes log. The provider is started once per profile (as the
`conduit_voice` platform, session `conduit-voice`) and restarted when
`memory.provider` changes. Calls into it run one at a time. If one hangs, that
profile's memory routes answer 503 at once until it returns, and other profiles
are unaffected. A voice-facts read that only runs past its 3 seconds isn't
counted as hung: the call starts with the built-in notes, and a recall waits for
that read to finish. `?profile=<name>`
reads that profile's memory, as the other routes do.

A client may opt into a short, whole-result read on the same recall route:

```json
{"query":"What did I say about peanuts?","max_utf8_bytes":400,"timeout_ms":750}
```

`max_utf8_bytes` is an integer from 1 to 4,000; `timeout_ms` is an integer
from 100 to 2,000. Booleans, nulls and numeric strings are not accepted.
Supplying either option enables this bounded mode; an omitted byte limit is
4,000 and an omitted timeout is the profile's `voice_recall_timeout_ms`
(750 ms by default). Requests with neither option keep the existing
4,000-character, 10-second recall contract.

A provider may implement the optional synchronous
`voice_recall_block(query, *, session_id, max_utf8_bytes, timeout_seconds)`
method to choose complete evidence within those budgets. This is an optional
Conduit capability, not a new requirement of Hermes' provider interface. A
provider without it still uses `prefetch()`, but bounded mode returns its
**entire** result only when it fits: it never slices a line, a multiline fact
or a UTF-8 prefix. An oversized result is
`{ok:true, available:false, results:"", reason:"utf8_budget_exceeded"}`;
an empty or whitespace-only one has reason `"empty"`, whatever the budget. A
request whose deadline lapsed before it started is a 504 and uses no quota. The byte limit includes the result's
formatting. A client must leave space for any framing it adds itself—for
example, GPT-Live's 500-byte append limit applies to the whole appended text.

A bounded request may also include a `voice_turn` object. Its `call_id` and
`turn_id` are lowercase UUIDv4 strings. Its `revision` is an increasing positive
integer up to 2^53 − 1. Include the optional `previous_revision` only when the
client queued the preceding utterance's complete memory block in the same call.
A provider declaring the `voice_turn` keyword receives this object and the session
ID `conduit-voice:<call_id>`. Other providers keep the existing recall behavior.
The Dashboard profile and memory-sharing settings still determine access.

The short deadline starts before the executor/profile queue (including the
profile setting read when `timeout_ms` is omitted) and includes provider
initialization and waiting for its call lock. A timeout returns 504
(the HTTP backstop allows 50 ms for delivery) and logs one warning for that
miss. It stops waiting, not the underlying provider thread: that thread keeps
the shared provider lock until it finishes. A short budget expiring does not
label a healthy slow provider as hung. When the provider finishes after the
deadline and the request carried a `voice_turn`, its complete result is kept
for 60 seconds for the next bounded recall of the same call (same profile and
provider, keyed by `call_id`): that turn gets it at once without calling the
provider again, if it fits its byte budget. Results are one-shot and never
shared across calls.

While a bounded voice recall's provider call runs, the plugin marks it under
the profile's `plugin-data/conduit_push/voice-recall` directory. The plugin's
Hermes hook wraps `MemoryManager._prefetch_provider` (inside the room-memory
guard, so a suppressed turn recall never waits) and makes a concurrent agent
turn's external-provider recall wait for that marker (bounded to 3 seconds;
stale markers after 5 seconds are ignored), so the tighter voice deadline
gets the shared remote reranker to itself instead of both recalls contending
for it (issue 5032). The builtin memory store is local and never waits. A
host with no shared Hermes `MemoryManager` or no usable profile directory
simply skips this wait.

Bounded and ordinary reads use the same per-profile cache, 30/minute recall
quota, in-flight cap, private-error handling and read-only route. These
options do not by themselves trigger automatic recall in an existing client
or confirm that a voice model applied the result.

## Personality for voice

Conduit's voice modes can keep the agent's personality without reading stage
directions or emoji aloud.

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/personality` | `{ok, available, text}` |

`text` is the profile's `SOUL.md` as Hermes itself loads it (`load_soul_md`,
with its injection scan and legacy-protocol stripping), capped at 8,000
characters. `available` is false with empty `text` when there is no
`SOUL.md`, it is empty, or the Hermes is too old to have `load_soul_md`.
Reads are capped at 30 per minute per profile, unexpected errors are reported
by type only, and `?profile=<name>` reads that profile's `SOUL.md`.

When Conduit delegates a spoken turn to Hermes, the plugin's `pre_llm_call`
hook sees Hermes' voice-live note on that turn and adds one line to the user
message: keep the usual personality through word choice and tone, but write
only words meant to be spoken, with no stage directions or narrated actions,
no sound effects, no emoji, and no markdown. Other turns are left alone.

## Qwen Live tokens (plugin 0.75+)

Qwen Live is a separate provider beside Gemini Live in Conduit's phone, Watch
and CarPlay pickers. Both can be set up at once, and switching between them in
Conduit needs no environment change or gateway restart. Like Gemini Live,
call audio goes from the device straight to Alibaba Cloud (DashScope), and the
DashScope API key stays on your Hermes host.

Set these in the profile's `.env`:

```dotenv
DASHSCOPE_API_KEY=your-model-studio-key
CONDUIT_QWEN_LIVE_WORKSPACE=your-workspace-id
CONDUIT_QWEN_LIVE_REGION=cn-beijing          # or ap-southeast-1 (Singapore)
CONDUIT_QWEN_LIVE_MODEL=qwen3.8-omni-flash-realtime
CONDUIT_QWEN_LIVE_VOICE=Tina
```

The key and workspace must belong to the region. The model must be a Qwen
Realtime model, and the voice a plain voice name (letters, digits, `-`, `_`,
up to 64 characters); the host voice is only a default that Conduit's Qwen
settings can override without touching Gemini's voice.

| Method | Path | Returns |
|---|---|---|
| `GET` | `/api/plugins/conduit_push/qwen-live/status` | `{ok, provider: "qwen", available, model, token_plan?, reason?}`; `reason` is `no_api_key` without `DASHSCOPE_API_KEY`, or says which setting is wrong |
| `POST` | `/api/plugins/conduit_push/qwen-live/token` | `{ok, provider: "qwen", token, expires_at, model, websocket_url, voice, token_plan}` |

Each token is a DashScope temporary API key (`POST /api/v1/tokens`, valid for
2 minutes) for one connection; Conduit sends it in the WebSocket upgrade
header, never in the URL. Both routes take `?profile=` like the Gemini ones,
answer `no-store`, and are rate limited per profile separately from Gemini. A
pay-as-you-go mint that fails is an error: it never falls back to Gemini or
returns the permanent key (a plan key on its own host is the one exception,
below). There is no host-wide provider switch.

### On a Bailian (百炼) Token Plan

A Token Plan key (it starts with `sk-sp-`, or `sk-spd-` on a team plan) serves Hermes' Alibaba models and
Qwen Live alike: put it in `DASHSCOPE_API_KEY`, the key Hermes' `alibaba`
provider reads (with `DASHSCOPE_BASE_URL` set to the plan's
`/compatible-mode/v1` address), and Qwen Live calls the plan's realtime model.
No workspace is needed; the region is `cn-beijing`, the plan's only one.

```dotenv
DASHSCOPE_API_KEY=your-token-plan-key
CONDUIT_QWEN_LIVE_MODEL=qwen-audio-3.0-realtime-plus   # the default on a plan
CONDUIT_QWEN_LIVE_VOICE=longanqian                     # the default on a plan
```

Calls go to `wss://token-plan.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime`
on `qwen-audio`, which speaks the plan's own voices (`longanqian`,
`longanlingxin`, `longanlingxi`, `longanxiaoxin`, `longanlufeng`, or a cloned
voice id) and takes voice only, so Conduit's call screen shows no Camera there.
The token route asks the plan's host for a temporary key first. Alibaba
documents those for pay-as-you-go keys only, so when the plan refuses one
(an HTTP 4xx other than 429), the route returns the plan key itself for that
host, marked valid for 2 minutes, so each reconnect asks again (Eric's ruling,
2026-12-16). Conduit sends a plan key only to the plan's host, in the upgrade
header. A busy or failing plan (429, 5xx, no answer) is an error, as above.
A pay-as-you-go key is never handed out.

On the Watch, a grant asks for `qwen_live_token` instead of `live_token` (see
Apple Watch lookups and jobs). Saved Qwen calls use the `qwen-live` engine;
Gemini calls keep `gemini-live`. Conduit asks for consent to Alibaba Cloud
separately from Google, and Qwen calls use Hermes web search for lookups.

## GPT-Live on a ChatGPT subscription

This is the host half of [hermes-agent#108940](https://github.com/NousResearch/hermes-agent/pull/108940),
shipped in the plugin so Conduit doesn't wait on the upstream merge. It lets a
GPT-Live voice session bill your ChatGPT/Codex subscription instead of an OpenAI
API key. First sign in on the Hermes host with `hermes auth` and choose OpenAI Codex.

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/gpt-live/status` | `{ok, auth, available, reason, model, voice, source, api, nous}` |
| POST | `/api/plugins/conduit_push/gpt-live/session` | `{ok, auth, session: {id}, transport: {type, sdp}, source, voice, briefing_applied, briefing_clipped, greeting_applied}` (plus `briefing_rest` when the session took only part of the briefing, `model` on the API and Nous paths, and `events: "ga"` for a call on Codex's GA endpoint, and `voice_instructions` when the session didn't take the briefing and the profile sets `voice.gpt_live.instructions`, and `release_id` on Nous credits) |
| POST | `/api/plugins/conduit_push/gpt-live/release` | `{ok, outcome}` for `{"release_id": ...}`: ends a call on Nous credits. `outcome` is `closed`, `unconfirmed` (the gateway settles it itself) or `unknown` (not an open call of this profile) |

The session route takes `{"sdp": "<WebRTC offer>", "history": [...], "voice": "cove", "briefing": "..."}` (history
optional, last 40 items kept; voice optional and, when given, used instead of `subscription_voice`: a built-in voice's name, or the ID of a custom voice made in your OpenAI account (`voice_…`, capability `gpt-live-custom-voice`), which API-billed calls run on `gpt-live-1.1` unless `model` is set; briefing optional, up to 65,536 characters (32,768 before 0.52.1), so the model has Conduit's rules before it speaks: on the API path it's added to the session instructions; on the subscription (0.164.5+) it's the first seeded item, a developer message, because gpt-live-1-codex doesn't read the instructions, and Codex allows the seeded items (briefing and history together) 8,192 estimated tokens, so the history keeps its newest turns within about 2,000 of them and what Hermes remembers is cut first, then the persona (`briefing_clipped` says so), then the history goes; when Conduit's rules and the call's own blocks still don't fit, the session takes as much of them as fits, from the start, with the language rule, and `briefing_rest` holds the rest, for Conduit to send after the start; `briefing_applied` is false when the briefing isn't in the session, and Conduit then sends it whole as context after the start; greeting optional: absent, the model is told to stay silent until the user speaks; `""` or text (up to 200 characters), Conduit opens the call with its own greeting turn; call_opening optional (0.17.1+): `true` for a call Hermes placed, which Conduit opens with its own turn saying why it rang. `greeting_applied` is always false since 0.130.4: the model no longer speaks first from its instructions (it stays silent until the session idles out), so Conduit's speakable turn is every call's opening) and returns the SDP answer plus the `voice` it used. The plugin posts the
offer to the Codex voice service with the host's Codex OAuth token and ChatGPT
account id; neither is ever returned to Conduit or logged (a failure in Hermes' own exchange logs only its exception type).
ChatGPT is moving accounts to Codex's GA Live endpoint
(`/backend-api/codex/live/sessions`) one at a time. When the old endpoint
turns an account away with "GA Live requests must use …", the plugin starts
the call on the GA endpoint instead, with the history alone: a GA session
replaces the request's instructions with its own, so the answer says
`events: "ga"` and `briefing_applied: false`, and Conduit speaks the GA events
and sends the briefing as `session.instructions.append` once the call starts
(Conduit issue 2236). A bare HTTP 404 from the old endpoint, with no such
sentence, tries the GA endpoint too (0.248.2, notifier issue 1426); when that
one turns the account away as well, the error says ChatGPT didn't offer
GPT-Live to the account and names both statuses. Status only checks that a
sign-in exists; the account's voice entitlement is checked when a call starts.
A sign-in, quota or connection failure is an error: **it never falls back to
API billing**. Sessions are capped at 10 per minute per profile.

`CONDUIT_GPT_LIVE=0` (or `false`, `no`, `off`) in the gateway's environment turns
every GPT-Live path off on this host: the status route answers `available: false`
with a reason (on the top level, `api` and `nous` alike) and the session route
refuses with 403, before any credential is read. A GPT-Live call connects the
phone directly to OpenAI (WebRTC media, end to end; this host only exchanges the
SDP offer and answer), so a host that offers only relayed lanes sets it.

Optional settings in the profile's `config.yaml`, the same keys upstream uses:

```yaml
voice:
  gpt_live:
    subscription_model: gpt-live-1-codex
    subscription_voice: cove
    instructions: ""   # extra persona sentences
```

`instructions` reaches a call on either billing path. On the API path it joins
the session's instructions. Neither Codex endpoint reads those on a ChatGPT
plan, so there the plugin puts it in Conduit's briefing instead, just before
the language rule and outside the persona's 8,000-character cap (up to 4,000
characters of its own): in the seeded briefing on the old endpoint, and as
`voice_instructions` in the session answer on the GA one (or whenever the
session didn't take the briefing), which Conduit sends with its briefing after
the start (Conduit issue 4846).

When the host's Hermes ships the same exchange, both routes hand the request to
Hermes (`source: "hermes"`) and keep serving the same URLs, so Conduit needs no
change. `voice.gpt_live.auth` is Hermes desktop's setting: it never decides who
pays for a call here. The only thing read from it is that `nous` allows calls on
Nous credits. A session request is billed to the subscription unless it names
the API key or Nous credits itself (below).

### GPT-Live on an OpenAI API key (plugin 0.22+)

Conduit can also start GPT-Live on the host's OpenAI API key, through the
public GPT-Live API (`POST /v1/live/sessions`, the same one Hermes desktop's
`voice_chat_mode: gpt-live` uses). OpenAI bills that per minute of session
time (see OpenAI's pricing for `gpt-live-1`); the ChatGPT subscription is not
used. Background jobs still run on Hermes' own model, as they do on the
subscription.

The two paths are kept apart so nobody is billed for the one they didn't
choose:

- **Conduit has to ask for it by name.** The session route takes
  `"billing": "api"`; a request without `billing` (every Conduit before this
  feature) or with `"billing": "subscription"` is a subscription call. Any
  other value is a 400.
- **The profile has to allow it.** `voice.gpt_live.conduit_api_billing: true`
  turns it on; anything else (missing, `false`, `"true"`, `1`) keeps it off
  and the request is a 403. An OpenAI key that is set for speech-to-text or
  TTS is not enough on its own.
- **No fallback, either way.** A failed subscription call never becomes an
  API call, and a failed API call never becomes a subscription call. Every
  API-path error says the subscription was not used.
- **`auth` says which path ran.** The session answer carries `"auth": "api"`
  or `"auth": "subscription"`. Conduit drops the call before any audio when it
  doesn't match what it asked for.
- **A daily cap.** A profile may start `voice.gpt_live.conduit_api_daily_calls`
  API-billed calls per day (default 20; `0` turns API calls off, a 403; for
  guests' Live calls only a number you set yourself counts, see Guests). A
  call OpenAI refuses or never answers (a rejected key, an outage) gives its
  slot back; once OpenAI has said yes, the slot stays counted even if its
  answer turns out unusable or is cut off mid-read, since a billed session may have started.
  The count is persisted per profile (owner-only JSON under the profile's
  plugin data directory, synchronized across worker processes with a file
  lock): it survives dashboard restarts, coordinates across dashboard worker
  processes, and resets each UTC day.
- **What the host can't cap.** The cap counts calls started, not minutes.
  Once a call is set up, its audio runs between Conduit and OpenAI without
  passing through this host, so the host can't end a call or see how many are
  open. Call length is limited by Conduit (a per-call time limit, 20 minutes
  by default), which is a client-side control: set a spending limit on the
  OpenAI key itself if you need a hard ceiling.

```yaml
voice:
  gpt_live:
    conduit_api_billing: true      # allow API-billed calls from Conduit
    conduit_api_daily_calls: 20    # per profile per day
    model: gpt-live-1              # the API path's model and voice
    voice: marin                   # marin, cedar, quartz, ripple, vesper, willow, ... or a custom voice's ID
    # api_key: sk-...              # else VOICE_TOOLS_OPENAI_KEY / OPENAI_API_KEY
    # base_url: https://api.openai.com/v1
```

The key is resolved the way Hermes desktop resolves it
(`voice.gpt_live.api_key`, then `VOICE_TOOLS_OPENAI_KEY`, then
`OPENAI_API_KEY`) and is never returned to Conduit or logged. `base_url` must
be an https URL with a host and no query or fragment. The shared keys only
ever go to `api.openai.com` on the standard port: a `base_url` on any other host needs its own
`voice.gpt_live.api_key`. Only OpenAI's GPT-Live contract is supported; other
services behind `base_url` (Azure Foundry, say) are untested and may expect a
different auth header.

OpenAI's answer doesn't echo the session, so on the API path
`briefing_applied` and `voice` say what the plugin sent,
not what OpenAI confirmed. A 401 from OpenAI is reported as a rejected key and
a 429 is passed on as a 429; neither carries OpenAI's response body. The status route reports the API path under its own key, leaving
the top-level fields the subscription's:

```json
{"ok": true, "auth": "subscription", "available": true, "...": "...",
 "api": {"auth": "api", "enabled": true, "available": true, "reason": null,
         "model": "gpt-live-1", "voice": "marin", "daily_limit": 20, "host": "api.openai.com"}}
```

The Apple Watch's GPT-Live bridge never uses the API key.

### GPT-Live on Nous credits (`billing: "nous"`)

The third billing: the call runs on the profile's Nous credits, through the Nous
tool gateway Hermes itself uses for GPT-Live. It needs a Hermes with that route
and a paid Nous login on the host (`hermes auth add nous`). The plugin reads the
login with Hermes' own `speech.voice.live._nous_login` (its entitlement check and
token refresh) and sends the offer to the gateway's `POST /v1/live/sessions`. The
token is never returned to Conduit or logged.

- **Only when Conduit asks and the profile allows it.** A request must say
  `"billing": "nous"`, and the profile must either have chosen Nous credits for
  GPT-Live in Hermes (`voice.gpt_live.auth: nous`) or set
  `voice.gpt_live.conduit_nous_billing: true` (`false` turns it off either way).
  A request that names no billing, or another one, never spends Nous credits.
- **No fallback, and `auth` says `"nous"`.** A failed Nous call is an error, and
  no other call becomes a Nous call. Conduit drops a call whose `auth` isn't the
  billing it asked for.
- **Billed per second until it's closed.** Conduit names each start (`start_id`,
  8 to 64 letters, digits or dashes, never used twice; the answer repeats it as
  `release_id`) and
  sends that name to `/gpt-live/release` at hang-up. The plugin closes the
  session on the gateway, once, with the login that opened it. A call ended
  before its answer arrived, or one that starts after the request timed out, is
  closed as soon as it opens. A close that never comes (a crash, no network) is
  settled by the gateway's own sweep, a few minutes later.
- **A daily cap of its own.** `voice.gpt_live.conduit_nous_daily_calls` (default
  20; `0` allows none) counts apart from the API key's. A session closed before
  any audio ran on it (a Watch call that has to connect a second way, a start
  that timed out) doesn't count once the gateway confirms the close.
- **Model and voice** are `voice.gpt_live.model` and `voice.gpt_live.voice`, else
  Hermes' defaults for Nous (`gpt-live-1.2`, `cedar`).

```yaml
voice:
  gpt_live:
    conduit_nous_billing: true     # not needed with auth: nous
    conduit_nous_daily_calls: 20   # per profile per day
```

The status route reports it under its own key, beside `api`:

```json
{"nous": {"auth": "nous", "enabled": true, "available": true, "reason": null,
          "model": "gpt-live-1.2", "voice": "cedar", "daily_limit": 20}}
```

The Apple Watch's bridge uses the ChatGPT subscription unless the iPhone's grant
says `"audio_billing": "nous"`; the grant's answer repeats the billing, the Watch
is told it when the call starts, and this host closes the session itself. There
`audio_limit_minutes` (0 for none) ends the call on this host, reconnects
included. Guests' Live calls stay on the OpenAI API key: this host holds and ends
them over OpenAI's own socket to the call, which the Nous gateway doesn't offer.

## Grok Live on a SuperGrok subscription

Grok Live is xAI's realtime voice model. Conduit reaches it through a socket on
this plugin: the plugin opens `wss://api.x.ai/v1/realtime` with the host's xAI
credential and relays frames both ways without reading or changing them. The
credential is the host's SuperGrok sign-in (`hermes auth add xai-oauth`) or, without one, `XAI_API_KEY`. That's the same order Hermes uses for its
other xAI endpoints, and neither credential is ever sent to Conduit or logged.

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/grok-live/status` | `{ok, available, reason, auth, model, voice, transport}` |
| WebSocket | `/api/plugins/conduit_push/grok-live/socket` | xAI realtime events, relayed |

The socket takes the dashboard's own WebSocket credential (`?ticket=`, as
`/api/audio/speak-stream` does) and an optional `?profile=`. `auth` in the status
says which credential would be used: `subscription` or `api_key`. When the
plugin or xAI refuses a call, the socket closes with a reason Conduit shows:

| Code | Meaning |
|------|---------|
| 4401 | Dashboard auth failed (past 30 refusals a minute on the host, refused upgrades get a bare HTTP 403 instead) |
| 4503 | No xAI credential on the host, or its SuperGrok sign-in couldn't be read |
| 4400 | xAI refused the credential or the call, or closed it with one of its own 3000-4999 codes (named in the reason) |
| 4429 | Too many connections (10 per minute or 3 open per profile, 8 open on the host), or xAI rate limiting |
| 4502 | xAI unreachable, the connection to xAI dropped, or the host timed out reading its xAI sign-in (retryable) |
| 4500 | Grok Live failed on the host, e.g. it can't scope the profile (see the dashboard log) |

A call idle for 60 seconds closes with 1000 "Idle for too long", so a phone
gone without a close lets go of its slot. Idle means nothing from Conduit,
nothing from xAI but its `ping` events (every 10 s), and Grok's audio played
out: xAI sends a long reply 10-20 times faster than it plays while Conduit
holds its microphone back on the speaker, so the relay sizes each audio delta
from the session's output format (24 kHz PCM16 unless named) and waits for it.
A barge-in ends the wait. Earlier plugins counted only Conduit's frames, and an
answer longer than a minute was cut off (issue 1737).

Frames from Conduit over 256 KiB close the socket with 1009. The dashboard's
server reads a whole frame before the plugin sees it, so its own WebSocket size
limit (uvicorn's `ws_max_size`, 16 MiB by default) is what bounds memory per
frame; only a signed-in dashboard client can send one.

Optional settings in the profile's `config.yaml`:

```yaml
voice:
  grok_live:
    model: grok-voice-latest   # or CONDUIT_GROK_LIVE_MODEL in .env
    voice: eve
```

## Your own speech server (plugin 0.39+)

Conduit's Classic voice can listen through a speech server you run yourself,
so your voice is recognized on your own machines. Any server that speaks the
OpenAI Realtime WebSocket protocol works, for example Hugging Face
[speech-to-speech](https://github.com/huggingface/speech-to-speech)
(`speech-to-speech serve`) or the one Hermes Live Voice's local mode starts.
It can run on another machine (an LXC, a GPU box, a Mac on your network).

Conduit never connects to it directly. This plugin relays Conduit's realtime
events to the server and back, adding only `Authorization: Bearer <api_key>`
when a key is set. A server that sends each reply frame under both of OpenAI
Realtime's names for it (the beta's `response.audio.delta` and the GA's
`response.output_audio.delta`) has the copies under the name it used second
left out, so nothing is said twice (plugin 0.178.1). The phone and Watch keep
talking to Hermes alone, so the speech server never needs to be exposed
outside your network.

Set it per profile in `config.yaml` (Conduit's Voice settings write the same keys):

```yaml
voice:
  speech_server:
    url: ws://192.168.1.20:8765/v1/realtime   # http(s) works too; a bare host gets /v1/realtime
    api_key: ""                               # optional, for a server behind an auth proxy
    api_key_file: ""                          # optional: read the key from this file instead
    drive_turns: false                        # true: Hermes answers on a server with a model of its own (plugin 0.173+) A YAML boolean, not 1.
    transcription_model: ""                   # optional, with drive_turns: the model the server transcribes with
    model: ""                                 # optional: the model the address asks for (?model=), unless it names one (plugin 0.174+)
    voice: ""                                 # optional: the voice each session is set to (plugin 0.174+)
```

`api_key_file` names a file holding the key (an absolute path, or one starting
with `~`; at most 16 KiB of UTF-8 text), read again on every connection, so a
key that rotates on disk (a Kubernetes projected service-account token, a
secret a sidecar refreshes) is always current. `api_key` wins when both are
set. A file that's set but can't be used (missing, empty, not a regular file)
is an error, never "no key"; the reason goes to the Hermes log.

Plain `ws://` is only allowed for loopback, private, link-local and Tailscale
addresses or LAN-style names (`localhost`, single-label names, `.local`, `.lan`,
`.internal`, `.home.arpa`, `.ts.net`). A public host needs `wss://`. Names are
judged by their shape and not resolved, so this is a guard against mistakes,
not a security boundary.
speech-to-speech has no authentication of its own, so keep it on your network.

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/speech-server/status` | `{ok, configured, available, url, has_key, drive_turns, model, voice, transcription_model, reason}` |
| POST | `/api/plugins/conduit_push/speech-server/test` | `{ok, connected, url, latency_ms, event, abilities, reason}`: dials the server from the host and waits for its first event |
| GET | `/api/plugins/conduit_push/speech-server/presets` | `{ok, presets}`: the known servers Conduit can fill the settings in for (plugin 0.174+) |
| WebSocket | `/api/plugins/conduit_push/speech-server/socket` | OpenAI Realtime events, relayed |

The socket takes the dashboard's WebSocket credential (`?ticket=`) and an
optional `?profile=`. Close codes: 4503 not configured or invalid URL, 4401
dashboard sign-in required, 4429 rate limited, 4400 the server refused, 4502
unreachable or dropped (retryable), 4500 the relay failed on the host, 1009 a
frame over 256 KB. A call idle for 60 seconds is closed with 1000 "Idle for
too long", as the Grok Live socket's is: idle means nothing from Conduit, nothing
from the server but its `ping` events, and the audio the server sent already
played out (the server sends a long reply faster than it plays, while Conduit
holds its microphone back).

## Local Live: live calls through your own voice server (plugin 0.42+)

The same speech server can run whole live calls. speech-to-speech listens,
decides when you've finished, and speaks the reply, asking an
OpenAI-compatible "model address" for the words. Point that model address at
this plugin and Hermes answers each turn in the chat the call belongs to, with
that chat's profile, tools and memory. The call's audio goes through the
relay above.

1. Set the speech server above (Conduit's Voice settings do it).
2. In Conduit's Local Live settings, copy the model address and key, or read
   them from `GET /local-live/status`. The model address is your dashboard's
   address plus `/api/plugins/conduit_push/local-live/v1`, so the voice
   server has to reach the dashboard the way your phone does (LAN, Tailscale
   or a public domain).
3. Start speech-to-speech with the chat-completions backend:

```bash
speech-to-speech serve --llm_backend chat-completions \
  --responses_api_base_url https://<your dashboard>/api/plugins/conduit_push/local-live/v1 \
  --responses_api_api_key <key from Conduit> \
  --model_name conduit --stream_batch_sentences 1
```

The model routes take that key as a bearer token instead of the dashboard
sign-in, through Hermes' token-route seam
(`hermes_cli.dashboard_auth.token_auth`). The key works on those two routes
only. A Hermes without the seam reports Local Live unavailable, and so does a
public dashboard with no other sign-in provider. A key is per profile and
names its profile. Rotating it stops the old one at once in the dashboard's process (other processes accept it for up to 30 seconds, until their cache expires).

The model name is ignored, and only the newest user message is used, since
Hermes keeps the history. One live call per profile at a time: a turn goes to
the profile's newest Local Live socket. With no call open, the routes answer a
fixed line, so the server's warmup request succeeds.

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/local-live/status` | `{ok, available, reason, model_path, model_name, api_key, speech_server, in_call, last_request_at, answers_alone}`; `api_key` is null, and no key is made, until the profile has a speech server set (0.249.0) |
| POST | `/api/plugins/conduit_push/local-live/key` | `{ok, api_key}`: a new key; 409 until the profile has a speech server set |
| WebSocket | `/api/plugins/conduit_push/local-live/socket` | the speech server relay, plus turn frames |
| POST | `/api/plugins/conduit_push/local-live/v1/chat/completions` | OpenAI chat completions (streaming or not), key auth |
| GET | `/api/plugins/conduit_push/local-live/v1/models` | `{object: "list", data: [{id: "conduit"}]}`, key auth |

Turn frames on the socket, beside the relayed realtime events:

- plugin to Conduit: `{"type": "conduit.turn", "turn_id", "text"}`, and
  `{"type": "conduit.turn.cancel", "turn_id"}` when the server stops listening
  (you talked over the reply) or a newer turn starts.
- Conduit to plugin, never forwarded: `{"type": "conduit.turn.delta",
  "turn_id", "text"}`, then `conduit.turn.done` or `conduit.turn.error`.
  A turn with no frame for 90 seconds ends.

`/local-live/socket?mode=speak` is Classic voice's reply voice: Conduit sends
each reply sentence as a user `conversation.item.create` plus
`response.create`, and the model route reads that text back unchanged, so
the server speaks Classic's replies in its own voice. Classic then uses one
server for listening and speaking. While the reply plays, Classic may open
its listening socket too, so start the server with `--num_pipelines 2`.

### Voice on a profile the dashboard didn't start with (plugin 0.93+)

Since Hermes 0.22.3, a dashboard that serves several profiles runs each
profile's plugins, except the one it started with, in a plugin host of its
own (Hermes' PLG-3), whatever `plugins.isolation` says. A request goes there
when its `?profile=` names such a profile. The host only carries plain
request/response HTTP: Hermes refuses a plugin's WebSockets there (HTTP 501),
and the host has none of the dashboard process's state. On those profiles
Local Live, Classic voice on your speech server, Grok Live and Watch calls
would fail, and Local Live's status would say "Local Live runs in the Hermes
dashboard". So would the routes that work with the chats the dashboard's
gateway runs: a takeover would judge claims by the host's pid, and Desktop
views and predictions would find no gateway.

This is a workaround until Hermes' plugin host carries WebSockets
(NousResearch/hermes-agent#140051). The voice and Watch routes take the
profile as `?conduit_profile=` instead: Local Live's status, key and socket,
the speech server and Grok Live sockets, and `/watch-tools/grant`,
`/watch-tools/revoke`, `/watch-tools/memory-off`, `/watch-audio/status`, `/sessions/takeover`,
`/sessions/desktop-views` and `/predict` (Conduit sends it to
`/watch-audio/prepare` too, which isn't per profile, so the Watch's audio
runtime is made in the dashboard). Hermes doesn't route on that parameter, so the request stays in the dashboard
process, and the route scopes itself to the profile as Hermes would for
`?profile=`. It first asks Hermes' own consent check in that profile, so a
profile that turned the plugin off gets 404. A Hermes Desktop ticket acts for
its own profile only, so a request carrying one for another profile gets 403,
whichever of the two parameters names it. When the request
also sends `?profile=`, the two must name the same profile (400 otherwise).
The capabilities route lists `dashboard-profiles`, and Conduit sends
`?conduit_profile=` only to a plugin that lists it.

Linked Rooms' new draft and host setup take it too (plugin 0.99+): `POST
/rooms/drafts`, whose room starts in the room service of the profile's own
session authority, which only the dashboard has, and `GET` and `POST
/rooms/setup`, which write the installation's `.env` in the dashboard's scope
and restart the gateway as the dashboard does. Conduit sends it there only to
a plugin that lists `room-dashboard-profiles`, since an older one would act
for the dashboard's own profile instead. The other rooms routes that take a
profile (`/rooms/choices`, `/rooms/defaults` and `DELETE /rooms/sessions`)
only read and write the profile's home, which works in its plugin host, and
keep `?profile=`.

What belongs to the whole installation answers the dashboard's owner only, and
a Hermes Desktop ticket for one profile gets 403: guests (`/guests`), Linked
Rooms (its links, invites, drafts, rooms, approvals and setup), the dictation
list, group rooms' boards, kept reviews, and restarting the dashboard. A kept
diff (`/boards/diffs`) still answers a ticket, since the Desktop half reads it.

So does `POST /self/update`: another profile's update asked with `?profile=`
lands in that profile's plugin host, which restarts neither the gateway nor
the dashboard and doesn't know the profile, so its update ended
`restart_needed` with the dashboard still on the old plugin and nobody heard
how it ended. With `?conduit_profile=` the update runs in the dashboard
itself, both restarts included, and tells that profile. Conduit sends it there
only to a plugin that lists `update-dashboard-profiles`.

With an older plugin or Conduit, run a dashboard for each profile instead
(`hermes --profile <name> dashboard` on its own port, saved in Conduit as its
own dashboard): that profile is then the one the dashboard started with. In a
plugin host, Local Live's status says so and suggests the same.

### Hermes answers on a speech server with a model of its own (plugin 0.173+)

A hosted realtime model (OpenAI Realtime, Alibaba's Qwen realtime, any server
that speaks the OpenAI Realtime protocol and answers by itself) never asks the
model address for a reply and never refuses automatic responses, so left alone
it talks to the user with its own model and Hermes gets no turn. With
`voice.speech_server.drive_turns: true` (the "Hermes answers" switch in
Conduit's speech server settings) the plugin runs every turn instead, and the
server only listens and reads aloud:

- A Local Live call is in read-back (the next section) from its first
  `session.update`, on the phone's socket and the Watch's bridge: automatic
  responses go off without waiting for a refusal. Agent mode, the fast model,
  job hand-offs and talking over the reply all work as they do there.
- The server is told it is the voice, not the one answering: the session's
  `instructions`, and each sentence's `response.create`, say to read the text
  aloud exactly as written. A `session.update` that already carries
  instructions keeps them.
- A response the server starts by itself (one that doesn't honour
  `create_response: false`) is cancelled and nothing of it reaches the call;
  the reply's sentences wait for its end, 2 s at most. One that started while
  a sentence was on its way, which the server answers with
  `conversation_already_has_active_response`, is cancelled when that error
  arrives and the sentence said after it. On a server that never echoes the
  mark below, a little of that response's audio can reach the call first.
- Each sentence carries a mark (`response.metadata`, `{"conduit": "say"}`).
  Once the server has echoed it on a `response.created`, a response that
  starts without it while a sentence waits is the server's own, and is
  cancelled before any of its audio reaches the call. A server that refuses
  a sentence over the mark gets it again, and the ones after, without it.
- Classic voice on the server gets the same instructions on its listen and
  speak sockets, so a hosted model reads Hermes' reply instead of answering it.
- `transcription_model`, when set, is asked for in the session
  (`audio.input.transcription`, or `input_audio_transcription` on a session in
  the older shape): some hosted servers send no transcripts until a model is
  named. The plugin starts a turn on each
  `conversation.item.input_audio_transcription.completed`.
- The check below still applies: a server whose transcripts of two sentences
  in a row don't match them is answering, not reading, and the call ends with
  that reason.

### A speech server is settings, not code (plugin 0.174+)

What a server needs beyond its address is three optional names, so a new
OpenAI Realtime server needs no plugin change:

- `model` goes on the address as `?model=`, unless the address already
  names one. The status's `url` is the set address as `ws(s)://` with its
  path, without the model the dial adds.
- `voice` is set on every `session.update` that goes to the server
  (`session.audio.output.voice`, or `session.voice` on a session in the older
  shape), on Classic's sockets and Local Live calls, the Watch's included,
  whether or not Hermes answers. A frame that names a voice keeps it.
- `transcription_model`, as above.

The servers Conduit offers by name are a file,
`dashboard/speech_server_presets.json`, served by `/speech-server/presets`.
An entry has an `id` and a `name`, a `url` (complete; Conduit gets it as it
is dialed, `ws(s)://` with the path) or a
`url_hint` (an example to finish, such as one with a workspace in it),
`needs_key`, `drive_turns` (the server has a model of its own, so Hermes
answers is the setting to start from), and optionally `model`, `models`,
`voice`, `voices`, `transcription_model` and `docs_url`. Picking one writes
those into `voice.speech_server`; nothing else knows about presets, so a
server that isn't listed works the same once its fields are filled in. An
entry whose `url` can't be dialed, or that has no name, is left out.

The test's `abilities` is what the server's first event says about it:
`{model, voice, answers_alone}`, each null when the event doesn't say.
`answers_alone` is true for a server that names a model and whose turn
detection starts responses, which is the kind Hermes answers is for; Conduit
offers the switch there without waiting for a call.

`speech_server.drive_turns` in the status routes says whether the switch is
on. Local Live's status has `answers_alone`: true once a call's response
ended with the model address not asked since the call began and the switch
off, which is how Conduit knows to offer it.

### A speech server whose own model answers (plugin 0.175+)

`voice.speech_server.own_model: true` (a Boolean, Conduit's "The speech
server's own model answers" switch under Live > Local) has a hosted realtime
model hold a Local Live call in agent mode itself, the way Grok Live's does.
When the phone's call brings its agent setup (`conduit.agent`, which a
current Conduit sends before the `session.update`), the plugin sends the
server one `session.update` with the call's instructions and tools, the set
voice and transcription model, and the call's own turn detection, so the
server starts and interrupts its responses. From there:

- The server's audio, transcripts and responses pass to the call unchanged.
- A function call the server's model makes (`response.output_item.done` or
  `response.function_call_arguments.done`, once per `call_id`) goes to the
  phone as `conduit.tool.call`, and the phone's `conduit.tool.result` goes
  back as a `function_call_output` item, followed by one `response.create`
  once every call of the response has answered and no response is running.
- `conduit.agent.note` becomes a user item the model keeps without answering.
- The readiness check is still the phone's own turn. Its greeting, when
  there is one, is read aloud as written (an out-of-band `response.create`
  with the read-aloud instructions).

A call that brings no agent setup (Classic's hands-free option, Classic's
listen and speak sockets, the Watch) is run as with `drive_turns`: the
plugin runs the turns and the server reads the replies aloud, so the server's
model never answers without the call's instructions. The fast model isn't
asked on either kind of call. The status routes report
`speech_server.own_model`, and Local Live's `answers_alone` stays false while
it is on.

#### MiniCPM-o 5.5 full-duplex realtime (`map.realtime`)

Pick **MiniCPM-o 5.5 Realtime** from the speech server presets (or set
`voice.speech_server.protocol: map.realtime` with `own_model: true`) to run
Live > Local calls against a MiniCPM-o 5.5 full-duplex server such as
Hyperflare (`minicpmo-flare-realtime`) or OpenBMB `minicpmo-serve`. The relay
dials with the `map.realtime` WebSocket subprotocol (`mode=omni` when video is
on, `mode=audio` when `video: false`), initializes `fc_duplex` with the call's
instructions, tools and a 16 kHz mono reference WAV (`ref_audio_file` when set,
or a built-in neutral voice reference), converts Conduit's 24 kHz PCM16 stream
to 1 s 16 kHz Float32 TDM units (keeping a 1 s silence pacer running while the
assistant speaks or runs a tool so speakerphone echo-gating never stalls speech),
converts 24 kHz Float32 `response.spoken.delta` audio back to PCM16, strips
reasoning blocks, pairs live 1 fps camera or screen frames (`conduit.video.frame`,
or a tiny dark placeholder frame while video is off so video can be toggled
mid-call without reconnecting), and bridges `response.tool_call.done` to
Conduit's voice tools.

Only `Live > Local` agent calls run on a `map.realtime` speech server: calls
that bring no `conduit.agent` setup (Classic's hands-free option and the Watch)
are closed after the readiness window with `"Start the call from Live > Local
in Conduit."`, and Classic's `/speech-server/socket` listen/speak connections
pass OpenAI-Realtime frames directly without `map.realtime` translation.

### Local Live on a read-back speech server (plugin 0.50+)

Some speech servers only listen and read text aloud, with no model of their
own: a response reads back the user text it's given, and a session that asks
for automatic responses (`turn_detection.create_response: true`) is refused.
The farm's fleet voice adapter is one. Such a server never asks the model
address for a reply, so the plugin runs the call's turns on the relay instead
(capability `local-live-read-back`), on the phone's socket and the Watch's
bridge alike:

- When the server refuses automatic responses for that reason
  (`realtime_live_unavailable`, or an error naming
  `turn_detection.create_response`), the plugin sends the call's
  session.update again with `create_response` and `interrupt_response` off.
  Conduit never sees the refusal.
- Each finished transcription (`conversation.item.input_audio_transcription.completed`)
  starts the call's turn, as the model address would. The readiness check's
  marker and a typed turn do too, so neither is read aloud.
- In agent mode (below) the call's fast model answers that turn instead of
  Hermes, exactly as on the model address: its words are read back the same
  way, its tool calls go to Conduit, and talking over it stops it. The
  readiness check stays Conduit's own turn, and with no fast model set, or
  one that fails before saying anything, the words go to Hermes after the
  "isn't answering" line (plugin 0.151.0). The Watch's bridge has no agent
  mode, so it keeps one Hermes turn per utterance.
- The reply, as it streams, goes back in sentences, one read-back
  `response.create` (inline input) per sentence, one at a time. The first
  sentence goes as soon as it ends; later ones join until they're 40
  characters, and text that waits 1.2 s goes anyway.
- Conduit sees one response per reply, however many sentences it takes, with
  its transcript spaced between them, and an empty reply as a response that
  begins and ends.
- A response the server starts on its own while a turn is open (a filler it
  says while Hermes works, as ConvFill does) plays on the call and opens the
  reply: its id is the reply's, the reply's sentences wait for its
  `response.done` and follow it spaced, and talking over it or the call's
  `response.cancel` stops it like a sentence (plugin 0.134.8).
- When the user starts speaking over the reply (`input_audio_buffer.speech_started`),
  the call stops playing it at once: the plugin cancels the server's response,
  drops its late audio, and ends the call's response as cancelled. Hermes' turn
  goes on until the speech is transcribed: words let it go and start a new
  turn, and a sound that transcribes to nothing has the reply go on, as a new
  response, from the sentence the user was hearing (estimated from the audio
  sent, so a reply the server had finished but the call was still playing comes
  back too). A server that says nothing of a noise gets the reply back 5 s
  after its `input_audio_buffer.speech_stopped`, or after the call's microphone
  went quiet when it doesn't send that either (Hugging Face speech-to-speech
  with faster-whisper); a microphone still loud after 10 s lets the turn go. A
  sentence noises keep cutting is said three times at most, then skipped. While nothing of the reply has been said yet, its first
  sentence waits the same way (10 s at most) and nothing is cancelled.
- The call's own `response.cancel` (the Interrupt button) stops the reply
  the same way and lets its turn go. It reaches the server even when no
  sentence is in progress: one the server finished may still be playing on
  the phone, and a server that keeps its microphone shut until its audio
  has played opens it again. A server's error saying there was nothing to
  cancel stays with the plugin.
- A cancelled response the server says nothing more about is over after 2 s
  if it hadn't started, or after 5 s without audio if it had. A sentence that
  wasn't cancelled and goes quiet (not started, or no audio) for 30 s is given
  up on.
- A server whose transcripts of two sentences in a row don't match them
  (sentences of five words or more, without digits) isn't reading back. The
  call ends with a reason: close code 4400 on the phone's socket, an `error`
  with code `refused` on the Watch's bridge.

Nothing changes for a server that answers by itself.

### Agent mode: a fast model in front of Hermes (plugin 0.49+)

One Hermes turn per utterance is slow to start talking. In agent mode a fast
model of your choosing holds the conversation and hands real work to Hermes
as background jobs, the way GPT-Live, Gemini and Grok calls do. Conduit's
Live > Local mode turns it on; Classic's "Hands-free on your speech server"
keeps one Hermes turn per utterance.

Set the fast model in the profile's config (Conduit's Local settings write
it). Any OpenAI-compatible chat-completions server works, local (llama.cpp,
vLLM, Ollama, LM Studio) or remote. Plain `http://` only reaches private,
Tailscale and LAN addresses, since the key goes with every request.

```yaml
voice:
  local_live:
    front_model:
      base_url: http://10.1.10.52:8080/v1   # /chat/completions is added
      model: qwen3-4b-instruct
      api_key: sk-...                        # optional; or api_key_file
      reasoning_effort: none                 # optional: sent as "reasoning_effort"
      audio_input: true                      # optional: send raw 16 kHz WAV soft tokens
      vision: true                           # optional: attach live 1 fps video / photos
      speech_url: http://10.1.10.52:8011/v1  # optional: direct HTTP /audio/speech (no WS server needed)
      speech_model: minicpm-o-5.5-speech     # optional: model name for speech_url
      speech_voice: default                  # optional: voice name for speech_url
      headers:                               # optional: extra request headers
        x-opencode-session: conduit-local-live
```

With `audio_input: true` (capability `local-live-omni`), the active user
utterance is sent directly to the fast model as an `input_audio` WAV block
(preserving tone, pacing and names) and normalized to plain text in the call's
saved history once the turn finishes so multi-turn prefix caches and
single-audio-slot servers such as Hyperflare (`flare run`) work across every
turn and tool call. With `vision: true` (capability `local-live-video`), the
freshest 1 fps camera or screen frame (`conduit.video.frame`) or one-shot
photo joins that turn as `image_url`. When `speech_url` is also set (for
example a second `flare run` process serving `minicpm-o-5.5-speech` on
`/v1/audio/speech`, including 32-bit IEEE Float WAV output), Local Live runs
end-to-end over HTTP/SSE (`omni_direct: true` on `GET /local-live/status`)
with built-in voice activity detection and barge-in — no separate WebSocket
speech server is needed.

`reasoning_effort` goes in the request body as `reasoning_effort` (for a
model that thinks before it answers: `none` asks for no thinking). Conduit's
Local settings set it as Thinking; unset, nothing is sent and the model
decides. `headers` adds headers to every request, for a provider that asks for
one, and is set only here. The plugin's own headers (`Accept`,
`Authorization`, `Content-Type` and `User-Agent:
Hermes-Conduit-Notifier/<version>`) can't be replaced. For example, OpenCode Go
(`base_url: https://opencode.ai/zen/go/v1`) wants an `x-opencode-session`
header and `reasoning_effort: none` for a fast non-thinking reply.

How a call runs:

- On connecting, Conduit sends `{"type": "conduit.agent", "instructions",
  "tools"}` (the call's live-model instructions and its tools: start_job,
  list_jobs, cancel_job and the rest). The plugin answers
  `{"type": "conduit.agent.ready", "tools": n}`.
- Each utterance the speech server asks about goes to the fast model with
  the call's own conversation (the server's history and system prompt are
  not used) and streams back as it arrives. `<think>` blocks are dropped.
  The speech server never sees a tool.
- A tool call goes to Conduit as `{"type": "conduit.tool.call", "call_id",
  "name", "arguments"}`; Conduit runs it and answers `{"type":
  "conduit.tool.result", "call_id", "output", "speak"}`. start_job answers
  as soon as the job runs, in the call's chat with its job card. A call that
  waits more than 30 seconds tells the model it is still running; a result
  that comes after that, with `speak` true, is handed back as
  `conduit.tool.late` and Conduit says it as an update.
- A job's outcome comes back the way Grok Live's does: once the call is
  quiet, Conduit sends it to the speech server as a user item plus
  `response.create`, and the fast model tells you what Hermes found.
- `{"type": "conduit.agent.note", "text"}` adds context the model keeps
  without answering (a message typed in the call's chat).
- The readiness check is still answered by Conduit. With no fast model set,
  or with one that fails before saying or doing anything, the utterance goes
  to Hermes as a turn instead.
- A reply is finished only by `[DONE]` or a finish reason of `stop`,
  `tool_calls` or `function_call`, never by the connection closing. One that breaks off after
  the model said something or ran a tool is a failure, and never goes to
  Hermes, which could do the tool's work again: the model address ends its
  stream with an error (`local_live_reply_failed`, or a 502 for a reply that
  doesn't stream), a read-back server says the finished sentences and drops
  the rest, and the model's conversation marks the reply cut off. A tool
  call cut off mid-arguments never runs (plugin 0.228.2).
- On a read-back speech server (above), which never asks for replies
  itself, the plugin asks the fast model for each transcription on the
  relay, with the same tools, history and fallback (plugin 0.151.0).

An engine that runs its own fast model (Pipecat behind the relay, say) uses
the same tools with the Local Live key:

| Method | Path | Returns |
|--------|------|---------|
| GET | `/api/plugins/conduit_push/local-live/v1/tools` | `{in_call, instructions, tools}`: the call's tools, chat-completions shape |
| POST | `/api/plugins/conduit_push/local-live/v1/tools/call` | `{name, arguments}` in, `{output}` out; 409 with no call |

Job outcomes reach such an engine on the relay as a user
`conversation.item.create` plus `response.create`. `GET /local-live/status`
adds `front_model: {configured, available, base_url, model, has_key,
reasoning_effort, reason}`, and the capability is `local-live-agent`.

### Local Live on the Apple Watch (plugin 0.48+)

A Watch call on Local Live uses the same server, key and model address. The
Watch runs the phone's Local Live session through the call grant's audio
bridge (engine `local_live`, capability `watch-local-live`), and this host
relays its audio and events to the speech server. When the server asks the
model address for a reply, the turn goes to the Watch's call, and this host
runs it as a spoken turn in the bot's Bot Chat (plugin 0.250+: found by its
title, as Conduit finds it, and never made here), since a Watch can't run a
Hermes turn. A bot with no Bot Chat yet, or one that can't be resumed, gets a
chat of the call's own ("Watch call", with a short tag after it on the
gateway's listener), as before, and so does a call whose grant was opened
with `fresh_chat` (capability `watch-fresh-chat`). A turn sent while another device's turn runs
in the Bot Chat waits behind it, and the Watch says so. Only the readiness
check's ask goes to the Watch, which answers it with its greeting. A Watch
that rejoins on the same grant sends `resume_session_id` (from
`started.session_id`) and carries on in that chat. The grant's end closes the
call's view of the chat; it stays in Hermes' history.
`GET /watch-audio/status?profile=` reports `engines.local_live`, and a grant
lists `local_live` once Local Live is available for the profile and the
dashboard serves Hermes' chats.

A Watch whose start says `"approvals": true` answers Hermes' approval
requests on its own card (plugin 0.50.1+, capability
`watch-local-live-approvals`). Any other Watch is told to answer in the chat,
as before.

- Host to Watch, as events on the call's stream:
  - `{"type": "conduit.approval", "id", "command", "description", "choices", "pending", "cut"}`
    shows the chat's oldest pending request. Hermes answers its oldest
    first, so requests come one at a time.
  - `conduit.approval.gone` (with its `id`) takes the card away. That happens
    when Hermes withdraws the request (`approval.cancelled`, or a
    `request.cancel` naming it when Hermes asked by server request), the
    turn ends, or Hermes' own approval timeout (`approvals.timeout`) passes.
  - `conduit.approval.done` (`id`, `resolved`) answers the Watch's answer.
- Watch to host: `{"type": "conduit.approval.answer", "id", "choice"}`, where
  `choice` is one the card offered. It goes to Hermes as `approval.respond`.
- `choices` is `["once", "deny"]` only while exactly one request is pending
  and its command is shown whole (up to 2,000 characters). Otherwise it is
  `["deny"]`, because Hermes' queue can drop a request the plugin never
  hears of (one answered in Conduit), so with more pending the card might
  not be Hermes' oldest.
- The call says "Hermes needs your approval. It's on your Watch." once a
  reply, and the turn stays open: what Hermes says after the answer is
  spoken too. While the card waits, the plugin keeps the turn alive (an SSE
  comment on the model address every 20 s), up to Hermes' own timeout. A
  server that asks the model address without streaming can't be kept so,
  and a turn never lasts past 10 minutes.
- One answer at a time: a second tap, or a rejoined Watch's answer, isn't
  taken, and the next card waits, until Hermes has the first.
- The requests are kept by the call's chat, so a Watch that rejoins on the
  same grant is shown the one still pending, even one Hermes asked between
  the two streams.

## Voice call transcripts

Gemini Live, GPT-Live and Grok Live calls never run a Hermes turn, so nothing records
them. These routes let Conduit save a call's transcript as an ordinary session
in this profile's history, written straight into the session store. They never
start the agent or call a model. A resumed call appends to the same session.

| Method | Route | Returns |
| --- | --- | --- |
| POST | `/api/plugins/conduit_push/voice/sessions` with `{call_id, engine, session_id?, chat_id?, ring_id?, side_chat_id?, title?, turns: [{index, role, text, at?}]}` | `{ok, session_id, chat_id?, written, appended, created}` |
| GET | `/api/plugins/conduit_push/voice/chat-calls?chat_id=[&call_id=]` | `{ok, chat_id, calls: [{call_id, engine, turns?: [{role, text, at}]}]}` |
| GET | `/api/plugins/conduit_push/voice/tags` | `{ok, tags: {session_id: {kind, engine?, archived?, parent_id?, parent_title?}}, chat_calls: [{call_id, chat_id, engine?, started_at?, ended_at?}], chat_chains: {chat_id: [session_id]}}` |
| POST | `/api/plugins/conduit_push/voice/tags` with `{session_id, kind: classic or job, parent_id?, parent_title?}` | `{ok, session_id, kind, ...}` |
| POST | `/api/plugins/conduit_push/voice/archive` with `{session_id}` | `{ok, session_id, archived}` |
| GET | `/api/plugins/conduit_push/voice/summary?session_id=` | `{ok, available, text, covers}` |
| POST | `/api/plugins/conduit_push/voice/summary` with `{session_id, text, covers}` | `{ok, session_id, covers}` |

- Saved sessions keep source `desktop` and no model. Hermes uses a session's
  source as the agent platform and restores the stored model on resume, so
  typing into a saved call behaves exactly like any Conduit chat.
- Each turn's `index` counts from 0 within its `call_id` (at most 100,000),
  with no gaps, and a turn is sent only once it's final: it must have text,
  and an index never changes content afterwards. A row is append-only, so
  the host keeps each call's highest written index (for a session's last 500
  calls): indices at or below it are replays of a retried save and are
  reported as `skipped`, and new turns must continue right after it. A gap
  gets 400 instead of being stored out of order or lost. `written` is one
  past that highest index, where the next save starts. One caveat: the
  append and that record are two separate writes, so a failure between them
  can repeat a line on retry (it never loses one).
- A call attached to a chat (started in it, or a Hermes call from it) sends
  `chat_id`, the chat's stored session id, and no `session_id`. Its turns are
  kept with that chat in `state_meta` instead of a session of its own, under
  the same index rules, and the chat's own messages are never touched;
  `session_id` comes back null and `created` false (no session is made).
  `voice/chat-calls` lists them for the chat; turns come only for the one
  call named by `call_id`. `voice/tags` also lists every chat's kept calls
  (`chat_calls`, the latest 300, oldest first, with each call's first and
  last turn's time), so each device files those chats under Voice and draws
  their call cards; a host whose calls predate the list (or whose list is
  unreadable) reads it from the calls themselves. A chat deleted in Desktop
  leaves the list, and its calls are cleared, the next time it's asked for.
  A chat keeps its latest 50 calls of at most 2000 turns each.
  A compression gives a chat a new session id (Hermes'
  `compression.in_place: false`), and a call stays filed under the id it was
  saved to. So `voice/tags` names each call's chat by its newest id, with
  every id such a chat has had under `chat_chains` (first to newest; a device
  may hold the chat by an earlier one), `voice/chat-calls` answers for the calls of every id
  the chat had, and a save that names a later id of a call's chat continues
  that call where it is filed. A branch or a subagent's run is a chat of its
  own (hermes-conduit issue 4015).
  When the call ends it is written to the memory provider under the chat's
  session, but no session-end hooks fire: the chat goes on. A chat that no
  longer exists gets 422, and Conduit then saves the call on its own. Older
  plugins ignore `chat_id` and save a session as before.
- A chat call answered from a Hermes ring (`conduit_call_user`) also sends
  `ring_id`, and the host remembers the call was placed by Hermes. Each save
  of such a call hands its chat what the user said after the last thing the
  call passed to Hermes (a line linking `conduit://session/...`), as a hidden
  queued turn: the call's lines since then, newest kept within 6,000
  characters, and only when a user line in them has words. The chat answers
  `[SILENT]` when nothing needs doing. The host keeps how many of the call's
  turns the chat took, so a hand-off the chat didn't take (it was busy; tried
  again after 10 and 30 seconds) or a save that failed partway goes with the
  call's next save or Conduit's retry. A call has one hand-off on its way at
  a time: a save meanwhile adds its turns to it, so the chat hears every line
  once and none is skipped (one whose sender went quiet for two minutes
  lapses, and the next save starts another). The call's own lines with no
  user words after them wait for the user's next words. Without this, what the user said after
  the last hand-off (or on a voice mode that hands nothing off) never reached
  the chat that placed the call.
- A chat call that ran its requests in a side chat (one started from a long
  chat, notifier issue 1247) also sends `side_chat_id`, the side chat's
  session id, and the host advertises `voice-side-chat-recap`. Each save
  hands the chat the call's lines it hasn't heard, all of them, in the same
  hidden queued turn as a placed call's hand-off, under the same rules (newest
  kept within 6,000 characters, only once a user line has words, `[SILENT]`
  when nothing needs doing). The chat never sent the call's requests, so
  without it the chat would never hear what the call did. A call placed by
  Hermes keeps its own hand-off.
- A resumed call from a long chat (hermes-conduit issue 3916) appends to its
  session and, when the host advertises `voice-resume-side-chat-recap`, sends
  that session's `chat_id` and the new `side_chat_id` alongside `session_id`.
  The host recaps that call's own turns, the ones the new side chat ran, to
  the home under the same rules, and a later save may name a new side chat for
  the same reason (a resumed chat call's recap then names the new one, and
  recaps from that turn on: a call that ran in its chat first was heard
  there). A save that names no home (a reconnect, or an outbox save that
  arrives first) adds its turns to that call's record under the home it
  already names and the side chat the save supplies or the record already
  has, so the recap goes on. A record that finds a gap restarts at that save
  rather than stopping; the skipped turns stay in the row and the host logs
  the skipped range, not its contents. Each resumed call has
  its own record, so a second resume recaps only its turns
  and a replay hands nothing again; a save naming a chat that isn't one, or a
  malformed side chat id, still stores its turns and recaps nothing. The
  records a row leaves are cleared with it.
- A call saved as its own session (one not kept with a chat) is archived
  when its first save lands, with Hermes' auto-archive stamp
  (`auto_archived`), so Hermes Desktop's chat list doesn't fill up with
  calls. Typing into the row reopens it, and Hermes then un-archives it by
  itself, so a call continued as a chat comes back. A resumed call doesn't
  touch the flag, a retried first save finishes an archive its first
  attempt didn't get to (the call's tag records a done one with
  `archived: true`), and an archive the user sets or clears stays. Conduit keeps
  listing these rows with its calls, and Desktop's Archived view and search
  still find them. Hermes builds without the stamp leave the row listed.
- `voice/archive` archives a Classic voice chat (tagged `classic`) the same
  way when the call that started it ends; Conduit sends it. A pinned or
  already archived chat is left as it is (`archived: false`), and any other
  session gets 422. Such a chat may still be open when its call ends, so
  nothing reopens it: the next turn run in a voice chat archived this way
  (a call row, a Classic chat or a voice job's chat) un-archives it from the
  `pre_llm_call` hook, the way Hermes' reopen does.
- A voice job's chat (tagged `job`) is archived the same way once Hermes has
  answered what voice asked there: at the end of the turn, or when Conduit
  tags it after its call ended. Only while every request in it came from
  voice: a job's prompt, the Watch's next request, or words marked
  `(voice) `, as Conduit and the Watch send a job's corrections. A turn
  typed into it brings it back for good, and a pinned, archived, running or
  unanswered one stays as it is. The chat an unattached call took for its
  first request is the call's chat, never tagged a job (on the phone or
  the Watch), and stays listed.
- A create is idempotent per `call_id`: a retried first save whose response
  was lost continues the row it made instead of starting a second one.
- Appends and summaries go only to rows saved as voice calls; any other
  session id gets 422. A gone row's call record and summary are cleared.
- Conduit's labels (voice call, classic voice chat, voice job) and the resume
  summaries live in Hermes' `state_meta` table, which the agent never reads.
- The routes return 501 on a Hermes without a session store, 409 while the
  session is being compacted, and 422 when the session was deleted or compaction
  has closed it (Conduit then saves the call as a new session). Writes are
  capped at 120 a minute and reads at 600 for the whole dashboard (429 past
  that). Writes assume one dashboard process, as Hermes runs it. Each
  request gets 20 seconds; a store call that hangs past that keeps its worker
  busy until Hermes' own SQLite timeout releases it, and may still complete, so
  a 504 doesn't mean the write didn't land (a retried save skips what did). Writes are serialized per profile, so a slow
  store in one profile doesn't hold up another. A 404 only ever means
  the plugin is too old to have the route.

### Call end

A live call runs no Hermes turn, so on its own Hermes never learns that it is
over. Conduit saves a call only once it has ended (hung up, dropped or timed
out), so a save that stores new turns ends that call's session, the same way
Hermes ends a Desktop chat:

1. The `on_session_end` hook fires with `session_id`, `completed: true`,
   `interrupted: false`, `model` (the voice engine, such as `gemini-live`),
   `platform: "desktop"` and `reason: "voice_call_ended"`.
2. The memory provider named by `memory.provider` (Honcho, Mem0, …) gets the
   call: it is started for that session (with the session's title, as Hermes
   does), sees each exchange through `sync_turn`, then `on_session_end` with the
   call's turns, and is shut down. A turn missing either side (a greeting
   before you spoke, a question the call ended on) isn't synced, as in Hermes.
   A provider that opts in with `voice_archive_protocol = "conduit.voice-archive.v1"`,
   on a Hermes whose `MemoryManager` accepts `initialize_all(voice_archive_protocol=...)`
   and `sync_all(..., messages=...)`, gets the protocol on `initialize_all`, a
   `messages` list of `{role, platform_message_id}` rows per exchange on
   `sync_all` (which Hermes forwards to the provider's `sync_turn(messages=...)`),
   and `platform_message_id` on `on_session_end` rows. The ids are
   `conduit-voice:<call_id>:<turn index>`, so a retried save can be recognized.
   Without that support both sides fall back to the legacy calls: no
   `voice_archive_protocol` kwarg, `sync_all` without `messages`, and
   `on_session_end` rows with only `role` and `content`. A call kept with a chat
   syncs its turns under the chat's session and its receipts the same way, but
   ends nothing there: no `on_session_end` or call-end hooks fire, so the chat
   stays open.
3. The `on_session_finalize` hook fires with `session_id`, `platform` and
   `reason`, through Hermes' own `finalize_session`.

Only the call's new turns go to memory: a resumed call's earlier turns went
there when their own call ended. A retried save that stores nothing new ends
nothing. This runs in the background, one call at a time, so a slow provider
never holds up a save. A step that fails is logged and the rest still run. A
call whose end takes more than two minutes is left to finish on its own while
the next call ends; once three are stuck like that in a profile, that profile's
calls end without these steps until one finishes, and past 20 calls waiting a
call ends without them too (the log says so each time). A call that isn't saved
(saving turned off in Conduit, or no speech from you) ends nothing.

## Dictation words and corrections

Your dictation words and corrections (what speech to text heard, and what it
should write) live in one list per Hermes, in the root Hermes home's
`conduit-dictation-vocabulary.json`, shared by every profile and every Conduit
device. Hermes' own speech to text reads them on every recording through the
`pre_transcription` hook, and the live transcribe-stream socket gets the same
prompt. The lists hold at most 100 words and 100 corrections, each entry at
most 60 characters; blanks and repeats (ignoring case) are dropped.

- `GET /api/plugins/conduit_push/dictation/vocabulary` answers
  `{ok, vocabulary: {words, corrections, updated_at}}`. When this Hermes has an
  install identity it also has top-level `hermes_id` (the same value
  `/capabilities` and saved dashboards use) and `edits: true`, so Conduit
  knows this host accepts per-entry edits without asking for capabilities
  separately; otherwise those fields are absent.
- `PUT /api/plugins/conduit_push/dictation/vocabulary` replaces `words` and/or
  `corrections` (a list left out stays as it was), and
  `POST /api/plugins/conduit_push/dictation/corrections` learns one
  `{heard, written}` pair. These older whole-list routes stay compatible.
- `POST /api/plugins/conduit_push/dictation/vocabulary/edits` applies one
  device's changes without replacing the whole list. Its body has all of
  `hermes_id` (string) and `add_words`, `remove_words`, `set_corrections`
  (`[{heard, written}]`) and `remove_corrections` (arrays; all four are
  required, empty lists allowed). `hermes_id` must match this host's current
  identity; a missing host identity or a different one is refused with 409
  before any change. Malformed bodies and requests that would exceed the
  100-word or 100-correction limit are refused with 400 without changing
  anything (existing entries aren't evicted); the JSON body may be up to
  256 KiB.
  Edits are atomic under the store's lock and matched case-insensitively per
  word and per heard phrase: removals run first, then additions/sets, so a
  later edit for the same word or heard phrase replaces the earlier one and
  replays change nothing. The reply has the same fields as
  `GET /dictation/vocabulary`, always with `hermes_id` and `edits: true`
  (the GET has them only when `hermes_id` is available). Capability `dictation-vocabulary-edits` is advertised only on a
  host whose `hermes_id` is available.

## Voice messages

Conduit sends a voice message Hermes writes out as one upload. The recording
goes into the chat's files, as any attachment does, and Conduit hands it over:

- `POST /api/plugins/conduit_push/voice-messages` with `{id, session_id, path,
  ref, seconds}`: Conduit's own id for the message (asked again with it, the
  message goes once), the chat, the file on this host and its `@file:`
  reference, and the recording's length. `busy` (`queue`, `steer` or
  `interrupt`, the chat's During a response) says what a running reply does with
  it. `turn_surface` is `POST /turn-surface`'s body without its `session_id` and
  `text_sha256`, for the turn's line about where the message was sent from. It
  answers at once with `{ok, id, state: "writing"}`. A recording in a folder of
  keys is refused (400), and so is one outside both the files folder of an
  install that has one (`HERMES_DASHBOARD_FILES_ROOT`) and the profile's
  `attachments/`; Conduit then sends the message itself.
- `GET /api/plugins/conduit_push/voice-messages/{id}` answers `writing`, then
  `sent` with the message's `text`, what Hermes did with it (`status`) and its
  `admission_id`; `failed` when it didn't go, or `unsure` when Hermes couldn't
  say, with an `error`. An outcome is kept for six hours, or until Hermes
  restarts.

Hermes' own speech to text writes the words, with your dictation words and
corrections, and the message goes from the host: the phone may be locked by
then. Two messages in one chat keep their order. A recording Hermes can't make
out, or a host with no speech to text, sends the audio without words. A reply
that is running takes the words alone with Steer or Interrupt, and with Queue
the recording waits its turn. Capability: `voice-messages`.

## Bot workstreams

**New to workstreams?** [Understanding Bot Mode](https://github.com/kaishi00/hermes-conduit/blob/main/docs/UNDERSTANDING_BOT_MODE.md) explains what they are, how they differ from Hermes' own delegation, and when to use which. This section is the full reference.

A bot's Bot Chat can coordinate work sessions of its own: you ask Furina for
something, she starts a workstream (a hidden chat on her own profile) and stays
free to talk while it runs, and its result comes back to her as a work update
she tells you about. It's on for every bot until you turn it off, and she does
quick things herself (lookups, Conduit's "Quick Things Here"), so a quick
question or a small task doesn't start a workstream. Change it in Conduit
(Edit Bot > Work) or here:

    hermes -p <bot> conduit-push work off
    hermes -p <bot> conduit-push work on            # lookups: she does quick things herself
    hermes -p <bot> conduit-push work on --policy open      # she does everything herself
    hermes -p <bot> conduit-push work on --policy strict    # she only coordinates
    hermes -p <bot> conduit-push work on --after-restart ask  # after a restart, ask before continuing
    hermes -p <bot> conduit-push work on --approvals ask    # workstreams ask before what can't be undone
    hermes -p <bot> conduit-push work on --coordination auto   # she keeps her workstreams in step on her own
    hermes -p <bot> conduit-push work on --model anthropic:claude-sonnet-5-5   # workstreams' model, new work to older ones too (bot: her own)
    hermes -p <bot> conduit-push work status

For every bot at once, this host has a default of its own (plugin 0.249.0+,
notifier#1251): a bot that never picked a setting runs it, a profile made
later included, and a bot's own setting still wins. `--all` sets that default
and every bot's own setting too:

    hermes conduit-push work off --default    # bots that never picked, new ones too
    hermes conduit-push work on --default --policy strict
    hermes conduit-push work off --all        # and every bot's own setting
    hermes conduit-push work status --default

- The Bot Chat gets `work_list`, `work_start`, `work_send`, `work_stop`,
  `work_read`, `work_close`, `work_note`, `work_propose`, `work_ask`, `work_reply`, `work_tell` and
  `work_directory` (behind
  Hermes' Tool Search). They answer in that bot's canonical Bot Chat, and
  name work by ref (W1, W2 for workstreams, A1, A2 for asks), never by session
  id, so a bot only ever reaches its own work.
- In the bot's other chats, a call's included (a long Bot Chat's call runs
  in a side chat of its own), `work_list`, `work_read`, `work_send` and
  `work_stop` reach the Bot Chat's workstreams too, so "use the revised
  numbers for the estimate" or "stop working on the estimate" said there
  reaches the workstream without saying it again in the Bot Chat, and the
  bot tells you whether it went through (asking which one first when two
  could be it). Only on your own words in that chat, quoted as theirs as the
  Bot Chat's sends are, so the same go-aheads hold; the workstream reports
  to the Bot Chat as before. A chat on a messaging platform (Telegram,
  Slack, email…), where others may write, only lists and reads them, and
  doesn't answer a question another chat asked.
  Starting and closing work stay the Bot Chat's, and a workstream still
  never changes another.
- The bot directory (`work_directory`, plugin 0.219.0+) says which of your
  bots has, maintains or can get a resource (a document, an account, an
  inventory, knowledge it keeps), so a bot asks the right teammate instead of
  you or all of them. It holds metadata only, never contents: a title, a
  short summary, aliases, a category and where it lives. A bot registers what
  it holds with `work_directory add` (a workstream with `work_progress`'s
  `holds`), and `find` searches it with no model call, ranked by whether the
  owner confirmed the entry lately. Finding an entry grants nothing: the
  contents still move only through `work_ask`, which can name the entry, and
  the owner's answer says whether it still holds it. Who may find an entry is
  set per category: My bots for the usual ones, Private (its owner and you)
  for identity, health, finance and access; a bot can only narrow that, and
  you widen it in Conduit (the bot's Holds list, and the category table in
  Settings). Entries nobody confirms in their check interval (180 days by
  default) stay findable, marked as needing confirmation, and the owner's
  Bot Chat note names at most two at a time. Each bot keeps up to 60.
- In a group room hosted on this Hermes with only its own bots in it, a bot's
  turn can use `work_list`, `work_start`, `work_send`, `work_stop` and
  `work_read` too, so it starts work from the room instead of asking for a
  hand-off. The workstream is the bot's like any other (Work panel, limit,
  Bot Chat note), and what it reports is posted back into the room as a
  message from "<bot>'s work" that @mentions the bot, through Hermes' room
  delivery for scheduled jobs, so the bot passes it on there. A report goes
  where its work was last sent from, the room or the Bot Chat, and one that
  can't be posted goes to the Bot Chat. Asks between bots, answers and notes
  stay the Bot Chat's, and a room with other people's agents in it starts no
  work.
- New workstreams run on the Workstream Model (Edit Bot > Work, or `work on
  --model`), with its reasoning level; Same as Bot Chat can take a level of
  its own, which runs the Bot Chat's model at it (plugin 0.229.0+). Same as
  Bot Chat is the model the Bot Chat is on now: switch the chat to another
  model and the workstreams started after that run on it too, on the Webapp
  as well from plugin 0.247.2 (there they stayed on the bot's own model).
  New work sent to an older workstream switches it to the Workstream Model
  as it's set now before its turn starts, unless you changed that
  workstream's model in its own chat; a running turn keeps its model.
  When your own words name another model for a task (what you
  said, the bot's SOUL.md, its notes), `work_start` takes `model` (as
  Hermes' `/model` takes it: `claude-opus-5-5`, `anthropic:claude-opus-5-5`)
  and `reasoning_effort` for that one workstream; the Workstream Model stays
  the default for the rest. The name is checked with Hermes' own `/model`
  in the bot's profile first: one it can't run starts nothing, and Hermes'
  reason, with the names it found, goes back to the bot. Conduit's Work
  panel shows the model on that workstream's card (plugin 0.179.0+).
- `work_start` with a `cwd` that isn't a folder on the host is refused
  (`no_such_folder`) instead of running in Hermes' own folder, where Hermes'
  terminal runs on the host itself (plugin 0.168.1+). Hermes' review after a
  Bot Chat turn (its skill tools, in a fork of the chat) runs under every
  What It Does Itself setting and takes none of the turn's quick steps, so
  the bot keeps skills from what you tell it there (plugin 0.168.1+).
- A workstream that hands part of its work to Hermes' delegate agents
  (`delegate_task`) keeps working while they run (plugin 0.163.1+). Hermes
  runs them in the background and gives the workstream their results as its
  next turn, so the turn that started them ends first: the workstream stays
  running, `work_list` says it's waiting for them (`waiting_for`), Conduit's
  card says so too, and the Bot Chat hears it finished only when the turn
  with their results ends. If no such turn starts within two minutes of the
  last agent ending, it settles with what it had said. A turn that failed or
  was stopped isn't held.
- A workstream can read the bot's other workstreams with `work_list` and
  `work_read` (read only, and not the asks between bots), so it can use what
  another found or made without the coordinator passing it on. It can't send
  to, stop or start work; if it needs another workstream to do something, it
  says so in its report.
- `work_list` says how much more the bot can take on (`capacity`, as the
  dashboard route below gives it) and what each workstream that holds a slot
  does in it (`slot`). It still returns the full list by default. For discovery, pass
  `compact: true` to leave out checklists and result excerpts. Links, errors,
  status, ownership and access rules stay the same. Compact also omits the
  result placeholder when the originating call gets to speak first. Use
  `work_read` with a ref for details, subject to the same hold. For a short
  status check only, `work_read(compact=true)` keeps the result, links,
  questions, user instructions, assumptions, sends, latest finding and
  change, and unsuccessful or unfinished steps. It counts omissions. Read
  without compact for the normal detail window before relying on evidence.
  `transcript=true` always requests the full view.
- With coordination on, the Bot Chat can refer to unchanged work by ref,
  status and age rather than repeat its task, progress and routine reports.
  This requires the same bot and chat to still be replaying the exact notes
  back to a full board. A missing or shortened note, restart, settings change
  or periodic refresh brings back the normal bounded board. User directions,
  dependencies, helper flags, deliveries, asks and decisions still appear
  under the same space limits. This never rewrites chat history.
- The same proof can shorten an unchanged wait on another bot. An incoming
  ask, a changed answer, a failed delivery or a user correction isn't a
  repeat. A completion wake already carrying a report and its routine
  findings needn't repeat those excerpts in that same turn's board; the
  exact update, worker revision and ledger IDs have to match. It never
  cancels a wake or removes the link, dependency or delivery evidence.
- Optional handling receipts are **not approvals**. For an ordinary, already
  approved yes or chosen option about workstreams, the Bot Chat can tag the
  actual follow-up to each idle owner with `work_send(decision="P1", …)`.
  Only a fresh, delivered turn counts, not a queued send. The worker verifies
  the action and supplies `applied="P1"` alongside a `work_progress` `changed`
  line with concrete evidence. The host checks the session and dispatch,
  journal and actual tool outcome (zero exit for terminal/execute_code or
  verified patch/write). A successful step is not proof of an external outcome.
  Only **after independently checking** the whole result for every target,
  the coordinator may acknowledge it with `work_propose(handled="P1",
  evidence={"W1":"exact changed line"})`. Never retry an action for tracking.
  No extra tool call is required for ordinary work. Tracking can cost more
  than it saves on short conversations.
- Only subsequent routine updates with the full decision still in replay
  can shorten it. The reference keeps its disposition, owner refs and exact
  choice. `work_propose(inspect="P1")` reads the original in Bot Chat only;
  it does not change anything or authorize another action. Restart, loss of
  the anchor, changed work/evidence or a new user message restores the normal
  board. No reduction for open questions, declines, dismissals, free-form
  answers, conditions or ambiguous receipts. If in doubt, check with the user.
- The Bot Chat's note says what each open workstream covers: its task in a
  few words, the folder it works in, and the files its instructions name or
  it reported changing. Finished work it has already heard from keeps its
  line for a day (up to six), under every coordination setting; finished
  work with news that open work left no room for is listed once with its
  result first, then heard from, and a seventh is listed on the next turn
  rather than waiting behind rows already heard. Work never heard from keeps
  its place after the day passes (a quiet day only delays it, oldest first,
  up to 30 days). The note
  says to send the next step of a job to the workstream that did the earlier
  part, finished or idle, since it keeps the job's context. `work_start`
  holds a new task against that before it starts anything: a title that is
  nearly the same (work that is running, or of the last ten minutes), a file
  both name (not when the two are known to be in different repositories or
  folders), tasks that share most of their words (work that is running or
  settled in the last six hours), or three shared words with work that
  finished in the last two hours (the next step of its job). Words count in any
  script; Chinese, Japanese and others written without spaces go by each two
  neighbouring characters. A match is
  refused with the workstreams and why (`similar_work`), so the Bot Chat
  sends the work there with `work_send`; `new: true` starts it anyway. Two
  starts at the same moment are held against each other too, so one task
  handed out twice at once starts once; two different parts of one request
  each start.
  A start that failed before it got a chat doesn't count, since nothing can
  be sent to it: the same `work_start` tries again.
- A workstream the plugin starts when a Bot Chat turn runs out of quick
  steps is named by Hermes' title model (`auxiliary.title_generation`)
  from your whole message and the steps taken, before it starts, so its
  card never renames itself; with no title model, or one that fails or
  takes over 8 seconds, it's titled from your message's first words. When
  your message doesn't say what the task is (it answers something earlier
  in the chat), the bot is told to send it the task in its own words
  with `work_send` and a `title`, which renames it (plugin 0.208.3+). A
  work link the bot copied with a wrong id, under a label naming one of its
  workstreams ("Open W32"), is put back with that workstream's own link
  before the reply is stored, so its card opens it.
- A Bot Chat reply to your message that shows a workstream's card, from a
  turn that called no work tool that acts (`work_start`, `work_send` and the
  rest; listing or reading doesn't count) and handed nothing on, is read by
  a helper model ("Conduit reply check" in Hermes' helper models; unset, the
  bot's own model). When it says work started or was sent ("On it … [Open
  W53]" over yesterday's finished work, with no call), the Bot Chat gets a
  work update right after: nothing started, so make the call now (the next
  step of a job to its own workstream with `work_send`) and tell you in a
  line, or stay silent when the reply only pointed at earlier work. If the
  check can't be read (provider error, timeout, or unparseable output), it
  fails closed and skips waking the Bot Chat (plugin 0.240.0+).
- At the end of a Bot Chat turn, memory providers that accept Hermes' `turn_author`
  get Conduit as the author of an automatic work update, not you. When your
  answer to a card arrives with reports, only the answer block goes to the
  provider as your message. The bot still sees the whole update. This needs
  a matching hidden message and a Work outbox entry for this chat from the
  last day. If a message arrives mid-turn, the user's correction stays theirs.
  This applies to `sync_turn`, not to plugins saving the prompt at turn start
  or reading the whole session separately.
- What Conduit puts in a workstream's own chat (its brief, what the bot passes
  on, another bot's answer) reaches memory providers with Conduit as the author
  too, and is left out of the user's messages in the history they're handed.
  What you write there stays yours, also beside such a note, when you paste one
  whole, or when you reply from the app. Your words quoted inside a brief stay
  in it, introduced as yours. Facts a provider already saved aren't changed.
- A work update stays hidden through the Bot Chat's compactions. A context
  engine that hands back the rows it keeps without their display kind
  (LCM-X 0.30.4) turned every work update it carried into what looked like
  your own message; the plugin puts each kept row's display kind back from
  the row it was (same id, role and words) before Hermes writes it, for any
  engine, and on its first start re-hides the ones already stored that way
  (plugin 0.241.0+).
  Words added to a running turn keep theirs too, so they don't come back with
  Hermes' wrapper around them.
- `work_progress` takes a step's state as done, doing or todo, and reads
  what models write for them (pending, in_progress, completed).
- `work_start` with `cwd` records the git repository that folder is in. When
  other running work is in the same repository, the coordinator is told and
  the new workstream's brief names them, so it leaves their changes alone.
  With `worktree: true` the workstream works in a git worktree of its own
  instead, on a branch of its own: Hermes' own subagent worktree
  (`<repo>/.worktrees/subagent-work-<bot>-<ref>-…`, branch
  `hermes-subagent/…`), on Hermes' local terminal only. A folder outside a
  repository, or a terminal on docker, ssh or modal, starts nothing and says
  why. Resolving the workstream removes its worktree only when it holds
  nothing (no commits, a clean tree); one with work in it is kept for you to
  merge, and Hermes' worktree sweep archives it once it's idle. Sent words
  again, a workstream whose worktree was removed gets it back at the same
  path. Conduit shows the branch on its card.
- A voice call's jobs, the phone's and the Watch's, are kept in their bot's
  registry too, as workstreams marked as a call's (`from_call`: `phone` or
  `watch`). The call starts and follows each job as before and tells you its
  result; the row journals its steps, settles with its turns and shows in the
  Work panel, where you can stop it or answer it. It never wakes the Bot Chat
  (the Bot Chat's note lists it as a call's job), never counts against the
  bot's running limit, keeps its own push and Lock Screen progress, may use
  the bot's memory and other bots like any chat, stays in the chat lists
  under Voice Jobs, and after a restart always waits for you. Watch jobs are
  kept as they start; the phone keeps its own with `POST /workstreams/adopt`.
  A bot whose workstreams are off keeps none. A call kept with the Bot Chat
  is a conversation with the coordinator, so its jobs are the coordinator's
  own workstreams (`started_in_call` in `work_list`). They count against the
  limit but are never refused for it (the call already started them), and
  they follow the workstreams' rules: no memory or other bots, which the
  coordinator handles. Their updates wait while a call is on in the Bot
  Chat (any call there), until it ends or two hours pass, so the call speaks each
  result first and the coordinator reports it in the Bot Chat after (its note,
  `work_list` and `work_read` leave their results out until then too); the Bot Chat's other updates
  go as usual. The phone also says when any such call ends
  (`POST /workstreams/call-ended`), Classic's included, which writes its
  turns into the chat rather than saving them; only a phone that quit
  mid-call, or whose end didn't get through, leaves them held the full two
  hours. The phone names the call (`call`), so only that call's own end releases
  its hold (a save doesn't), and a job of a call already over holds nothing.
- Bots work together coordinator to coordinator. `work_ask` asks another of
  your bots on this Hermes (by its name or profile) for an answer or a piece
  of work: it's an `ask_out` row in the asking bot's registry and an `ask_in`
  row in the other's, sharing one id, and it reaches the other bot's Bot Chat
  as a hidden, queued turn (after anything it's doing with you; nothing holds
  its chat). That bot answers with `work_reply`, itself or with one of its
  workstreams' reports, and the answer goes back where the ask said: into
  the asking bot's workstream named in `for` (into the turn it's in, or a new
  turn when it's idle; behind its turn while it waits on you for an approval
  or a question, and then the asking Bot Chat hears the answer is waiting),
  or to its Bot Chat as a work update (to the Bot Chat too while that
  workstream is interrupted, by a restart or by you stopping its turn). A
  report given with `from` is the workstream's report even when a background
  process's notice started another turn after it: that turn's reply is kept
  after the report, never in its place. Before the answer is ready (work
  still running, your yes first), `work_reply` with `open` tells the asking
  bot where it stands and keeps the ask open for the answer; a reply without
  it closes the ask. Only a no-news heartbeat, `work_reply` with just `ref`,
  `open: true` and `routine: true` (no text), can wait without waking the
  asking bot. Its latest still-working signal persists until the asking
  Bot Chat runs naturally and replays the status, or the ask ends. No timer
  or extra model classifies it. Repeated signals can coalesce; an interrupted
  turn can show the same status again but cannot start another turn. Send
  any text, especially blockers, decisions, questions, dependencies, urgent
  updates or corrections, normally. An older linked receiver can still wake
  for the ordinary note. A workstream started or sent on for an ask (named, or
  the one ask the Bot Chat's turn was woken with) says whose ask it is when
  it reports, so its Bot Chat answers that bot with it. Only the Bot Chat asks: a workstream that
  needs another bot says so in its report, and the coordinator asks for it
  (`message_agent` is refused in a workstream too).
  Neither side leaves an ask lying. With the new way of working on (below)
  and Coordination on Ask Me First or Automatic, a bot whose ask nobody is
  working on is woken to start it or answer it, and you're told once if that
  changes nothing. The bot that asked is woken too, once nothing has worked
  on it over there for half an hour, or for four hours when that can't be
  told (a bot on your other Hermes, or one that hasn't said which of its work
  is on it). It asks where the work stands and never sends it again by
  itself, since it may have been done; each further wake for the same ask
  waits four times longer. If that wake changes nothing, you're told once,
  15 minutes later, or four hours later where it can't be told. No model reads
  anything for this.
  An answer that was saved as Hermes stopped, before the work that asked got
  it, is delivered once after the restart. If you or the bot closed the ask
  since, it's only kept.
  Closing an ask unanswered tells the bot that asked. An answer holds up to
  2,000 characters and a longer one is refused whole (never cut), so the bot
  shortens it or gives the path of a file with the detail. An ask whose wake
  Hermes refuses fails on both sides, and the bot that asked is told why. An
  ask to a Bot Chat in the middle of a turn reaches it when that turn ends,
  and the asking bot is told so.
  An ask is work the other bot takes on for you and starts right away, with
  its own tools and its own approvals, without you okaying it again in its
  Bot Chat. The asking bot's words are never your go-ahead for a step that
  can't be undone; the message of yours the asking Bot Chat was answering
  goes along, quoted as yours, and counts where it covers that step. It
  goes on into a workstream the bot asked starts or sends to for the ask
  (`work_start` and `work_send` take `ask`; the one ask a turn was woken
  with needs no ref), read from the ask, never from the bots' words. What a
  bot answers or tells another is data.
  The other bot needs workstreams on too: a bot whose workstreams are off
  has no coordinator to take an ask or a note, so the Bot Chat messages it
  with Hermes' own `message_agent`, which the policy lets through to such a
  bot (and only to one the plugin can name on this Hermes), and `work_ask`
  and `work_tell` say so when they're refused (notifier#799). Such a
  message is Hermes' own, so the hourly cap below doesn't count it. A chain of asks can't come back to
  a bot already in it, goes at most two bots deep, and one bot can ask or
  tell another 10 times an hour. The one way back is a question about an
  open ask: the bot asked can ask the bot that asked it with `about` (A3),
  one level deep, and the first ask stays open until it answers.
  `work_tell` sends another bot's Bot Chat a note that needs no answer (a
  status, a result), as a work update, without opening an ask. A note whose
  wake Hermes refuses is told back to the bot that sent it.
  From another of a bot's own chats (a normal Conduit or Desktop chat, or a
  Conduit Studio film chat, when the user asks there and that chat is not a
  workstream, a call's job, a group room, a shared messaging platform, a
  delegated child or a peer's forwarded chat), `work_tell` is a narrow
  one-way handoff to another bot's Bot Chat on this Hermes: only the selected
  words and/or one file (`attachment`), this bot and the source chat's link
  go, as a visible note in that Bot Chat and a hidden wake turn; it opens no
  ask, starts no workstream and gives no coordinator authority. Its durable
  receipt (`H1`...) is queued, delivered or acknowledged, with the
  destination and link; an explicit `idempotency_key` returns the same
  handoff on a repeat and sends nothing twice. A queued receipt retries on
  its own and across a restart, and is never called delivered before the
  entry is in that Bot Chat; a refused wake, a bot on another Hermes, a bot
  with workstreams off or no Bot Chat yet, and a Hermes that can't write
  keyed notes each name what the user can do instead. The recipient Bot Chat
  reads a handoff as data, not the user's go-ahead, and acknowledges it when
  its turn runs; the source chat gets a visible receipt for asynchronous
  delivery and acknowledgement.
- A Bot Chat asks and tells a bot on your other Hermes the same way, over a
  Link both Hermes marked as your own (Settings > Multiplayer > Links): it
  names the bot with that Hermes' name, as "Nahida on Linux" (a bare name
  finds it when no bot here and only one there has it). Marking the Link as
  your own is the go-ahead: any bot may ask any bot there, under the same
  chain and hourly limits (notifier issue 1617). The ask goes over the Link
  (`work.ask`), and the other Hermes writes it into that bot's registry and
  wakes its Bot Chat, which does the work its own way, with its own work
  setting, approvals and tool limits; nothing else crosses. A receipt marks
  the ask as delivered (the Work panel shows "Not delivered yet" until it
  comes), and the answer comes back as one from a bot here does. An ask to a
  bot there whose workstreams are off, or with no Bot Chat, fails and the
  asking Bot Chat hears why (`message_agent` doesn't reach another Hermes);
  so does one that Hermes didn't read within the mailbox's week, and one whose
  Link ends or stops being marked as your own before the answer comes back,
  or whose answer that Hermes couldn't send in time (notifier issue 1705).
  Closing an ask on either side tells the other. A Hermes whose plugin doesn't take
  these asks is never sent one: the bot is told to update the plugin there.
  Asks between different people's Hermes stay `conduit_ask_linked`, which no
  agent answers.
- Every new workstream's brief carries the coordinator's notes (`work_note`,
  kept in `<profile>/conduit/work-notes.md`, labelled as data, never as your
  go-ahead) and the message of yours the Bot Chat is answering, quoted as
  yours. A start from a work update quotes nothing, so an older message never
  passes for a go-ahead; a `work_send` quotes it the same way, so a yes you
  give in the Bot Chat reaches the workstream as yours. What counts as your go-ahead there follows the
  bot's `approvals.mode`: under manual, only your own words do (your quoted
  message when it covers the step, or what you write in the workstream), never the coordinator's
  instructions alone; under smart, Hermes' approvals decide; under off, the
  brief is enough.
- Workstreams can have approvals of their own (Edit Bot > Work, or
  `--approvals`): `chats` (the default) follows the bot's `approvals.mode`;
  `ask` holds them to your own words before a step that can't be undone,
  with Hermes' approval prompts too where the bot's chats have them (on a
  bot whose approvals are off in Hermes, the rule in the brief is all there
  is: Hermes can't ask in one session while its config says off); `off`
  turns Hermes' approvals off in each workstream's own session (Hermes'
  per-session `/yolo`, set before each turn the plugin sends and kept on its
  session row, never process-wide) and drops the rule from the brief.
  Switching back in Edit Bot turns it on again at once in the sessions the
  plugin turned it off in, so a turn you start there yourself asks too. A
  resolved workstream, or a change made with `--approvals`, turns back at
  its next turn through Conduit.
- The Bot Chat keeps its workstreams working together (plugin 0.154+). The
  plugin keeps a ledger of what happens in each one, with who said it: what
  a worker reports with `work_progress` (`found`, `assumes`, `changed`), what
  you write in a workstream's own chat, how each turn ended, and what the Bot
  Chat sent and whether it arrived. Each of her turns gets that as a board in
  her note, so when W2 finds something that breaks what W1 relies on, she can
  act before you tell her. A work update she has nothing to tell you about
  she answers with `[SILENT]`, and you see nothing. Coordination (Edit Bot >
  Work, or `--coordination`) sets how independently she acts in the turns
  she starts herself, a work update's: `ask` (the default) lets her pass
  information on and ask a workstream to check something, and has her ask
  you before she starts, stops or redirects work (the plugin refuses those
  in such a turn, and adds her words to a running turn without
  interrupting it); `auto` lets her do those on her own and tell you in a
  line; `off` is the Bot Chat as it was, passing reports on. When you write
  to her, she acts on your message under any setting. What she asks you and
  what you answer is kept with `work_propose`, so she doesn't ask twice:
  while a question about a workstream is open, the plugin refuses another
  about it (she can reword the open one with new evidence), a no stands for a
  day unless she tells you what came up since, and one decision that covers
  several workstreams is one question, your answer covering each (plugin
  0.158.0+). In Conduit an open question counts as "needs you" and shows at
  the top of her Work panel with Approve and Decline: a tap is your own
  answer, and on a yes she goes ahead; a question about work you've since
  resolved goes away by itself (plugin 0.168.0+). A question about no
  workstream (one she would start) that says nearly the same as an open one
  is refused like one about the same workstream, and with a dozen open she
  rewords one or waits (plugin 0.168.1+). Questions that can wait don't
  pause her: any chat of the bot's (not a workstream, nor a peer's chat
  forwarded over A2A) can ask one with `work_propose`, with two
  to four choices and the one she recommends, and it stays on your Needs you
  list past the turn and restarts until you answer or dismiss it, she
  withdraws it, or you delete its chat (filing the chat keeps it). Dismiss
  takes it off your list with no answer and doesn't wake her: it's never a
  yes, no or pick, her Bot Chat's board shows it dismissed, and she isn't
  let ask it again that day (plugin 0.195.0+; no wake from 0.214.2). Your
  answer (Approve, Decline or a choice) goes back to the chat that asked as
  a message she acts on, except a no to a question her Bot Chat asked
  itself and wasn't going ahead on, which only stays on its board. Under `auto` she may carry on
  with her recommendation meanwhile and undo it if you pick otherwise; under
  `ask` she waits, and she always waits on a step that can't be undone. A
  clarify question nobody answers in time (Hermes' `agent.clarify_timeout`,
  90 seconds by default and apart from the approval timeout; Conduit sets
  it in Settings, Workspace, Question timeout) (one asked as a question batch,
  outside a workstream) is kept the same way instead of expiring, unless one
  with the same words already waits (plugin 0.189.0+). Rewording one with
  `replaces` keeps its choices, recommended one and going ahead unless the
  call gives them (an empty `choices` makes it a yes or no). The chat that
  asked sees its open questions in each turn's note, and every spoken turn
  (a call, CarPlay, the Watch) hears all of them, so the user can answer by
  voice; an answer given in another chat goes to the chat that asked, as a
  tapped one does (plugin 0.191.0+). A
  workstream you keep her out of (Keep her out of this, on its card in
  Conduit) gets nothing from her and isn't stopped by her in a turn you
  didn't start. In Edit Bot → Work → Coordination, set how many automatic
  updates she can send each workstream per rolling hour (4, 8 by default,
  16 or 32). Higher limits can use more tokens and let loops run longer.
  Your own messages don't count. At the limit the update is refused, not
  retried. `work_send` returns `retry_after` in seconds. The plugin tries
  to alert your phone once per workstream per rolling hour, subject to
  notification settings. Tap to open the workstream. None of this changes what Hermes lets a workstream's
  tools do: approvals, dangerous-command rules and `/yolo` stay as you set
  them.
- While workstreams work, a helper model reads what they report (plugin
  0.155+). A work update only comes when a turn ends; in between, each new
  line in the ledger (a worker's `found`, `assumes` or `changed`, or what you
  wrote in a workstream's chat) is read against the bot's other open work,
  and when it could matter to another workstream the Bot Chat is told in a
  work update while the first is still running. Each turn's final report is
  read the same way, against what the other workstreams finished with
  (plugin 0.220+): a worker that noted nothing as it went still has its
  result checked, so a failing test is linked to the announcement that
  promises the broken feature. That update waits for the read (45 seconds
  at most), so the warning reaches the Bot Chat with the report, before it
  asks you anything. A read that fails (a rate limit, a timeout) is tried
  again after 20, 60 and 180 seconds, so one busy moment at the provider
  doesn't lose what it was reading. The helper only points: it
  never messages a workstream, and what the Bot Chat does about it follows
  your Coordination setting. It is one of Hermes' helper models ("Conduit
  work watch" under Models, or Watch Model under Coordination in Conduit's
  Edit Bot > Work), the bot's own model until you pick another; a small
  fast one is enough. It reads only when a bot has more than one
  open workstream and Coordination isn't off (work that finished, stopped
  or failed more than six hours ago and waits to be resolved no longer
  counts as other work, plugin 0.168.1+). In Edit Bot > Work > Coordination,
  choose a budget for this bot per rolling hour: Economy (10 helper reads,
  4 Bot Chat wakeups), Standard (30/12, unchanged by default), High (120/48)
  or Custom (1–240 reads and 1–120 wakeups). Higher limits can spend more
  tokens on both models. These limits do not cap total token spend or
  ordinary work completion updates, change concurrency or grant permissions. Each attempt counts, including
  retries and timeouts. Editing does not clear the last hour's usage. Past the read cap
  new lines stay on the board without calling the helper, and past the flag
  limit a flag is kept on the board and her next turn says so. Conduit's Work panel lists what she did to keep the work in step
  over the last day (what the helper flagged, what she sent on her own and
  whether it arrived, what she asked you), each with the lines behind it.
  `hermes -p <bot> conduit-push work status` prints the day's counts: reads
  and their tokens, flags, work update turns, and messages with how far
  each got.
- In the new way of working, and only with Coordination on Automatic, the
  helper instead decides per workstream whether
  a report concerns it, and the plugin puts the report in that one's inbox
  for its next turn, or into its chat at once when it can't wait. A
  workstream that knows who needs a fact sends it itself (`work_progress`
  with `inform`, alone or with the rest of its report); a note that can't go
  says why. One workstream may send another 10 notes an hour, and may start
  or join 10 turns an hour over all of them; past that a note waits in the
  inbox. The Bot Chat's own note has each fact once, with who it was passed
  to.
- What the Bot Chat does itself is decided by how long the work runs, not by
  which tool it uses. Under every setting it keeps its own tools: the work
  tools, `memory` and the memory provider's, and what shows you something or
  asks you, which shows only in the chat that calls it: `clarify`,
  `conduit_notify`, its cards (`conduit_show`; a review card of a workstream's options goes with
  `for` set to it, and the user's marks go to it), Apple Maps (`conduit_maps`,
  navigate's Go button included) and the password vault's unlock, save-login
  and code prompts (`browser_vault`). The browser the bot shares with you in
  Conduit for desktop is the Bot Chat's own too (`desktop_preview`,
  `drive_preview`, `annotate_preview`; 0.212.1+): Conduit answers those only
  for the chat a window shows, which a workstream's rarely is (one the user
  has open is answered like any chat), so the Bot Chat uses it itself for as
  many steps as the task takes, and none of them counts as a quick step.
  Strict ("Only Coordinates") leaves it
  only those. Lookups ("Quick Things Here") also runs any other tool, reads
  and changes alike, under the bot's usual approvals, for 5 steps of a turn
  or a minute of those steps running (the user can pick 10 or 20 steps per
  bot, `quick_steps`, with 12 seconds for each; only the time the tools take
  counts, never the model's thinking between them, so a slow model gets its
  whole step count, plugin 0.172.4+, nor the time you take to answer an
  approval a step asks for); the step after that doesn't
  run, and the plugin starts a workstream for the rest itself, with the turn's
  ask, the steps it took and what each returned, cut short (0.172.4+), so
  the bot only says so (when it can't, similar
  open work or the running limit, say, the bot is told to), and `delegate_task`
  always goes to a workstream. Open ("Everything Here") runs everything in
  the Bot Chat and starts workstreams when it judges the work long or you ask.
  Calls through `tool_call` count by what they call. `message_agent` is
  refused there in favour of `work_ask`, except to a bot whose workstreams
  are off, which takes no asks (it takes no step either).
- A workstream writes its report for you, in its own chat, which you can open
  and answer. The Bot Chat's update carries a short line of it and the chat's
  link (`work_read` gives the coordinator up to 2,000 characters of it).
  When the workstream's turn showed cards in its chat (a map, a forecast),
  the update says so, and the coordinator shows the same cards in the Bot
  Chat with `conduit_show {"from_work": "W3"}`. When its report names two
  or more pages or pictures, the plugin builds a review card of them (one
  option per file, labelled from the file's name) and the same short call
  shows it. A model that writes a `conduit_show` call out as text in its
  reply instead of making it (weak models do, since Hermes puts a plugin's
  tools behind its tool-search bridge) still gets its card: the plugin
  shows the call itself and leaves the board's line in the reply, which
  Conduit draws. One whose text names that review's files shows the review.
  A workstream keeps a checklist with `work_progress` (its only work
  tool), which the Bot Chat's digest shows, Conduit's Work panel lists, and
  Conduit shows as the Tasks line in the workstream's own chat. The
  workstream also marks a result you should look at first (a draft, a diff) as ready. `work_progress` stays offered while
  the bot has a registry, so turning workstreams off doesn't take it from one
  that's running; anywhere but a workstream it answers that it's only for one. The Bot Chat's own work tools
  are offered while workstreams are on and a Conduit uses the profile (or work is already under way), so a
  host no Conduit uses doesn't carry their schemas on every request.
  When a Bot Chat workstream has only a finite build, test or background job
  left to wait for, its brief asks it to start one bounded `terminal` with
  `background=true, notify=true`, keep the logs, and end the turn with exactly
  `Waiting for proc_0123456789ab.` (the actual handle). A matching successful
  terminal receipt with completion notification in that turn keeps it running
  without a finished report. Hermes, not a polling model, delivers the result.
  An alternative for a worker that already marked its turn as routine progress
  with a final native `conduit_notify(progress_only=true)` is exactly `Still working.`
  It requires one verified notified launch in that turn (or, in a follow-up
  that launched nothing, the verified wait it interrupted, its job still
  running), a completed turn, no new ledger
  events or unresolved steps, no pending screen/review and no competing agent.
  Don't add a notification just for this. Any other prose follows the usual
  report path. The brief requests concise evidence, not truncation of history.
  Missing proof leaves `Still working.` on the normal report path. An
  explicit handle with a missing receipt is reported as failed, and so is a
  marked `Still working.` in a follow-up that interrupted a verified wait and
  also launched a job Hermes won't report. A follow-up
  that interrupted a verified wait can end with the same exact handle, or a
  marked `Still working.`, if
  Hermes still has that live, notified process with the same owner. It keeps
  the original stall deadline and never launches the job or subscribes again.
  No bare handle, historical result or process list authorizes a new wait.
  After
  four hours without a new turn a single reminder asks the worker to verify
  the job. Restart recovery surfaces the handle for reconciliation rather
  than starting the job again. This does not cancel an OS process, force a
  foreground command into the background, or replace interactive prompts.
  Report blockers, human input and decisions immediately, not as a wait.
  A workstream doesn't save to the bot's `memory`: what's worth keeping goes
  in its report, and the coordinator decides what to remember.
- The bot's screen (Hermes' Bot Screen, on a Linux host): one of the bot's
  chats drives it with `computer_use` at a time, whichever it is (the Bot
  Chat, a workstream, any other chat; a delegated child counts as the chat
  that delegated it). The first to use it keeps it until its turn ends, or
  until it hasn't touched it for 10 minutes; any other chat's `computer_use`
  is refused, naming who has the screen. The browser tools aren't held, nor
  is a `computer_use` sent to the user's own computer with `device="user"`
  (Run on this computer in Conduit for desktop). A
  workstream refused the screen gets a message in its chat once it's free,
  the one that waited longest first (up to 20 waiting per bot; past that it
  isn't promised one). One that can't be told yet is tried again after a
  growing pause. On a host with a real desktop and no Bot
  Screen, every bot drives that one desktop, so the hold covers them all.
  The Work panel shows which workstream drives the screen now, apart from
  which one used it last. A workstream that needs you on the screen (a
  sign-in, 2FA, a CAPTCHA, a payment) says so with `work_progress`'s
  `screen` and ends its turn: its card in Conduit shows what to do, with the
  screen one tap away.
- A workstream's turn sends no push of its own: the Bot Chat's reply about it
  is the one push. Its approvals and questions still come from the workstream,
  as the one push for each, titled with its ref ("Approval needed · W3 ·
  Login bug" with Chat names or Full previews), also for work a group room
  started and for an approval one of its helper agents asks, whatever the Bot
  Chat answers: the Bot Chat hears of the wait too, but its answer to an update
  that only says so sends no second push. A wait whose push was dropped (a
  full queue, a lost pairing) leaves the Bot Chat's answer to tell you.
  A Bot Chat's answer to another of your bots sends no push
  either: to its ask or its note (`work_tell`), or to a report from work it
  started or sent on for that bot's ask (`ask` set), while the ask is open.
  The bot that asked tells you, once. A turn that writes a push with
  `conduit_notify` still sends it, and the reply still shows in the chat.
  You answer an approval in the workstream's chat or on its card. A question
  you can also answer from the reply field on its card, or in the Bot Chat:
  the bot passes your answer on with `work_send`, and that answers the
  question rather than waiting behind it. Only a Bot Chat turn your own
  message started, written after the question came, passes one on, so the bot never answers it alone, and
  what a group room says never does.
- Up to 4 run at once per bot by default (plugin 0.157.9+; 2 before), 1 to 12
  in Edit Bot > Work or with `--max-running`; a bot with a saved number keeps it. The registry is
  `<profile>/conduit/workstreams.db`, with a journal of each workstream's
  tool steps and an outbox of every turn sent into a chat.
- Background jobs end with Hermes, and their notice with them. A workstream that
  waited for one goes on after the restart with a turn that names those jobs, to
  check where things stand and start again only what's still needed. Work that
  Restart Now in Conduit stopped goes on the same way; what you stopped yourself
  stays stopped.
- After a restart, a clean one or a crash, work that was running is marked
  interrupted and sorted by its journal, once the dashboard is up. (A clean
  restart's own stop isn't taken for yours, and a step it cut off counts as
  never finished.) If nothing that could change things
  was in flight when it stopped (only lookups, or nothing at all), it's
  continued once with a note saying which steps already finished; a second
  restart before a turn of it ends leaves it for you. If a step that can
  change things was cut off (a command, a file write, a send; a `tool_call`
  counts by the tools it calls, and a step whose journal entry couldn't be
  written counts as one), it waits: the
  Bot Chat tells you, with a note it can `work_send` to check whether that
  step took effect. `work on --after-restart ask` leaves every interrupted
  workstream for you to decide. Hermes' own re-run of a crash-killed turn
  (`desktop.auto_continue`) is retired for workstreams, so nothing is redone
  blindly. Work updates a restart caught before they went out are sent
  again. A message into a workstream that Hermes never stored is sent once
  more if the workstream was continued; if it's stopped or idle it isn't
  resent behind your back (that would start a turn of its own): the Bot Chat
  hears it may not have arrived.
- It needs the Hermes dashboard to run plugins in its own process: under
  `plugins.isolation: host` the tools answer with that reason.

Conduit's Work panel reads and acts on a bot's work through these routes,
which skip the Bot Chat's model: your words go straight into the
workstream, as if typed in its chat, and the coordinator sees the change in
its next digest. A secondary bot is named with `?conduit_profile=`.

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/workstreams` | `{ok, policy, bot, bot_chat, bot_chat_agents, coordination, counts, max_running, capacity, resolved_count, workstream_sessions, workstream_sessions_rev, screen, work}` |
| GET | `/api/plugins/conduit_push/workstreams?resolved=1&before=<closed_at>` | `{ok, ..., work, more}` |
| POST | `/api/plugins/conduit_push/workstreams/<ref>/send` with `{text, how?}` | `{ok, outcome, work}` |
| POST | `/api/plugins/conduit_push/workstreams/<ref>/stop`, `/continue` or `/check` | `{ok, work}` |
| POST | `/api/plugins/conduit_push/workstreams/<ref>/pin`, `/unpin`, `/resolve` or `/reopen` | `{ok, work}` |
| POST | `/api/plugins/conduit_push/workstreams/<ref>/approve` or `/deny` with `{request_id}` | `{ok, work}` |
| POST | `/api/plugins/conduit_push/workstreams/<question>/approve` or `/decline` (`<question>`: an open question's id, P1, from `coordination`'s items or `/waiting`'s `questions`) | `{ok, id, status}`; `not_now` (409) once it's answered |
| POST | `/api/plugins/conduit_push/workstreams/<question>/answer` with `{choice}` (0.189.0+; a question whose card's `actions` is `["answer"]`) | `{ok, id, status: "answered"}`; `unknown_choice` (400) for a choice it doesn't offer, `not_now` (409) once it's answered |
| GET | `/api/plugins/conduit_push/workstreams/settings` | `{ok, policy, policies, quick_steps, quick_steps_choices, coordination, coordinations, auto_send_limit, watch_budget, max_running, max_running_limit, after_restart, workstream_approvals, chat_approvals, workstream_model, managed_work, managed_work_picked, managed_work_host, impact_route?, decision_model?, unavailable}` (`managed_work`: whether this bot runs the new way of working, on or off; `managed_work_picked`: whether its user chose; `managed_work_host`: this Hermes' default, or null; `impact_route` and `decision_model` only with it on; `policy`: off, strict, lookups or open; `policies`: the ones this plugin takes; `quick_steps`: the steps a lookups turn does in the Bot Chat) |
| POST | `/api/plugins/conduit_push/workstreams/settings` with any of `{policy, quick_steps, coordination, auto_send_limit, watch_budget, max_running, after_restart, workstream_approvals, workstream_model, managed_work, managed_work_host, impact_route}` | the settings as they are now. `managed_work` (on or off) is this bot's own pick; `managed_work_host` takes only `on`, for every bot that never picked, and leaves a choice this Hermes already has; `impact_route` (on or off) needs the new way of working on. Send `auto_send_limit` (integer 4, 8 by default, 16 or 32 per workstream per rolling hour) only when returned by GET and deliberately changed. Send `watch_budget` only if returned by GET and deliberately changed: both integer fields `{reads, wakeups}` together. Omit to preserve the current pair. |
| POST | `/api/plugins/conduit_push/workstreams/test-model` | asks the bot's decision model one made-up question: `{ok, works, why, format, model}` (`why`: a short code when it doesn't work); `missing` with the new way of working off |
| POST | `/api/plugins/conduit_push/workstreams/adopt` with `{session_id, title, via, goal?, chat?, result?}` (`via`: `phone` or `watch`; `result`: the reply of a turn that ended before the phone kept it, which settles the row; `chat`: the chat the call is kept with, so the Bot Chat's makes it the coordinator's workstream, `call` on its row; `call`: the call's own id) | `{ok, ref, adopted, work}`; the same call's session again answers with its row, `adopted` false; `taken` (409) for one of the bot's own workstreams' sessions; `invalid` (400) when `session_id`, `title`, `goal`, `chat` or `result` isn't text; `off` (409) when the bot's workstreams are off |
| POST | `/api/plugins/conduit_push/workstreams/call-ended` with `{chat, call?}` (a call kept with that chat ended, in any voice mode) | `{ok, bot_chat}`; `bot_chat` is true when the chat is the Bot Chat, whose held updates go 15 s later when the hold is this call's (`call`, the id its adopts named); 400 without `chat` |

- `work` lists every open (unresolved) row, however old: active work first,
  then the rest by when it last changed. Rows are workstreams, and asks to
  and from other bots (`kind` `ask_out` with `bot`, the bot it's waiting on,
  or `ask_in`). Each row has its status, checklist, the step it's on, its
  last result, `pinned`, `actions` (what you can do with it now) and
  `manage` (how you can file it). A workstream has `branch`, its worktree's
  branch, or "" when it has none. A workstream waiting on an approval has
  `approval` (`request_id`, `command`, `description`, `approvable`), the
  first one Hermes names by its request; `approve` (once) or `deny` answers
  that one, never another queued behind it. The command comes whole, as
  written; one that is empty or longer than 2,000 characters is cut, with
  `approvable` false, and only denied there (`approve` is refused with
  `deny_only`). Its chat still answers it too. A workstream also has
  `screen` (`controlling` while it drives the bot's screen now, `waiting`
  while it waits for it, else ""), `screen_used_at` (when it last used it,
  which says nothing about now) and `screen_ask` (what it waits on you to do
  on the screen, or ""), and `agents`: how many background agents it started
  that it's still waiting for, once its own turn has ended. Stopping it stops
  those agents too (plugin 0.164.14+). And `processes`: how many background processes its chat
  started still run (a dev server, a build), whatever its status (plugin
  0.248.0+), the ones started before a compaction included (plugin 0.248.1+).
- `bot_chat_agents` counts the background agents the Bot Chat itself started
  that still run (it delegates on Everything Here, or with its workstreams
  off), whatever the policy; Bots Home shows them on the bot's portrait.
- Work leaves the list when it's resolved: by you (`resolve`, refused with
  `still_running` while it's at work: stop it first) or by the bot
  (`work_close`). Nothing resolves itself. `resolved=1` lists resolved work,
  last resolved first, 50 at a time, with `closed_at` and `resolved_by`
  (`user` or `bot`); `reopen` brings a row back and tells the coordinator
  (not an ask closed without its answer: the bot asks again). The bot can't
  close work you pinned, or a workstream you reopened until it runs again. Resolving unpins it.
- `workstream_sessions` names every workstream's chat, resolved ones too, so
  Conduit keeps them out of its chat lists (not a call's jobs, which stay
  under Voice Jobs). `workstream_sessions_rev` names that list; a read with
  `?sessions_rev=` set to the one the client holds leaves the list out while
  it's still the same (issue 1732), since it grows with every
  workstream ever started and clients read the route often. `counts` has `working`, `needs_you` (approvals, questions and work a
  restart left for you, and screen asks), `ready`, `waiting` (asks to other bots) and `background`: the
  background processes the Bot Chat and its open workstreams' chats started
  that still run (plugin 0.248.0+), on the Resolved list too (plugin 0.248.1+).
- `capacity` says how much more the bot can take on: `{limit, held, free,
  working, waiting, needs_you, unclear}`. `free` is how many workstreams it
  could start now, by the very count a start is refused by, and the last four
  add up to `held`. `waiting` ones go on by themselves (a background job, an
  answer or their agents) and so keep their slot, whatever their card says;
  `unclear` ones have records the plugin can't read, and never count as free.
  An older plugin sends no `capacity`; show no free number then. `counts` stays
  as it was for older apps, whose `working` includes healthy waits; its
  `at_work` leaves them out and has a call's jobs, which hold no slot.
- `screen` says who holds the bot's screen now (`controlling`, null when
  nobody), who used it last (`last`) and who waits for it (`waiting`), each
  with `session_id`, `kind` (`workstream`, `bot_chat` or `chat`), `ref`,
  `title` and `label`.
- `check` (Check first) is offered when a restart cut off a step that can
  change things (`uncertain`): the workstream is asked to find out whether
  that step took effect and change nothing. `continue` after such a cut-off
  tells the workstream the step may have run, so it checks before running it
  again. Stopping interrupted work runs nothing. Work that's still starting
  offers nothing until its first turn begins, and Stop once it has been
  starting for two minutes since its chat was made.
- A refusal has `code` and `detail`: a 4xx for `no_such_work`, `not_now`,
  `starting`, `still_running`, `busy`, `open_elsewhere` (another window holds it), `mid_turn`
  (the process that holds it is mid-turn; nothing was sent), `maybe_sent` (Hermes may already have it
  queued; not sent again), `off`, `taken`, `missing`, `unknown_action`
  and `too_long`, a 502 (`hermes`) when Hermes refused it or didn't answer in time, and a 503
  (`unavailable`) when the session API isn't in this process.

### The new way of working (beta)

Off unless someone turns it on, so a plugin update alone changes nothing.
Conduit 2.8.0 and later, which has the screens for it, turns it on for the
Hermes it connects to (`managed_work_host`), and Edit Bot > Work has each bot's
own switch, which always wins (`managed_work`). An older Conduit never turns it
on. On a Hermes where a newer one did, it still works but draws it plainer: a
workstream's result as a System note, its brief as plain text. It reports as the
`managed-work` capability.

With it on:

- The user talks to a workstream in its own chat. What they settle there is
  that workstream's direction, and the Bot Chat hears it in one line.
- A workstream says itself when it waits, needs the user or is done. Its
  result goes to the Bot Chat once, without a turn to retell it.
- When the Bot Chat has something to do with a result, it says so as it starts
  or sends the work (`then`), and is woken once the work is finished to go on
  with it. On Ask Me First it still asks before it starts or stops anything in
  that turn.
- A wait lasts until its job or answer comes. Four hours without a new turn, or
  a job nobody can account for, wakes the Bot Chat once; up to 32 jobs can be
  out at a time. A job notice that never arrived is sent again.
- Done means it said so and gave its answer. It's put away by itself only when
  nothing came after that; otherwise the Bot Chat puts it away.
- With Coordination on Automatic, workstreams tell each other what matters:
  one names who should hear a finding, or a small model picks. A finding is
  passed on as data, never as permission. On Ask Me First, the default, no
  model reads along, and findings wait on the board for the Bot Chat's next
  turn.
- A workstream may ask another bot on the same Hermes for help with its task,
  and start or pass on separate work the user asks for in its chat.

That model is the bot's `conduit_work_watch` helper: Hermes' own choice, one
from its providers, or a name, endpoint and key. The endpoint decides the
request: `/systemone`, `/decisions`, or an ordinary chat. The findings it judges
go to that provider, which Edit Bot > Work says beside it. Plain http is taken
only on a private network, reads count against the bot's hourly budget, and when
the model fails work carries on without it. The key stays in Hermes' config and
is never sent back.

A bot's own pick is kept in `<its home>/conduit/passive-v1` (`on` or `off`),
the host's in `conduit-host-defaults.json`. For support, `off` in
`conduit/assignment-v1` or `conduit/worker-ask-v1` turns that one part off.

## Chat takeover

Hermes lets one app own a chat at a time. Hermes Desktop claims a chat on its
first turn and keeps the claim until the chat is closed there, so sending to
the same chat from Conduit is refused with "This chat is open in another Hermes
window/terminal". This route is what Conduit's **Take over** does: it drops the
other app's claim in `runtime/active_sessions.json`, under Hermes' own registry
lock, and Conduit's next send claims the chat.

| Method | Route | Returns |
| --- | --- | --- |
| POST | `/api/plugins/conduit_push/sessions/takeover` with `{session_ids: [..]}` | `{ok, status, surface?}` |

- `status` is `taken_over` (send again), `free` (nobody else holds it),
  `busy` (the other app is running a turn on it, it's a live worker or
  gateway whose turns can't be seen, or the gateway's ledger holds work on
  it; ask again shortly, nothing
  is interrupted; a marker that can't be read counts as running, and only a marker whose writer is provably dead, or a gone owner's marker that names no writer, is ignored) or
  `same_host` (this dashboard process still holds it on a runtime the next
  bullet's release didn't let go: a client on it, for example Conduit on
  another device or the web chat, work running, still building its agent, or
  closing; that claim is left alone).
- A claim this dashboard process holds for a chat runtime no client is
  attached to any more (Conduit's own earlier connection, after its socket
  closed) and that runs nothing (no turn running or marked, no question
  waiting, no delegated work, its agent built, not closing) is let go through Hermes' own release, and the
  route answers `taken_over`: Hermes usually reaps such a runtime or hands its
  claim on by itself, but one it kept refused that device's sends with no way
  out (plugin 0.195.1+). The runtime stays and its next turn claims the chat
  again.
- Hermes' gateway can also hold a chat with no claim at all: work it queued
  in its durable ledger (`session_admissions` and `worker_executions` in the
  profile's state.db), such as another bot's message (message_agent) running
  in a bot's Bot Chat. Hermes refuses every other send to that chat until the
  work ends, so the route answers `busy` without dropping anything, with
  `surface` `bot` for another bot's message and `gateway` for other work.
  Conduit says the bot is answering another bot and sends once it's done
  (plugin 0.77.6+). A ledger that can't be read is skipped (logged as a
  warning) and the claim rules apply.
- The other app writes its turn marker without the registry lock, so a turn
  it starts in the instant between the check and the takeover still loses
  its claim. That turn keeps running there; nothing is interrupted.
- Only Desktop and TUI claims are dropped while their owner is alive: they are
  the surfaces that write turn markers. A live claim from a CLI or kanban
  worker, a gateway, or with no surface answers `busy`, since a running turn there can't be
  seen. A claim whose owner process is gone is dropped whatever its surface,
  as long as no live claim of that kind also holds the chat.
- Only another process's claim is dropped; a claim without a valid pid is
  kept, since it can't be attributed. The other app isn't told: if you
  go back and send from Hermes Desktop, it still believes it owns the chat
  and doesn't see what you sent from Conduit until you reopen the chat there.
- `session_ids` takes 1 to 4 ids of one chat (its stored id and its live id),
  never ids of different chats.
  400 for a bad body, 501 on a Hermes without the ownership registry or turn markers, 503
  when the registry can't be read (ownership is never guessed), 429 past 60
  requests a minute, 504 if the takeover doesn't finish within 20 seconds (ask again: nothing is written after that, short of a write already under way).

The other way round (plugin 0.58.1+): a chat Conduit opened in the dashboard
holds its claim for as long as Conduit stays connected, which used to refuse
the same chat in Hermes Desktop's own process long after Conduit's turn ended.
The dashboard now lets go of Conduit's claim once the chat has been idle for a
minute: no turn running, nothing waiting on an answer, no delegated work, wake-up
or background process still to report, and no turn marker. The chat stays open
in Conduit, and its next send claims it again, or meets the usual refusal and
**Take over** if Desktop took it meanwhile. Only chats whose every client here
is Conduit count; a chat Desktop or the web dashboard also has open in this
process, and Bot Chats, keep their claim.

## A dashboard that relays its chats to the gateway (plugin 0.243.9+)

Since Hermes' 2026-12-03 canary, a standalone `hermes dashboard` with
`dashboard.sessions` unset (or `gateway`) hands every chat socket to its
gateway, starting a sessions-only `gateway run` when none runs, so the chats
and their agents live in that process, not the dashboard's. The plugin's
routes that read or drive a chat are answered there: Predictions
(`/predict`), side questions (`/side-question`), where a message was sent
(`/turn-surface`, `/turn-surface/discard`), the shared browser's close
outcome (`/browser/closed`), Desktop views (`/sessions/desktop-views`),
takeover (`/sessions/takeover`), the Watch (`/watch-tools/grant`,
`/watch-tools/revoke`, `/watch-tools/memory-off`, `/watch-audio/status`, `/watch-audio/prepare`), the
Work panel (`/workstreams…`) and the voice routes (`/voice/…`: a saved call's
hand-off, its tags, archive and summary), which share their writes and their
lock with the Watch's, so they stay in one process.
The dashboard forwards each to the gateway's own listener, which mounts the
same dashboard and plugin, on a one-use ticket from the gateway's control
socket (the grant Hermes Desktop calls a plugin's routes with), after its own
auth has passed. A gateway that can't be reached answers `503` saying so.
`dashboard.sessions: legacy` keeps the chats, and these routes, in the
dashboard.

## Chat history pages (plugin 0.121+)

Conduit opens a chat with Hermes' page of its newest rows. On a slow link most
of that wait is the page's bytes, even when the phone already holds every row
of it. This route reads the same page through Hermes' own route function and
sends each row the phone says it holds as its fingerprint alone, so only new
or changed rows cross the link.

| Method | Route | Returns |
| --- | --- | --- |
| POST | `/api/plugins/conduit_push/sessions/history-page?profile=` | Hermes' `GET /api/sessions/{id}/messages` answer, with `row_digests` and each held row as `{"conduit_known": fingerprint}` |

- The body takes `session_id`, `limit`, `offset`, `order`, `include_compacted`
  and `inline_images` (true or false) as Hermes' route takes them, and `known`: the
  fingerprints the phone holds (at most 500).
- A row's fingerprint is the first 24 hex characters of the SHA-256 of its
  JSON as UTF-8, keys sorted, no spaces (Python's
  `json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"))`).
  Conduit never computes one: it keeps the fingerprints `row_digests` sent. An edit, an `/undo` or a compaction changes a row, so the
  changed row comes in full: what Conduit puts together is Hermes' page row
  for row.
- Hermes' answers pass through: 404 for a chat it doesn't have, 400 for a bad
  `order`. 501 when this Hermes has no session routes to read; Conduit then
  reads Hermes' route itself, as it does with an older plugin. 504 when
  Hermes takes over 30 seconds, 429 past 120 reads a minute per profile.
  Every answer is `Cache-Control: no-store`.

## Chat usage (plugin 0.177.34+)

Conduit's Context sheet and its chat lists' Usage Details show one chat's
tokens and cost. Hermes keeps them on each session's row in `state.db` but
only sums them over days and models, so this route reads one chat's: its row,
the rows its compressions continued it into, and the subagent runs it
started. A branch is a chat of its own and isn't counted.

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/sessions/usage?session_id=&profile=` | `{session_id, newest_session_id, model, started_at, compressions, subagent_runs, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, api_call_count, tool_call_count, cost_usd, cost_status, last_turn}` |

- `cost_status` follows Hermes' own per row: `actual` (billed), `estimated`
  (Hermes' pricing table), `included` (a plan that doesn't bill per token),
  `partial` (some calls priced, so `cost_usd` is a floor) or `unknown` (no
  call priced: `cost_usd` is null, never 0, though Hermes stores 0).
- `last_turn` is the turn of the chat's newest saved answer, from the reply
  speed store (below), or null when none was kept for it: a turn still
  running, or an older one, never stands in. It has `{tokens_per_s, ttft_s,
  output_tokens, reasoning_tokens, seconds, input_tokens, cache_read_tokens,
  cache_write_tokens, calls}`. `ttft_s` is the wait for the first streamed
  chunk, null when nothing streamed or the turn was kept before the plugin
  noted it. `output_tokens` counts every call, those too short to time or
  with no timing included, while `tokens_per_s` (null when no call could be
  timed) uses only the timed ones, as `/sessions/reply-speeds` does. The
  other counts are 0 both for none and for a turn kept before the plugin
  noted them, so read `input_tokens` and both cache counts at 0 as unknown.
  An older plugin has no `last_turn`.
- 404 when Hermes has no row for the chat, 501 when its sessions table
  predates the cost columns, 504 past 10 seconds, 429 past 120 reads a minute
  per profile. Every answer is `Cache-Control: no-store`.

## Reply speed (plugin 0.204.0+)

With Show reply speed on, Conduit shows how fast each reply was written, in
tokens per second, beside it on the phone and the desktop. The plugin's
`post_api_request` hook adds each model call's output tokens (the provider's
own count) and writing time to its turn in the profile's
`conduit-reply-speeds.db`, the 20,000 most recently ended turns kept. A call is timed from
its first streamed chunk to its end; one with no streamed chunk, or one that
reports reasoning tokens (hidden thinking can come before the first chunk),
from the request, so a speed can read low but never high. Hermes' own
`avg_tps` averages the chat's last ten calls over their whole time, the wait
for the first token included, and isn't used.

With Show provider on, Conduit also names who served the reply when an
aggregator such as OpenRouter picked one ("via DeepInfra"): Hermes passes the
response's serving provider to the same hook, and each turn keeps the
distinct ones in the order they first served it, at most four. A call
without token counts still names its provider, so such a turn comes with
`tokens_per_s` null and its `providers`.

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/sessions/reply-speeds?session_id=&profile=` | `{session_id, replies: [{row_id, tokens_per_s, output_tokens, seconds, ended_at, providers}]}` |

- Each turn is tied to the reply it ended on: the chat's last assistant row
  with words between the turn's first call and its end (or the next turn's
  start), through the chat's compressions. A row belongs to one turn, the
  older one when two windows hold it. `row_id` is null for a turn whose
  reply isn't saved yet.
- 404 when Hermes has no row for the chat, 501 on a Hermes whose sessions
  table predates the cost columns, 504 past 10 seconds, 429 past 120
  reads a minute per profile. Every answer is `Cache-Control: no-store`.

## A chat's Kanban tasks (plugin 0.197.0+)

Conduit shows the Kanban cards a chat handed to the board above its composer,
on the phone and the desktop, so you can tell they're being worked on after
the turn that made them ended. Hermes stamps each card `kanban_create` makes
with the session that made it, and a worker's own cards inherit it. This
route reads every board (archived boards left out) for the cards stamped with
any of the chat's sessions through its compressions, read-only.

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/sessions/kanban-tasks?session_id=&profile=` | `{session_id, supported, tasks: [{id, title, status, assignee, board, board_name, created_at, started_at, completed_at, error}]}` |

- `supported` is false on a Hermes whose cards carry no session: Conduit then
  shows nothing rather than "no tasks". Archived tasks are left out, and
  `error` is the last failure only while the task is blocked.
- 400 without `session_id`, 404 when Hermes has no row for the chat, 504 past
  10 seconds, 429 past 240 reads a minute per profile. Every answer is
  `Cache-Control: no-store`.

## Reactions (plugin 0.206+)

A reaction the user puts on a message in Conduit (React on a reply, on the
phone or the desktop) reaches the bot at the start of that chat's next turn,
once: "Reactions the user added in Conduit since your last turn", with the
emoji and a quote of the message. It works in every chat, Bot Chat and its
workstreams included, on `hermes dashboard` and the gateway's session
authority alike, without Hermes' desktop switch for reactions. A reaction
doesn't start a turn by itself, and one taken back before the next turn is
never announced.

The bot reacts back with the `conduit_react` tool (an emoji, `messages_back`
for an earlier message, an empty string to take it back), which Conduit shows
on the message. Group rooms have neither: a reaction in a room isn't the
owner's alone. Like `conduit_chat_done` and the `conduit_page_*` tools, it is
offered only once a Conduit uses the profile: paired with the relay, or a
Conduit, Conduit for desktop included, that has exchanged with it in the last
30 days.

## Done chats (plugin 0.183+)

Conduit's Sessions list dims a chat marked done and lists it under the Status
filter's Done, on every iPhone, iPad, Mac and desktop signed in to the
profile. The user marks a chat from its row's menu or swipe; Hermes marks its
own chat with the `conduit_chat_done` tool (`done: false` opens it again) when
the user asks, or when their own instructions or a skill say to mark finished
work done. A mark stays until someone opens the chat again; a new turn
doesn't open it.

A mark keeps every id of the chat it was given (its lineage root, its session
and the sessions it continued through compactions), and any of them finds it.
Marks live in the profile's `conduit-chat-marks.json`, the newest 5,000.

| Method | Route | Body | Returns |
| --- | --- | --- | --- |
| GET | `/api/plugins/conduit_push/chats/done?profile=` | | `{done: [{ids, at, by}]}`, newest first; `by` is `user` or `agent` |
| POST | `/api/plugins/conduit_push/chats/done?profile=` | `{ids: [...], done: true\|false}` | `{mark}`, null once open |

- 400 for a body without the chat's ids or with `done` not a boolean, 429
  past 240 requests a minute per profile. Every answer is
  `Cache-Control: no-store`.

## Read Bot Chats and group chats

A bot or group chat wears an unread dot in Conduit until its chat is opened.
What was read is kept here, so opening it on one iPhone, iPad, Mac or desktop
clears the dot on the others within about a minute. A Bot Chat is read up to a
time on this host's clock, by its bot's profile name; a group chat up to an
event of its log. Marks only move forward, and live in the root Hermes home's
`conduit-bots-read.json`, shared by every profile, the newest 2,000 of each.

| Method | Route | Body | Returns |
| --- | --- | --- | --- |
| GET | `/api/plugins/conduit_push/bots/read` | | `{bots: {profile: epoch seconds}, rooms: {room id: seq}}` |
| POST | `/api/plugins/conduit_push/bots/read` | `{bots: {profile: seconds since it was read}, rooms: {room id: newest seq read}}`, either one alone too | the same, with these folded in |

- 400 for a body it can't read, 403 for one profile's native ticket (the
  marks are the dashboard owner's), 429 past 240 requests a minute. Every
  answer is `Cache-Control: no-store`.

## Pets: a bot's line through its pet

Hermes keeps a pet per profile (petdex mascots, `display.pet`), and Conduit
draws it: the floating pet on the desktop, a small one beside the working
line on the phone. With the `conduit_pet_say` tool the bot puts a short line
(one sentence, 140 characters at most, an optional tone of `info`, `wait`,
`error` or `success`) in its pet's bubble there for 5 to 120 seconds, 20 by
default: an aside while it works, never its reply. It's offered only while a
Conduit uses the profile and the bot has a pet turned on. The newest line is
kept in the profile's `conduit-pet-said.json`.

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/pet-said?profile=` | `{said}`: `{id, text, tone?, at, until}` while it shows, else null |

- 429 past 240 requests a minute per profile. Every answer is
  `Cache-Control: no-store`.

## Chats opened on Desktop (plugin 0.12+)

Conduit's Unread filter can count a chat as read when you have it open in
Hermes Desktop or the web dashboard on the same host. Hermes has no hook for
a client opening a chat, so the plugin wraps the gateway's `session.activate`
and `session.resume` handlers in the dashboard process. Per chat it keeps the
newest open (`opened_at`) and how long that chat then stayed the one its
Desktop connection had selected (`seen_through`), in
`<hermes home>/conduit-desktop-views.json` (at most 2,000 chats). It never
writes Hermes' own read flag, so Desktop's unread dots don't change.

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/sessions/desktop-views?profile=&since=` | `{ok, observing, reason, views: {stored id: {opened_at, seen_through, client, open?}}}` |

- An open counts when it comes over the gateway's WebSocket from a browser
  engine (Desktop's renderer or the web dashboard: a `Mozilla/` User-Agent);
  `client` is `desktop` when it also says `Electron/`, else `browser`.
  Conduit's own socket, the TUI and hosted rooms never count. The
  User-Agent is the client's own claim, so this is best-effort sorting
  among clients that already hold a dashboard login.
- A connection's selection moves with its next open and ends when its socket
  closes (noticed within 5 seconds). `open: true` marks a chat that is
  selected right now; its `seen_through` is the moment of the read. The host
  can't tell whether anyone is looking at the window, and Desktop also
  re-attaches chats after a reconnect.
- `observing` is false, with a `reason`, while the gateway hasn't loaded
  (`gateway-not-in-process`, also what `plugins.isolation: host` reports) or
  when a Hermes update moved those handlers or the socket's headers
  (`gateway-unsupported`). The
  wrapper never fails a call and always returns Hermes' own response.
- `since` returns only chats seen after that time (seconds since the epoch);
  a value that isn't a finite number returns every chat. 429 past 60 reads a
  minute per profile.
- An open is skipped when the gateway can't say which profile its chat
  belongs to, rather than guessed onto the default profile.

## Quiet while you read in Desktop (plugin 0.20+)

A reply that comes back within 2 minutes in a chat Hermes Desktop (or the
web dashboard) has selected on this host sends no "response ready" push:
you most likely watched it arrive there. A longer turn still pushes, since
you have likely walked away, and every other notification stays as it was:
other chats, background jobs, approvals, questions, failed turns and calls.
There is nothing to set up.

- The selection is the one [Chats opened on Desktop](#chats-opened-on-desktop-plugin-012)
  follows: each Desktop connection's selected chat, ended when it switches
  chats or its socket closes. The host can't see whether the window is in
  front, so a short reply in a chat left selected on an unattended Mac stays
  quiet on the phone (Desktop's own notification still shows on the Mac
  when its window is in the background).
- The dashboard publishes the selected stored chat ids, per Hermes home, in
  `<hermes home>/conduit-desktop-selected.json` (private to the user) when
  they change, and renews the file every 30 seconds while anything is
  selected. The turn hooks trust it for 45 seconds, so a stopped dashboard
  stops quieting anything.
- A turn's 2 minutes run from its `pre_llm_call` to its `post_llm_call`. A
  turn with no start time, a file that can't be read, or `plugins.isolation:
  host` (where Desktop views aren't observed) all push as before.

## Quiet while you read in Conduit (plugin 0.60+)

A reply that lands in a chat you have open in Conduit sends no "response
ready" push, on whichever device you have it open: chatting on a Mac or an
iPad no longer buzzes the paired iPhone and the Apple Watch for each answer
you just watched arrive. Conduit knows when it is in front, so a long turn
stays quiet as long as you keep using Conduit; one left running with nobody
touching or typing for 2 minutes pushes, like Desktop's rule. Every other
notification stays as it was: other chats, background jobs, approvals,
questions, failed turns and calls. There is nothing to set up.

- While a turn runs in the open chat, with Conduit's window active and the
  chat not covered by the list, Conduit holds the chat as on screen with
  `PUT /api/plugins/conduit_push/notifications/on-screen?profile=…` and
  `{"device": "mac", "session_ids": ["<runtime id>", "<stored id>"],
  "hold_s": 90}`, renewing it every 30 seconds while the turn runs and
  someone used Conduit in the last 2 minutes, and sending `"hold_s": 0` once
  nobody has. Low Power Mode and Low Data Mode stretch the renewal like
  Conduit's other polls, and the hold stays three renewals long. Nothing is
  sent while no turn runs.
- After the turn ends the last hold runs out on its own, so the reply's own
  hooks still see it. Leaving the chat or the app sends `"hold_s": 0`, and
  the next reply there pushes as before.
- Each device kind (`iphone`, `ipad`, `mac`, `vision`, `watch`, `windows`, `linux`)
  keeps its own file in `<hermes home>/conduit-on-screen/` (private to the user), so one
  device leaving never ends another's hold (two devices of the same kind
  share a file, and the later report wins). A turn longer than 30 minutes
  pushes whatever Conduit says. A hold longer than 10 minutes, a
  file that can't be read, or a turn whose hooks don't share the profile's
  home with the dashboard pushes as before. Capability `chat-on-screen`.

While you're using Conduit for desktop (plugin 0.223+), the phone gets no
reply pushes at all: the computer notifies you itself, so a reply doesn't
buzz both. "Using" means a Conduit window in front that someone typed, clicked
or scrolled in during the last 2 minutes, with the computer's notifications
on in Conduit's Settings. Approvals, questions, failed turns, calls, Pulse
and your scheduled jobs' runs still reach the phone.

- Conduit for desktop sends
  `PUT /api/plugins/conduit_push/notifications/computer-in-use?profile=…`
  with `{"device": "mac", "hold_s": 90}` (or `windows`, `linux`) to each of
  the host's profiles every 30 seconds while it's in use, and
  `"hold_s": 0` once it isn't. The report runs out on its own after
  `hold_s` (at most 10 minutes), in `<hermes home>/conduit-on-screen/in-use-<device>.json`.
  Capability `computer-in-use`.

## Muted chats (plugin 0.193+)

Mute one chat's notifications from its menu in Conduit (or in Conduit for
desktop): for 15 minutes, an hour, a day or until you unmute it. The plugin
keeps the mute and skips the pushes itself, so it holds on every paired
device, the Apple Watch included. A muted chat sends no reply push, no
failed-turn push and no automatic alert call for a failed turn, and a
background task it started finishes without a push. When Hermes compresses
a long chat into a new session, the mute still covers it; a branch, a reset
or a subagent's run is a chat of its own. Approvals, questions, calls and
Pulse still notify, because they wait on you, and scheduled jobs keep their
own switch (Cron runs, above).

- `GET /api/plugins/conduit_push/notifications/muted-chats?profile=…` lists
  the muted chats: each one's `session_ids`, `until` (epoch seconds, `null`
  for until unmuted) and `remaining_s`, so the app counts down on its own
  clock.
- `PUT` the same route with `{"session_ids": ["<runtime id>", "<stored id>"],
  "mute_s": 3600}` mutes a chat (up to 16 ids, a timed mute at most a year);
  `"mute_s": null` mutes it until unmuted and `"mute_s": 0` unmutes it. A
  client sends the chat's own ids, never a branch's parent: the plugin adds
  the chat's other sessions through compression, and both answers list them,
  newest included, so any id the client has finds the mute.
- The profile keeps them in `<hermes home>/conduit-muted-chats.json`
  (private to the user, at most 200 chats, ended mutes dropped on the next
  write). A file that can't be read mutes nothing, so a fault only lets a
  push through. Capability `chat-mute`.

## Cleared on every device (relay 0.35+)

The plugin checks each pairing's authenticated `GET /v1/meta` for
`notifications-clear` before sending. If support is missing, or a relay
rolls back and returns `400 invalid_event_type`, the plugin warns once per
pairing per cache window, skips only the push clear, and checks again on
use after five minutes. Upgrade the relay to 0.35 or newer to resume new
push clears. Old clears aren't replayed: they could dismiss a newer alert.
The desktop clear log still works, and the phone can reconcile waiting
questions and approvals on foreground refresh. Completion alerts may remain
until a later read or reply. Ordinary reply pushes do not need this capability.

When you read a chat's notification, or answer a question or approval, on one
device, the others close the one they still show. The plugin records the clear
for Conduit for desktop and sends a content-free `notifications.clear` event to
the relay, which turns it into a silent background push (`aps: {"content-available": 1}`,
no alert or sound) for every paired device. A clear carries only routing: the
kind (`completion` or `waiting`), `session_ids` (up to 16), an optional `chat`
root, `slot` (16 hex), `request_id` (a clarify decision) and `room`. It never
carries a title, body, question, command, call or place name, and is never
sealed or redacted: on an E2E pairing it carries only the same HMAC thread
token a sealed alert carries (`clear.token`, 16 hex), so the relay computes
the same scoped thread id and the phone matches it to the alert. A pairing
without encryption sends no token. Clear pushes ignore notification
preferences (they are cleanup, not alerts).

The relay coalesces repeated clears to one installation and authenticated
gateway with the same `(installation, gateway, kind, request_id, thread)`
within 3,000 ms (or `(installation, gateway, kind, thread)` when a clear names
no `request_id`), answering `{accepted: true, "delivered": true,
"background": true, "coalesced": true}`, and limits clears to 120 an hour per
installation (`notifications-clear:<installation id>`). Clears with the same
`request_id` through two gateways, or with different threads, send separate
pushes and spend separate rate-limit units: a request id is only unique within
one gateway, and a different thread targets a different alert. The phone also
reconciles from its foreground state if APNs throttles a background push. A
parked clarify decision clears itself when it settles: the relay sends that
installation a `waiting` clear with the decision id as `request_id` when the
last question is answered or when the decision is released
(`DELETE /v1/decisions/:id` answering `cancelled`); it keeps the question
alert's session/chat/room routing (or E2E thread token) so its scoped thread
matches the alert, and waiting clears with the same gateway, kind, request_id
and thread coalesce, so the relay's clear and the plugin's own waiting clear
are one background push and one rate-limit unit. Expiry is covered by the
plugin's clear and the phone's reconcile. The push names the authenticated
gateway and its dashboard binding (`gateway_id`, `dashboard_id`), never the
event's own fields.

What emits a clear:

- a new user-visible turn in a main, non-fork, non-guest chat (`completion`,
  with the chat root if it differs and the hosted room id when there is one);
  Pulse turns, automation turns, hidden workstreams and queued hidden wakes
  emit none, so an unread notification they didn't write stays standing;
- a clarify decision ending by answer, release, withdraw, expiry or refusal
  (`waiting`, with the decision's `request_id`, session id and chat root when
  known);
- an approval answered outside a fork and not by a guest, and not a smart
  verdict (which sent no push) (`waiting`, seeded first by the approval's
  `session_key` with the same chat/room routing as its alert, so plaintext
  and E2E threads match it);
- a client reporting a chat read with the route below.

- `POST /api/plugins/conduit_push/notifications/clear?profile=…` with
  `{session_ids?, chat?, kind?, slot?, request_id?, room?}` records a clear and
  emits it: at least one of `session_ids`, `chat`, `slot`, `request_id` or
  `room` is required (a group-room read can name the room alone); malformed or
  empty bodies answer 400. It returns
  `{"ok": true, "seq": N}`; a fault recording or queueing a clear never fails
  the route (an older relay may refuse the new event type).
- `GET /api/plugins/conduit_push/notifications/clears?after=<seq>&profile=…`
  returns `{"ok": true, "seq": <newest>, "clears": [...]}` oldest first with
  `seq`, `at`, `kind`, `session_ids` and any `chat`, `slot`, `request_id`, `room`;
  without `after` it returns `{"ok": true, "seq": <newest>, "clears": []}`.
- The profile keeps them in `<hermes home>/conduit-notifications-clear.json`
  (private to the user, the newest 200 clears from the last 24 hours; the same
  target recorded again within two seconds coalesces into the first entry).
  A file that can't be read clears nothing, so a fault leaves notifications
  standing. Capability `notifications-clear`.

On the relay, `notifications.clear` is accepted at `POST /v1/events` with
`clear.kind`, `session_ids`, `chat`, `slot`, `request_id`, `room` and optional
`token` bounded as above; a missing identifier or malformed field is 400
`invalid_clear`. A clear too large for one APNs payload (many long session
ids) is split into several bounded background pushes that keep the same thread
and metadata, while coalescing and the hourly limit still treat it as one
clear. Any `e2e` envelope, title, body, decision, call, place or
session_title beside it is ignored.

## Replies kept quiet, for Conduit for desktop (plugin 0.198.1+)

Conduit for desktop shows your computer's own notification when a chat's
turn ends, and it stays quiet for the replies the plugin keeps quiet by its
own rules: a reply that is only `[SILENT]`, a bot workstream's turn, a Bot
Chat's answer to an update that only says a workstream is waiting on you, or
that is only another bot's (its ask, its note, a report from work done for
its ask), a room lead's routing pick, another member's reply in a room set to
push only its lead's, a script's or Kanban worker's turn, a quiet cron run or
Pulse probe. A turn that fails and sends the phone a push notifies there too,
whatever its reply would have been. A muted chat stays quiet there through Muted chats
(above), which the desktop reads too; what only holds a phone's push (a chat
on screen on another device, a source you turned off) doesn't apply.

- `GET /api/plugins/conduit_push/notifications/quiet-turns?session_id=…&profile=…`
  (up to 16 `session_id`s, a chat's own ids) answers `{"turn": {"session_id",
  "quiet", "age_s"}}`: the newest reply decision among the chat's sessions,
  compressed ones included, or `{"turn": null}` when none is kept.
- The plugin writes each reply's decision as the turn ends, before any
  client hears of it, to `<hermes home>/conduit-quiet-turns.json` (private to
  the user, the newest 200 chats, none older than 10 minutes). A file that
  can't be read answers nothing, so a fault only lets a notification
  through. Capability `quiet-turns`.

## Reply notifications by source (plugin 0.35+)

If you also talk to Hermes in Desktop, a messaging app or the terminal, you
already see those replies there. In Conduit's Settings > Notifications you
choose, per profile, which sources send a "response ready" push: Conduit,
Hermes Desktop and the web dashboard, messaging apps (Telegram, Discord,
Slack, plugin platforms…), and the terminal. Everything is on until you turn
it off. Questions, failed turns, background tasks, cron runs (they have their
own switch) and calls don't follow this. An approval asked in a turn from a
source you turned off waits 45 seconds for your answer there, and notifies only
if it's still unanswered.

- The source is where the message that started the reply's turn was sent,
  not where the chat began: a Telegram chat you continue in Conduit is a
  Conduit reply. Hermes binds each turn to the connection that submitted
  last before it started, so a message queued meanwhile belongs to the
  next turn, not to the reply already running.
- Conduit's socket carries `X-Conduit-Client` (Watch jobs count as Conduit);
  another browser-engine socket is Desktop or the web dashboard. A turn
  with no app connection is placed by its Hermes platform: `cli` is the
  terminal, a Hermes messaging platform is a messaging app. In a chat the
  gateway runs, each message names its client; Hermes' TUI, which may not,
  is known by the reply format it asks for.
- A turn that can't be placed (an app connection run under `plugins.isolation:
  host`, the stdio TUI, a Hermes that moved these) pushes as before.
- The choice lives in the profile's `conduit-notifications.json`.
  `GET /api/plugins/conduit_push/notifications/reply-sources` reads it
  (`{"ok": true, "sources": {"conduit": true, "desktop": false, …}}`) and
  `PUT` with `{"source": "desktop", "notify": false}` changes one.
  Capability `reply-sources`.

## Where in Conduit a message was sent (plugin 0.51+)

Hermes knows a turn came from Conduit, not whether you typed it on an iPad
or said it to CarPlay while driving. Just before Conduit sends a message it
tells the plugin the surface and how the message was entered, and that
message's turn gets one line of context, for example
`[Conduit: this message came from CarPlay in the user's car, spoken. They are likely driving: …]`.
A message typed on an iPhone, iPad, Mac, Vision Pro, Windows PC, Linux PC or Android adds that several
details only the user can give go in one clarify call with open questions,
which Conduit shows as a form they may leave partly blank (0.82+). A spoken
message adds that the answer is heard: Hermes says it in words, not with
`text_to_speech` or a sound file of its own, which a voice would read out as
a file path; a file the user asks for still goes (0.115.1+). A typed message
whose reply Conduit's Read replies aloud setting reads out adds the same
about sound files, since the answer is heard as well as read (0.156.0+).
A message sent from a Mac, Windows PC or Linux PC also starts its turn's
card on the user's iPhone (0.251.0+, see Lock Screen progress).

- `POST /api/plugins/conduit_push/turn-surface` with
  `{"session_id": "<runtime session id>", "text_sha256": "<hex>", "surface": "carplay", "input": "spoken"}`
  answers `{"ok": true, "recorded": true}`. `text_sha256` is the SHA-256 of
  the UTF-8 text Conduit sends in `prompt.submit`. Surfaces: `iphone`,
  `ipad`, `mac`, `windows` (Conduit for desktop on a Windows PC, 0.182.0+;
  capability `turn-surface-windows`; on a Mac it says `mac`), `linux` (Conduit
  for desktop on a Linux PC, 0.210.0+; capability `turn-surface-linux`), `android`
  (Conduit for Android, the community's app; capability `turn-surface-android`),
  `vision`, `watch`, `carplay`, `siri`, and `widget` for a
  widget's button such as the Pulse widget's Do it (0.164.12+; an older
  plugin refuses it, and that turn has no line); `input` is `typed` or
  `spoken`, or left out when unknown (a Shortcut, a widget). `"heard": true` on a
  typed message says Conduit will read its reply aloud (0.156.0+; a plugin
  before it ignores the key). Capability `turn-surface`.
- `"browser": {"url": "https://…", "title": "…", "selection": "…"}` on the
  report is the page Conduit for desktop's shared browser shows beside the
  chat, sent when that page goes with the message (0.210.0+, capability
  `turn-surface-browser`; a plugin before it ignores the key). That turn gets
  a second line with the page's address, its title and the text the user
  selected, quoted as a page's words (cut to 200 and 2,000 characters, with
  no bracket or double quote), and Hermes' tools for that browser:
  `desktop_preview`, `drive_preview` and `annotate_preview`, which Conduit
  for desktop answers. The line tells the bot to use those before a browser
  of its own on the host, loading them first when Hermes deferred them
  (0.211.2+): a browser on the host can't see the user's page or their
  sign-ins. It also tells the bot to do the browsing itself, in that chat,
  for as many steps as it takes, never through a workstream (0.212.1+): the
  browser answers only the chat on the user's screen. It says too that a
  page the bot opens comes up beside the chat by itself, so the bot can
  show the user a page when seeing it helps (0.213.4+). A resend of the same
  words without the page drops it.
- `"marks": [{"n": 1, "what": "button \"Check dates\"", "text": "Check dates",
  "selector": "#book", "link": "https://…", "image": "https://…"}]` inside
  `browser` is what the user marked on that page for the bot, with Mark in
  the shared browser's bar (0.213.2+, capability
  `turn-surface-browser-marks`; a plugin before it ignores them, or refuses
  a report they made larger than it takes, so Conduit for desktop shows Mark
  only with the capability). Up to 9
  marks, numbered as they are on the page. The page's line lists them by
  number, each with what it is, its words, where its link leads, its
  picture's address and its selector, and says that a number in the user's
  message means that mark and that the selector is one `drive_preview` and
  `annotate_preview` take. A mark's words are quoted as a page's (cut to 120
  and 200 characters), and the name in `what` keeps no quote or semicolon,
  so it can't end its mark and start another; a selector over 300 characters or with a character
  no selector Conduit sends has, and an address that isn't a web address
  under 500 characters, are left out. `link` and `image` may be left out.
- `"shared_browser": true` on the report says the chat's bot has that
  browser, from Conduit for desktop on a chat it shows (0.211.3+; a plugin
  before it ignores the key). When no page goes with the message, the turn
  gets a second line saying the browser is there and that `desktop_preview`
  and `drive_preview` open and use a page themselves, through Hermes' tool
  search when it deferred them, with no page open first, and to use it
  itself, in that chat, never through a workstream (0.212.1+), and that a
  page it opens comes up beside the chat by itself (0.213.4+). Without that
  line a bot asked to use the browser found no such tool in its list and said
  a page had to be open before it could. Both lines also say `drive_preview`
  action `look` shows the bot the page as a picture, only when its words
  aren't enough or the user asks (0.222.0+, with a Conduit for desktop that
  answers it, and only where the plugin could add `look` to Hermes' tool; a
  Hermes laid out differently hears nothing of it): the plugin adds `look` to Hermes' tool and hands the picture to
  Hermes' vision, the picture itself for a model that sees images, Hermes'
  vision model's words (`auxiliary.vision`) for one that doesn't.
- The plugin also adds `upload` to `drive_preview`: the bot puts files it has
  on this host into a page's file field, or into the picker a button there
  opens, with no picker for anyone to answer. It names the field, its label
  or the button (`ref` or `selector`, a hidden `input[type=file]` too) and
  each file's path on this host in `text`, one per line; Conduit for desktop
  copies them down through `/api/fs/download` in the chat's scope (a relative
  path is the chat's folder's, and Hermes refuses its sensitive files), up
  to 10 files of up to 200 MB, and keeps the copies until it quits, since a
  page reads a file when it sends it. A Conduit for desktop from before
  uploads says it doesn't know the action, and the plugin adds that updating
  it is the fix.
- Conduit for desktop answers those tools only for the chat a window of its
  shows. For any other chat Hermes hears that no window answered and tells
  the bot to open the page again or update its own desktop app; the plugin
  adds to that result what it means in Conduit (0.212.1+): the chat isn't on
  the user's screen, nothing is wrong with the page, and trying again won't
  help (a Conduit for desktop from before the shared browser doesn't answer
  either, and there updating it is the fix). A workstream is told to finish without the browser and to say in its
  report what still needs it, so the Bot Chat does that part.
- Hermes offers those tools only to a chat on its desktop surface (the
  turn's platform is `desktop`). A turn it runs on another platform, such as
  a chat started in a terminal or on a messaging platform and opened in
  Conduit for desktop, hears instead that the browser is out of that chat's
  reach, that opening a page or sending another message doesn't change
  that, and that it works in a chat started in Conduit, with the page's
  address, title and selection when a page went with the message
  (0.211.3+). Before, it was told to use tools Hermes then refused by name.
  The line doesn't say what kind of chat it is (0.211.4+): it holds for a
  messaging chat and for an old Bot Chat whose repair waits for its next
  open.
- On the gateway's own listener an old Bot Chat was such a chat: it was
  carried over under the `tui` label its row had, and Hermes fixes a chat's
  tools by that label. The plugin has Hermes open the profile's Bot Chat as
  a desktop chat (`bot_chat_desktop.py` wraps
  `gateway.session_local_migration.follow_bot_chat`; 0.211.3+): at its next
  open while idle, Hermes commits the chat's policy with source `gui` and
  the desktop toolsets, as it does for every chat Conduit creates. Only the
  Bot Chat, and not one whose launch picked its toolsets; any other terminal
  chat stays one. A gateway that serves several profiles loads the plugin
  once for each: the repair stays on while any of them has the plugin
  loaded (0.211.4+).
- The report is kept on Hermes' in-memory record of that chat (up to 8, for
  15 minutes) and taken by the turn whose message has that hash, when the
  turn came from Conduit's socket. A message that steered or redirected a
  running turn never labels a later one (a goal's next step, a background
  result), and a turn that merges several queued messages, or one Hermes
  rewrote, gets no line. The plugin's own Watch jobs and call chats name
  the Watch themselves.
- On the gateway's own listener (`hermes webapp`, 0.126.0+) there is no such
  record and a turn can't be tied to the socket that sent it, so the plugin
  keeps the report itself, by session id, and the chat's next turn with that
  text takes it, for 15 minutes.
- `POST /api/plugins/conduit_push/turn-surface/discard` with
  `{"session_id": "<runtime session id>", "text_sha256": "<hex>"}` answers
  `{"ok": true, "discarded": true}` (or `false` when none was kept): Conduit
  sends it after a send Hermes refused or that never left the phone, so the
  same words sent from another app in that chat don't take its line. A send
  whose answer was only lost keeps its report, since Hermes may have taken
  it. A discard that arrives before its report (the report was slow) holds
  that text for a minute, and the report is dropped when it lands (0.140.1+).
  Conduit tries a discard that didn't go again after 1, 3 and 9 seconds.
  Capability `turn-surface-discard` (0.126.0+).
- `POST /api/plugins/conduit_push/browser/closed` with
  `{"session_id": "<runtime session id>", "url": "<what the close named, or
  empty>", "closed": ["<address>"], "open": ["<address>"], "open_total": 3,
  "matched": 1}`
  answers `{"ok": true}`: what a bot's `desktop_preview` close did in Conduit
  for desktop's shared browser. Hermes sends a close as an event and answers
  the bot `{"success": true, "closed": ...}` itself, whatever the app did
  with it, so a close that fit no tab read as done. Conduit for desktop
  closes the tab on the address named, or the one tab whose address has
  those words in it, and sends this; the plugin holds the bot's result up to
  1.5 seconds for it, then gives the bot the closed tab's address and the
  addresses still open (`tabs`), or `success: false` with why nothing closed
  (no tab fits, several do, or none of the open tabs is one the bot opened).
  With no word from Conduit (an older Conduit for desktop, or the chat isn't
  on screen there) the result gets a `note` that the close isn't confirmed,
  and the next report for the same words in that chat, within 15 seconds, is
  that close's, late, so a retry of it never hears what the first close did
  (0.219.2+; Conduit for desktop sends a chat's reports in the order of its
  closes).
  Only in a chat whose reports said it has the shared browser. Up to 20
  addresses each. `open_total` (optional, 0.219.1+; an older Conduit for
  desktop leaves it out) is how many tabs are still open, blank tabs and
  pages Hermes drew included: when `tabs` leaves some out, the result carries
  `tabs_not_listed` and its error says how many more are open, and a close
  with only a blank tab left isn't told none is open. Capability
  `browser-closed` (0.218.2+).
- `prompt.submit` refuses keys Hermes doesn't know, so the value can't ride
  there. With the gateway out of this process (`plugins.isolation: host`, a
  compute host) the route answers `"recorded": false`, and a turn on a chat
  that Desktop and Conduit both have open isn't placed as Conduit's
  (reply_sources), so neither gets a line, as before.

## Predictions for Conduit (plugin 0.80+)

Conduit's Predictive settings (all off until you turn them on) suggest your
next message after a reply, offer words for a draft when you pause typing,
and let Hermes take a turn of its own while you look at a chat. Each answer
comes from a fork of the live chat, as Hermes' `/btw` does: the same prompt
cache, every tool refused, nothing saved to the chat, state.db or memory.
Unlike `prompt.btw`, whose answer goes to every client (Hermes Desktop shows
it as a `[btw …]` note), the route answers only the device that asked.

From plugin 0.168.5, finishing a prediction releases only its own clients,
not the live chat's memory provider, terminal, browser or file state. This
also applies when the prediction fails; older Hermes without the fork
release helper use client-only cleanup too.

- `POST /api/plugins/conduit_push/predict` with
  `{"session_id": "<runtime session id>", "kind": "replies" | "draft" | "turn", "count": 3, "language": "French", "model": "chat" | "fast", "wait_s": 20}`.
  `draft` adds `"draft": "<unsent text>"`; `turn` adds
  `"facts": {"last_reply_s": 192, "on_screen_s": 160, "check": 2, "max_checks": 4, "local_time": "Sunday 09:14"}`,
  measured by Conduit and written out in words, so the model never
  calculates. Answers, best first and each with a probability `p`:
  `{"replies": [{"text", "p"}]}`; `{"next": [...], "replies": [...]}` for a
  draft; `{"take_turn", "why", "ask_again_in_seconds", "nudge"}` for a turn,
  where `nudge` is the hidden user turn Conduit sends (`display_kind:
  "hidden"`) and `ask_again_in_seconds` is held to 30 s–15 min (`null`: not
  until the user writes). An answer that isn't the JSON asked for comes back
  with `"parsed": false` and nothing to suggest. Capability `predict`.
- From plugin 0.190, any kind can add `"custom_instructions": "<the user's
  guidance>"` (at most 1,000 characters, counted in Unicode code points;
  blank or left out changes nothing). It goes into that kind's question as a
  marked section of the user's preferences, after the task and before the
  JSON it asks for, which it never changes: the limits, the refused tools and
  the hidden turn a `turn` answer leads to stay as they are. Conduit sends
  each kind only its own instructions. It isn't logged or saved. Capability
  `predict-custom-instructions`; older plugins ignore the field.
- One prediction at a time per chat (429), at most 4 running on the host
  (503), 40 a minute for the whole host. One that outlasts `wait_s` answers 504 and
  is left to finish; its chat is free again when it does. `GET …/predict`
  answers `{"fast_model": "<model>" | null, "today": <count>}`.
- `"model": "fast"` answers on `auxiliary.conduit_predict` (`provider`,
  `model`) from the chat's profile config, from a digest of the chat instead
  of the warm cache; without it the chat's own model answers. Usage is
  billed to the chat, like `/btw`. From plugin 0.124 the plugin registers
  `conduit_predict` as a helper model ("Conduit predictions"), so Hermes'
  `/api/model/auxiliary` lists it and `/api/model/set` sets it, from Conduit
  (Models & providers > Helper models) or Hermes' Models page.
- The chat must be live in this dashboard (404 otherwise). On a Hermes without
  the fork's parts the route falls back to its plain side question.

## Background review in Helper models (plugin 0.184+)

Hermes runs a background review that decides what goes into memory and
which skills to patch, on `auxiliary.background_review` (`provider`,
`model`, `reasoning_effort`, and `enabled`, which turns the automatic review
off while `/refine` keeps working). It doesn't run after every turn: Hermes
checks two counters after each turn and reviews only when one reaches its
interval, `memory.nudge_interval` (user turns, for memory) or
`skills.creation_nudge_interval` (tool-calling steps, for skills), both 10
by default and 0 for off; Conduit shows both under the switch.

Hermes' dashboard leaves the slot out of its list (NousResearch/hermes-agent#157839), so
`/api/model/auxiliary` didn't show it and `/api/model/set` refused it. The
plugin adds it to that list on the dashboard, after Hermes' own slots, so
Conduit's Models & providers > Helper models and Hermes' Models page show and
set it; Conduit sets `enabled` and the intervals through `/api/config`. A Hermes that lists it
already keeps its own list.

## What a review changed

Hermes' "💾 Self-improvement review" line says only "Memory updated" unless the
profile shows verbose updates, and names no file. While Hermes sums up a review
(an automatic one or `/refine`), the plugin reads the same tool calls and keeps
what the review added, changed or removed in memory, the user profile and
skills, with the file each change landed in (MEMORY.md or USER.md in the
profile's memory folder, or the skill's file), in the profile's
`conduit-review-changes.json` for a month. Hermes' own line is left as it was;
a review whose line doesn't show (Never show, or nothing changed) keeps nothing.

- `GET /api/plugins/conduit_push/review-changes?session_id=…` (one or more of
  the chat's ids, `profile` optional): `reviews`, newest first, each with `at`
  (seconds), `summary` (Hermes' words after the line's prefix) and `changes`
  (`area` memory, user or skill; `action` added, changed or removed; `name` and
  `file` for a skill; `text` and `before`; `path`, and `folder` for a skill).
- Conduit lists them in the review's card when it's opened, and opens each file
  in its Folder editor, rooted at the memory folder or the skill's.

## Clearing a Hermes speech setting (plugin 0.195.8+)

Hermes' `PUT /api/config` merges what it's sent over `config.yaml`, so a key a
save leaves out keeps its old value, and Hermes reads its speech providers'
settings with a default only when the key is absent. So a speech field Conduit
says to leave blank for the default (a provider's model, voice, language or
endpoint) couldn't be cleared, and a provider pick couldn't drop a stale
`use_gateway` (hermes-conduit issue 3155).

- `POST /api/plugins/conduit_push/config/unset?profile=<name>` with
  `{"keys": ["tts.openai.voice", "tts.use_gateway"]}` takes those keys out of
  the profile's `config.yaml`, with any section that leaves empty, and answers
  `{ok, removed}`: the keys that were there. With none, the file isn't written.
- Only keys under `stt` and `tts` are taken (400 otherwise), at most 20 at a
  time. A managed Hermes answers 409.
- `GET /capabilities` lists `config-unset`.
- In the dashboard's process it holds the lock Hermes' own config routes
  hold, so a save from the dashboard at the same moment can't put a key back.
  A `?profile=` request Hermes serves in that profile's own plugin host
  (0.22.3+) runs outside that lock; Conduit queues its own saves of a
  profile, so they don't overlap.

## Image and video generation models (plugin 0.198+)

Hermes keeps a profile's image backend in `image_gen.provider` and its model
in `image_gen.model` (video: `video_gen.*`). Most backends read a key of their
own first, `image_gen.<backend>.model`, and xAI's and DeepInfra's image
backends read only theirs, so Hermes' own model pick, which writes
`image_gen.model` alone, didn't reach them. An env var such as
`OPENAI_IMAGE_MODEL` or `XAI_IMAGE_MODEL` beats the config for most backends.

- `GET /api/plugins/conduit_push/media-models/image_gen?profile=<name>` (or
  `video_gen`) answers the active backend's models from Hermes' catalog:
  `{kind, has_models, provider, plugin, models: [{id, display, speed,
  strengths, price}], current, default, override}`. `current` is the model the
  backend reads from the config (its default when none); `override` is
  `{env, model}` when the profile sets the env var that backend takes over
  its config, else null.
- `PUT` the same path with `{"model": "<id>"}` saves a model the backend
  lists to `<section>.model`, and to `<section>.<backend>.model` when the
  backend reads only that key or one is already there. It answers
  `{ok, kind, model, plugin, override}`. No backend with models answers 409,
  a model it doesn't list 400, a managed Hermes 409, and a Hermes without the
  catalog helpers 501 (Conduit then uses Hermes' own routes).
- `current` is catalog-scoped: an id the backend no longer lists reads as its
  default, as most backends fall back to it.
- `GET /capabilities` lists `media-models`. Conduit shows the models on
  Capabilities > Tools > Image Generation (and Video Generation).

## Group router in Helper models (plugin 0.187+)

A group room set to pick who answers automatically (Who answers > Pick who
answers automatically) asks one quick model call who a message is for, on
`auxiliary.group_router` (`provider`, `model`, `reasoning_effort`, `timeout`,
20 s by default). Hermes reads it from the install's default profile for
every such room, whichever bots are in it; other profiles' `group_router`
isn't read.

Hermes' dashboard leaves this slot out of its list too, so the plugin adds it
after Background review. Conduit shows it in the default profile's Helper
models, and Group Settings links to it under Pick who answers automatically.

## Step summaries for Conduit (plugin 0.137.4+)

Conduit's step summaries (Settings > Chat, and a run's Explain these steps)
ask Hermes a side question about the chat. Asked with `prompt.btw`, the
question and its answer went to every client on the chat, so Hermes Desktop
showed them as a `[btw …]` note. The plugin's route asks it the way Hermes'
`/btw` does (`agent.side_question.answer_side_question`: a fork of the live
chat on its warm cache, every tool refused, nothing saved, routed by
`auxiliary.side_question` when set) and answers only the device that asked.

- `POST /api/plugins/conduit_push/side-question` with
  `{"session_id": "<runtime session id>", "question": "<text>", "wait_s": 90}`
  answers `{"text": "<answer>"}`. Capability `side-question`.
- A question is at most 40,000 characters and `wait_s` at most 110. Two at a
  time per chat (429), four on the host (503), 30 a minute for the whole
  host. One that outlasts `wait_s` answers 504 and is left to finish.
- The chat must be open on this host (404 otherwise). One whose agent isn't
  loaded is answered by Hermes' one-shot fallback, from the history the host
  still holds, or on the gateway's own listener from the question alone.

## Files in group chats (plugin 0.38+)

A group chat room isn't a session, so Hermes' attach RPCs can't take a file
for it. Conduit uploads photos and files picked in a room's composer with
`POST /api/plugins/conduit_push/room-files` (`{"name": "photo.jpg",
"data_base64": "…"}`, up to 50 MB) and puts the `@file:` reference it gets
back (`{"ok": true, "path": "…", "ref_text": "@file:…"}`) on its own line
above the message, as Hermes Desktop does for a chat. The room's members run
on this host and read the file from there. Uploads go to
`<hermes home>/conduit/room-files/<id>/` and are deleted a month later, or
sooner, oldest first, once they pass 2 GB together (checked hourly). An
upload that would leave under 1 GB free on the host is refused (507).
Capability `room-files`.

Conduit draws a picture sent into a room as the picture, and opens or plays
any other file sent there, as in a chat.
`GET /api/plugins/conduit_push/room-files/data-url?path=…` returns one as
`{"dataUrl": "data:…;base64,…"}`, as Hermes' `/api/fs/read-data-url` does,
which hosted and locked installs refuse outside their files folder. It reads
only files `/room-files` stored (404 otherwise), up to 16 MB (413). A
picture's type comes from its bytes (JPEG, PNG, GIF, WebP, HEIC, AVIF); any
other file's from its name, never a picture type the bytes don't back.
Capabilities `room-file-pictures` (plugin 0.142+, pictures) and
`room-file-reads` (0.143+, any file).

In a Linked Room (plugin 0.149+), every participant sees the same files.
The home sends each file a room message names, up to 16 MB, over the Link
to every guest with an agent in the room, in 96 KB pieces, sending it again
(up to five times) until the guest says it has the file. The guest's plugin checks its size and
SHA-256 and keeps it in its root home under the same
`conduit/room-files/<id>/<name>`, readable by its own user only. A turn for
the guest's agent names that copy instead of the home's path (waiting up to
8 seconds for one still on its way), and `/room-files/data-url` reads a
home's path from it, so the guest's Conduit draws the room's pictures too.
A guest keeps which home each upload folder belongs to (the first whose room pages name it, or whose file arrives first) and which Link sent each file: it refuses another home's bytes under that folder, and a turn names only a copy its own room's home sent. Pieces of files that never finish go after a day, swept hourly too. Carried files count toward the guest's 2 GB of room files, at most 20,000 of them (past that the oldest go first), and age out after 30 days, oldest first past the 2 GB, swept hourly by the rooms loop as well as on each arrival; none is kept with under 1 GB free, and uploads and carried files check the disk under one lock (`conduit/room-files.lock` in the root home). Capability `room-files-linked`. A file over 16 MB stays on the home's host.
In a room with other people's agents, every rule tier may call
`vision_analyze` on a picture sent into the room, by its room-files path.
Hermes' peer route carries no attachments, so a turn whose messages name
pictures (up to the newest 4) is told their paths and to look at them with
`vision_analyze` before answering about them (plugin 0.167.3+); Conduit
sends at most 16 MB a file into such a room, what reaches the others.

## Group pictures (plugin 0.41+)

Hermes' gateway-hosted group rooms carry no picture, so Conduit keeps a
room's custom picture here. `GET /api/plugins/conduit_push/room-images`
returns each room's revision (`{"ok": true, "revisions": {"<room id>":
"<rev>"}}`), so Conduit fetches only pictures it hasn't cached with
`GET /room-images/<room id>` (`{"rev": "…", "mime": "image/jpeg",
"data_base64": "…"}`). `PUT /room-images/<room id>` with `{"data_base64":
"…"}` sets a JPEG or PNG of up to 512 KB; `DELETE` clears it. Records live in
`<hermes home>/conduit/room-images/` (a small record plus the picture per
room, so listing never reads picture bytes), up to 500 rooms (the
oldest go first). Capability `room-images`.

## Group rooms and memory (plugin 0.62+)

In a gateway-hosted group room, each member's turn runs on its own host in a
hidden session (`source: bot_room`, titled `Group: <room id>`), and the
turn's message is the room's new messages, from several people and bots.
Hermes hands that turn to the profile's external memory provider (Honcho,
Hindsight and the like) with no author, so the provider would file everything
said in the room as the owner's own words. The plugin keeps room sessions
from saving into the provider: the per-turn sync, the session-end extraction
and the provider's part of the summary before a compaction are skipped for
them, also after a compaction moves the session to a new id, and for a helper
agent the room's session delegated to (Hermes runs no memory provider in one
today, so that's in case it ever does). Recall still runs, and `MEMORY.md` and `USER.md` still load, so a member knows its owner
in the room; it just doesn't learn from what others say there. The memory and
skill tools work as before, except in a room with other people's agents (next
section) where they're blocked. If Hermes' memory manager lacks one of the
methods the plugin guards, the plugin guards the rest and logs a warning
naming what's missing. If Hermes' session store (`state.db`) can't be read
when the plugin needs it to tell whether a session is a room, the plugin logs
a warning and treats that session as an ordinary chat. A host set to
`conduit_rooms_only` (Room settings for a shared Hermes, below) guards only
the rooms Conduit made.

Hermes' own background memory and skill review (the one that runs every few
turns and may write `MEMORY.md`, `USER.md` or a skill) doesn't run on its own
in a guarded room either (plugin 0.214.0+, hermes-conduit#3515); a review you
ask for there yourself still runs.

## Pulse follows the phone's calendar (plugin 0.245.0+)

A dated thing Pulse remembers from a chat ("the dermatologist Dec 7 at 9")
is matched to the one entry on the phone's calendar it is about: on its day,
near its time, sharing its title's words, and not a repeating entry. When
you move that entry, the item takes the new time, so its reminder comes by
it, and the cards made from the old day go to Done and cleared as "The day
changed" (Undo still puts one back). A cancelled or declined entry, or one
that is gone from the calendar, calls the item off, and a calendar card
whose entry is cancelled or gone is put away the same way. A card about a
day a later chat line changed goes too (notifier issue 1334).

It does nothing when it can't tell: two entries that could be the one, an
entry outside the days the phone shares, a phone that stopped sharing its
calendar. An entry counts as gone only after it has stayed away fifteen
minutes, since a sync can land in parts. What you asked Pulse to bring up
at a time of your own ("@pulse … Friday") keeps that time.

## Adding to Pulse yourself (plugin 0.227.0+)

Pulse finds what you forgot to follow up on; when you already know what's
worth coming back to, tell it. In any chat, typed or spoken, say "@pulse
bring this up Friday" or "Pulse, remind me tomorrow to call Sam", and Hermes
adds it with the `conduit_pulse_add` tool (`what`, in your words, and `when`:
`YYYY-MM-DD` for that morning, `YYYY-MM-DDTHH:MM` for a time, in Pulse's time
zone; none for tomorrow morning). Conduit's + on the Pulse screen does the
same. The tool is offered only while Pulse is on.

A typed "@pulse" never depends on the model alone (plugin 0.245.0+,
hermes-conduit issue 4193). The plugin reads the tag itself and tells that
turn to add it; a turn that ends without adding it gets it added by the
plugin, with Pulse's own model reading what and when out of your message
(tomorrow morning when it can't be asked). The reply then ends with one line
saying it was added and when it comes up, or why it wasn't: Conduit draws it
(`::conduit-pulse{id="…" at="…"}` in the stored reply), and an older Conduit
or a messaging chat gets a plain sentence. A tag inside code or a quoted
line is an example and adds nothing, and so does a message that only asks
about the tag. A message that steers a turn already running is the model's
to act on, as before.

It's kept as one of Pulse's reminders, said outright: at the time you gave,
Pulse reads the chat you asked in and brings it up (a turn in the Pulse chat,
its push and its card) unless that chat shows it done or called off. It never
waits for one of the day's reminder slots, and goes at the time you gave
whatever the night and busy hours say (a quiet day or vacation still holds
its push for the brief, as for every reminder). It needs Pulse with its memory and follow-ups on.
Settings > Pulse > What Pulse remembers lists it, and Forget takes it back. A
chat in another profile adds it to the one Pulse on the host.

| Method | Route | Body | Returns |
| --- | --- | --- | --- |
| POST | `/api/plugins/conduit_push/pulse/asks` | `{"what": text, "when": date or date and time, or "at": epoch seconds, or neither}` | `{"item": {"id", "text", "due", "due_at", "at"}}`; 409 `past`, `too_far`, `pulse_off` or `reminders_off` |

`GET /pulse/memory`'s items say `asked` (`chat`, `screen`, or `""` for what
memory found), and capabilities list `pulse_asks`.

## Pulse's chat stays small

Every report, brief and follow-up is a turn in Pulse's one hidden chat, and
Hermes sends a chat's whole history with each turn. Pulse keeps what it needs
in its own store, so before a turn, once its earlier ones there take more than
about 60 KB, it archives all but the newest few through Hermes' own store, as
Hermes' compaction does but without a model: they stay in the chat's history
and in search, and are no longer sent. What you wrote in that chat, and the
answers, stay. A chat that grew too long to compact recovers at the next turn.

## Pulse and memory providers (plugin 0.147.1+)

Pulse's reports, morning briefs, follow-ups and delivery checks are hidden
turns in the Pulse chat, and a report carries everything Pulse gathered for
it, often tens of thousands of characters that mostly repeat the last one.
Hermes would hand each of those turns to the profile's external memory
provider like a message of yours: saved after the turn, recalled against
before it, and read again with the whole chat when the chat ends or is
compacted. A provider that reprocesses a session each time something is
added (Hindsight) then spent dollars a day on the Pulse chat alone
(notifier #633). Pulse keeps its own memory, so the plugin keeps its turns
from the provider: for a Pulse turn there's no save, no recall and no turn
count, and the chat's end and its compaction hand the provider the chat with
Pulse's turns (each ask and its reply) left out. What you write in the Pulse
chat yourself is saved and recalled as in any chat, and the turn after a
Pulse turn doesn't hand the provider Pulse's ask as your last message
(plugin 0.153.4+, notifier #652). A turn counts as Pulse's
when it holds the whole text Pulse sent from this profile (its store,
`conduit-pulse.db`, says), so quoting a Pulse tag doesn't make your message
Pulse's. If that store can't be read, the turn goes to the provider as
Hermes sends it.

Hermes' own background memory and skill review gets the same fence (plugin
0.214.0+, hermes-conduit#3515): a review that a Pulse turn set off doesn't
run, and any other review reads the chat with Pulse's turns left out, so the
items of a brief aren't copied into `USER.md` or `MEMORY.md` again and again.
A review you ask for yourself still runs, with Pulse's turns left out.

## Long group room threads (plugin 0.77.6+)

Hermes plans a gateway-hosted room's next turn from the last 24 messages of
each thread. Before planning, it matches each member reply among them to the
user message the reply answered. Once the oldest of those messages is a reply
whose user message was left out, the match fails on every attempt, so the room
gets no more turns, in that thread or any other, and Hermes logs nothing. The
plugin fills in each left-out user message for that match: its place in the
room log is the seq the reply's turn id starts with (Hermes builds turn ids
from it), so the planner plans the same turns it would with the whole thread.
The plugin's gateway load guards the planner there, and its dashboard routes
guard it in a dashboard that runs as its own process and hosts rooms itself
(with `plugins.isolation: host` the routes load in a plugin host process
instead, so they don't guard that dashboard's rooms). Anything else wrong with
a thread still fails the way Hermes fails it. The plugin logs once, at info
level, the first time it fills a message in, and leaves the planner alone,
saying so at info level, when Hermes' planner has no
`_derive_member_watermarks`.

## Group rooms between turns (plugin 0.84.1+)

Hermes' room driver looks at each gateway-hosted room on a thread of its own,
up to four at once. A change, such as a message or a reply, wakes the driver
and marks every room whose pass is still running, for one more pass once it
ends. Hermes asks for that pass by waking the driver the same way, which marks
the passes still running then. So with two rooms or more, their passes can
keep marking each other, and the driver looks at every room over and over,
using CPU, until Hermes restarts. With the plugin, a pass that ends only wakes
the driver, which then looks at its room again, and any other wake still
marks every room being looked at. The plugin's gateway load guards the driver
there, and its dashboard routes guard it in a dashboard or `hermes serve` that
runs as its own process and hosts rooms itself (with `plugins.isolation: host`
the routes load in a plugin host process instead, so they don't guard that
process's rooms). A Hermes whose room driver has no `wakeup` or
`_run_room_once` logs one line, at info level, and keeps its own behaviour.

## Artifacts (plugin 0.40+)

Conduit's Artifacts screens list what a profile's chats produced:
`GET /api/plugins/conduit_push/artifacts` reads the profile's `state.db`
(read only) newest message first and returns
`{"ok": true, "items": [...], "next_before": 1234}`. Each item has a `kind`
(`image`, `video`, `audio`, `page`, `document`, `file` or `link`), a `source`
(`delivered` for a `MEDIA:` file, `preview` for a `::preview` page, `written`
for a document or media file a tool wrote, including a picture
`image_generate` saved (plugin 0.71.1+; a picture it reports by URL has source
`link` and kind `image`), `attached` for a file the user sent
with `@file:`, `link` for a web link in a reply), a `name`, the chat's
`session_id` and `session_title`, the `message_id` it came from and its
`timestamp`; a file has its `path`, whether it still `exists` and its `size`,
a link its `url` and `host`. A file on a profile whose files are on its SSH
machine is checked there, once per page in one step bounded like the
Folder's (plugin 0.243.7+): its `exists` and `size` are that machine's, and
`missing=hide` drops only what it says is gone, so such a page can come back
short. When the machine doesn't answer (or before 0.243.7) the row has
neither, rather than calling the file gone (plugin 0.242.1+). A file whose name
isn't valid UTF-8 (a lone `\udcXX` in a tool's result) is left out of the
list, since no answer can carry it (plugin 0.245.1+). A sandbox's container path is read on the host mount Hermes
maps it to; a Hermes from before that file routing maps nothing, so a
sandboxed profile's files still read as gone there. Within a page one path or
URL is listed once, at
its newest mention (a later page can list it again at an older one). Query: `session_id` (one chat; repeat it for each id the chat is
known by, and the sessions it continues from or spawned are read too), `kind` (`images`, `videos`, `audios`, `pages`, `files` or
`links`; `videos` and `audios` plugin 0.241.3+, the older groups kept for
older Conduits), `q` (words in the name, chat title, path or URL), `limit` (up to
200) and `before` (the previous page's `next_before`; `null` once the history
is read to its start). A request reads a bounded window of rows, so a page can
come back short with a `next_before` to keep going. One message adds at most 200
artifacts to a page (a page ends after the message that fills it, so it can
run past `limit`); the rest of a message naming more than that isn't listed. With `session_id` (plugin
0.43.2+) only that chat's own rows are read, so a chat under a long history
of other chats, cron runs say, lists in one request. `missing=hide` (plugin
0.51.8+) leaves out files the host checked and found gone, so a history of
deleted files doesn't leave pages mostly empty; a file it couldn't check (an
SSH machine that didn't answer, a path in another account's home there
(`~name/…`), or a plugin before 0.243.7) stays, links always stay, and an older plugin
ignores it and lists them. Hidden chats (a group room member's turns, say)
aren't listed, except a bot's Bot Chat, the hidden session titled "Bot Chat"
in its profile, and the sessions continuing it; a chat asked for by
`session_id` is read even when hidden (plugin 0.78.1+; before, a Bot Chat
listed nothing). Capability `artifacts`; `artifact-video-audio` once the
video and audio groups are offered.

### Remove from Artifacts and Delete from Host

Two acts, never one for the other. `POST /api/plugins/conduit_push/artifacts/removed`
with `{"remove": [ids]}` takes artifacts out of the profile's lists and
`{"restore": [ids]}` puts them back (an id is a row's `path`, else its `url`; up
to 200 a request, 5,000 kept). It changes `conduit-artifacts-removed.json` alone:
no file, saved copy or chat. A list then leaves out every mention up to that
moment, and a newer one lists the artifact again. A removal also answers `was`,
`{id: when}` for each one that was already out; sent along with a `restore`, those
go back to that instead of into the lists, so an Undo leaves an earlier removal
alone. `removed=show` on
`GET /artifacts` lists them too, marked `removed`. Capability `artifact-remove`.

`POST …/artifacts/files/check` with `{"ids": [paths]}` (up to 100) answers what a
delete would remove: each file's real `path`, `size`, whether it is a `link`, and
its `version`; or `refused`: `gone`, `protected` (keys, passwords, and a
repository's own folder on a hosted install), `outside` (past a hosted install's
folder), `not_file`, `saved_copy`, `no_access` or `failed`.
`POST …/artifacts/files/delete` with `{"files": [{"id", "version"}]}` deletes them
and answers a `status` for each: `deleted`, one of those words, `changed` for a
file edited or replaced since the check (it stays), or `unknown` when an SSH
machine never said. Files are found where the list finds them, in a sandbox or on
the profile's SSH machine. A link goes itself, never what it points to. The copy
Saved keeps stays, so a saved artifact still opens. Capability `artifact-delete`.

A path is taken to its last character, here and in the Folder: a name can end in a
space or a line break, and Hermes trims both, which would name another file. Hermes'
own file reader still trims, so a save of such a file is refused with a 409.

`GET …/artifacts/file?path=` answers `{"ok": true, "file": {...}}` with the newest
row that lists that one file, or `"file": null` when no chat of the profile lists
it; `exists` false means the host no longer has it. A Live Page's
`window.hermes.openFile` is checked with it. Capability `artifact-file`.

### Saved artifacts (plugin 0.177+)

An artifact saved in Conduit stays under Saved, whatever happens to its chat:
`/api/plugins/conduit_push/artifacts/pins` keeps the profile's saved set in
its `conduit-artifact-pins.json`, so every iPhone and iPad signed in to the
profile shows the same one, and it survives a reinstall. `GET` lists them, the
one saved last first; `POST` with `{"item": <a row from /artifacts>, "note":
"..."}` saves one, or changes the note (up to 200 characters) of one already
saved; `DELETE ?id=<path or URL>` unsaves it. Saving a file still on the host
copies it into the profile's `conduit-saved-artifacts/` folder (a regular file
up to 200 MB, every copy together up to 2 GB), and the row names the copy as
`kept_path`, so it opens after the original, its chat or its session is gone;
`not_kept` says why a file has none (`too_large`, `no_room`, `missing`,
`not_a_file`, `unreadable`, `changing` for a file still being written, `sensitive` for a secret the Folder hides, such as `.env`,
`outside` for a path past a hosted install's folder, `remote` for a profile whose files are on its SSH machine).
A file on such a machine, or in a sandbox, keeps its real `size` and `exists`
where the host can check it; a remote original's are read on its machine in
one step for the whole list (plugin 0.243.7+), and it has neither when that
machine doesn't answer (plugin 0.242.1+).
Only a file the Folder would open is copied. Unsaving removes the copy. A link keeps its row
only. Capability `artifact-pins`.

## Pages (plugin 0.246+)

A page is a self-contained HTML document Hermes publishes with the
`conduit_page_publish` tool (a tracker, a checklist, a calculator, a document the
user comes back to) and updates by publishing it again with its `page_id`.
Each publish adds a version; the last 50 are kept, the oldest going first,
never the current one. `conduit_page_list`, `conduit_page_read` (a version's source, so
Hermes changes the page from what it is) and `conduit_page_data` (what the page
saved, read-only) are its other tools. A reply shows a page with
`::page{id="<page_id>"}` on its own line (`v="<N>"` for an older version),
which `conduit_page_publish`'s result gives; a push shows it as 📄 Page.

A page can be a card instead (`kind`: `card`, `page_card.py`): the markup of
one `ui` block, which the user keeps from a chat or Hermes publishes as `card`
in place of `html`. Its versions are a page's, `conduit_page_read` answers its
markup as `card`, and what the user sets in it is the page's data under
`card-state`. Its live values (`<Data>`) are asked again when Conduit refreshes
it, through the same read-only calls, and written into the current version in
place, so looking again adds no version; one that can't be had stays as it
last was. A page keeps the kind it began with, and a Conduit that doesn't draw
card pages opens the card's words as plain HTML. Hermes publishes one only
when every Conduit says `card-pages`.

A page keeps a small store of its own, which Conduit's viewer gives it as
`window.hermes.storage` (`get`, `set`, `remove`, `keys`). It can't send
prompts: `window.hermes.send` answers `undelivered`. When the user taps or
clicks in it, `window.hermes.openFile(path)` has Conduit open a file in its own
viewer, where it can be saved; the page never gets the file's contents. Conduit
asks `GET /artifacts/file` first and opens only a file the profile's Artifacts
list. The Promise rejects with an `Error` whose message is `not_allowed` (no
tap), `not_listed`, `gone`, `too_large`, `busy` (a file is still open),
`bad_request` or `unavailable`. Pages live in the
profile's `conduit-pages/<page_id>/` folder: `meta.json`, `v<N>.html` (a
card's `v<N>.ui`) per version and `data.json`. A version holds up to 2 MB of HTML, a page's data
up to 256 KB of JSON under keys of 1 to 128 letters, digits, `.`, `_` or
`-` (never just `.` or `..`), and a profile up to 500 pages and 512 MB of pages in all: a publish
past that drops the page's own oldest versions to make room, or is refused
(`full`) when that isn't enough. A subagent reads pages but can't publish
one (`subagent`): it hands the HTML back to the conversation that asked.

| Method | Route | Body | Returns |
| --- | --- | --- | --- |
| GET | `/api/plugins/conduit_push/pages?profile=` | | `{pages: [{id, title, description, created_at, updated_at, current, version_count}]}`, updated last first |
| GET | `/api/plugins/conduit_push/pages/{id}?profile=` | | `{page: {id, title, description, created_at, updated_at, current, versions: [{n, created_at, size, session_id, note, refreshed_at?}]}}` |
| GET | `/api/plugins/conduit_push/pages/{id}/html?v=&profile=` | | The version's HTML (the current one without `v`), `text/html` |
| POST | `/api/plugins/conduit_push/pages?profile=` | `{markup, sessions: [<the chat's ids>]}` | `{page}`: a card of that chat kept as a page. The same card kept again is the same page, with a new version if it changed; a card with no `live` name or title is found by its markup, so a changed one is a page of its own |
| GET | `/api/plugins/conduit_push/pages/{id}/card?v=&profile=` | | `{page: {id, title, version, current, card, markdown, markup, filled, refreshed_at}}`, as `POST /boards/ui` compiles it; 404 for an HTML page |
| POST | `/api/plugins/conduit_push/pages/{id}/refresh?profile=` | `{max_age?: <seconds>}` | The same for the current version, its live values asked again unless younger than `max_age`, and `problems`: which couldn't be had |
| DELETE | `/api/plugins/conduit_push/pages/{id}?profile=` | | `{deleted: id}` |
| GET | `/api/plugins/conduit_push/pages/{id}/data?profile=` | | `{data: {key: value}}` |
| PUT | `/api/plugins/conduit_push/pages/{id}/data/{key}?profile=` | `{value: <any JSON>}` | `{key, value}` |
| DELETE | `/api/plugins/conduit_push/pages/{id}/data/{key}?profile=` | | `{key, removed}` |

- 404 for a page or version that isn't there, 413 past a limit, 400 for a
  bad key or body, 429 past 600 requests a minute per profile. Times are
  seconds since 1970. Every answer is `Cache-Control: no-store`.
- The HTML route answers with `Content-Security-Policy: sandbox
  allow-scripts …` (no `allow-same-origin`), so a page opened straight from
  it in a browser never runs as the dashboard's origin. Conduit loads the
  HTML it read into its own viewer. `X-Conduit-Page-Version` names the
  version served.
- Conduit shows Pages only on a plugin that reports the `pages` capability,
  and keeps cards as pages where it reports `card-pages`.

## Project pinboard

A project's page in Conduit (the phone and the desktop) has a Pinned section:
notes, files and links every chat in the project draws on, whichever profile
or app started it. They're kept with the project, in a hidden folder inside
its folder, `.conduit/pinned/` (`index.json` lists each item and who pinned
it, a note is `notes/<id>.md`, a file is `files/<name>`), so the bot reads
them as ordinary files and the Folder tab browses them. In a git repository
the folder is listed in `.git/info/exclude`, so the project's `.gitignore`
never changes (a hosted or locked install leaves the repository's folder
alone). Home, the host's home folder, has no pinboard, and a profile whose
files are on its SSH machine has none yet.

A new chat working in the project's folder (or a folder inside it) starts
with the pinboard: each note's text, about 2,000 characters in all (a longer
one is named with where to read the rest), and each file and link by name
with its one line. A chat already open gets one line on its next turn when
something is pinned, changed or removed, naming what. The block carries a
`[pinboard <id> rev <n>]` mark, read back from what Hermes replays of earlier
turns, so a chat that holds the current revision is told nothing more.

Only a board this host made is the user's: `index.json` carries a seal made
with a key kept in `~/.conduit/pinboard.key`. A pinboard that came with a
clone or a download has none this host can check, so no chat is told it and
the Pinned section shows it empty; pinning there starts the user's own.

- `GET /api/plugins/conduit_push/project-pins?folder=…`: the items, the one
  pinned last first (`id`, `kind` note, file or link, `title`, `line`, `by`,
  `pinned_at`, `updated_at`; a note's `text` and `path`, a file's `path`,
  `size` and `exists`, a link's `url`), with the board's `rev`.
- `POST …/project-pins/add` with `folder` and `kind`: a note (`text`, up to
  8,000 characters, and `title`, else its first line), a link (`url`, http or
  https, `title`, `line`) or a file (`name`, base64 `data` up to 25 MB,
  `title`, `line`; a name already pinned gets a number). `by` names who
  pinned it. Up to 100 items a project.
- `POST …/project-pins/edit` with `folder` and `id`: `title`, `line`, a
  note's `text`, a link's `url`; with `expected_updated_at`, a change made
  meanwhile is refused with 409.
- `POST …/project-pins/remove` with `folder` and `id`: takes it off and
  deletes its note or file.
- The folder is checked as the Folder tab checks a root: on a hosted or
  locked install it stays inside the folder Hermes keeps files in. Conduit
  shows Pinned only on a plugin that reports the `project-pins` capability.

## Workspace files (plugin 0.109+)

Conduit's Folder tab, beside Artifacts, browses one folder at a time: the
open chat's working folder or a project's. These routes take that folder as
`root` and keep every path inside it (a link that leads out is refused), on
this host or on the profile's SSH machine, and leave out files that hold keys
or passwords (`.env`, `auth.json`, `.ssh/` and the like; a duplicated folder
leaves them out too, and a deleted folder goes with everything in it). Lists,
searches and Recently Changed also skip the folders Hermes' own listing hides
(`.git`, `node_modules` and the like). On a personal install any folder can be a
root, as Hermes' own file routes allow there; Conduit only offers the chat's
folder and the profile's projects. On a hosted or locked install every root
on this host stays inside the folder Hermes keeps files in; when Hermes
can't say which folder that is (its files policy fails to load), the routes
answer 503 rather than open any folder (plugin 0.177.15+). File contents are still read
through Hermes' `/api/fs/*` routes.

- `GET /api/plugins/conduit_push/workspace/list?root=…&path=…`: a folder's
  entries with `isDirectory`, `size` and `mtime`, folders first (up to 2,000).
- `GET …/workspace/search?root=…&q=…`: names that match, and lines inside text
  files (up to 2 MB each) with where the match sits; it stops after 8 seconds
  or 200 results and says `truncated`. On an SSH machine there's no size limit
  for a file, and names and contents get up to 13 seconds each, less when the
  machine is slow to find the folder.
- `GET …/workspace/recent?root=…`: the 40 files changed most recently, of the
  first 20,000 found. Both look nearest the top of the folder first.
- `POST …/workspace/{action}` with a JSON body holding `root` and `path`:
  `mkdir` and `new-file` (`name`, `content`), `save` (`content`, up to 8 MB,
  refused with 409 when `expected_mtime` no longer matches the file, or the
  file changed while the save was being written), `move`
  (`to`, `name`, `overwrite`; a rename is a move in the same folder),
  `duplicate` (beside it, or with `to` a copy pasted into that folder, keeping
  its name there when free; capability `workspace-copy`, plugin 0.164.13+),
  `delete` (never the root itself) and `upload` (`name`, base64
  `data` up to 25 MB, `overwrite`). A change still running after 30
  seconds answers 504 and may still finish: read the folder again before
  repeating it, as Conduit does.

- `GET …/workspace/resolve?path=…&session_id=…`: where a file or folder a
  chat's reply names by its name or a path inside a project (`AppState.swift`,
  `docs/plan.md`, `.agents/skills/my-skill/`) is. Pass each id the chat goes by. It tries the chat's
  working folder, then the top of its git repository (a project chat often
  works in a subfolder), then, for a chat with no folder recorded, the
  profile's `terminal.cwd` on a local terminal (where Hermes' file tools put
  such a chat's relative paths), then the newest full path ending in that name (or, for a
  folder, holding it, as a file written inside it does) that the
  chat's own tool calls, tool output and replies carry (a quoted path is
  read whole, spaces, brackets and apostrophes included, and never in
  pieces; an SSH profile, whose paths aren't checked, leaves such a path
  out), and answers with
  `path` (and `via`: `folder`, `chat`, or `absolute` for a full path
  checked as it is) and `isDirectory`, or `path: null` when none is a file
  or folder on this host the Folder would open (secret files and, on a hosted install, files outside
  its folder never are). Hidden sessions the chat came from aren't read. On
  an SSH profile the folder's join, else the newest path, is taken
  unchecked.
  Conduit asks when such a name is tapped, and opens the Folder there
  (capability `workspace-resolve`, plugin 0.132+; folders and `isDirectory`,
  capability `workspace-resolve-folders`, plugin 0.205.5+). On an SSH profile
  its machine is asked whether the path is a folder; if it doesn't answer
  within 15 seconds, a folder is told by its trailing slash.

Capability `workspace-files`. Conduit's own copy of the scope is a view, not a
lock: Hermes' `/api/fs/*` routes already reach the home folder.

## Hermes calls you (plugin 0.13+)

In a Live Voice call you can hand Hermes a long job and say "call me when
it's done". Conduit asks this profile right away to watch the job's own
Hermes session, held while the call goes on. The first time a turn of that
session ends after you hang up, the plugin sends a **call request** through
the relay instead of the usual "Response ready" or "Turn failed" push: a
"Hermes wants to talk" notification, named for the bot that calls ("Cortana
wants to talk"), whose Talk button opens Live Voice in the
job's chat, where Hermes opens with how the job went. With relay 0.9+ and a
Conduit build that rings, it arrives as a native incoming call (CallKit)
instead, and the notification is the fallback. With relay 0.10+ and a Watch
app that rings, the Apple Watch rings too, and answering on either stops the
other (see Relay API).

While the call goes on, Conduit renews the hold every minute and releases it
when you hang up. A job that ends during the hold gets its usual push and the
call waits: Conduit tells you in the call (and removes the watch), or, if you
hang up first, tells you itself when it releases the hold. If the phone goes
away mid-call (crash, no signal), the hold runs out and the plugin calls on
its own, so the call never depends on the phone reaching this host after the
call.

Calls are off until you turn them on in Conduit's Settings, under Calls from
Hermes. Settings and watches live per profile in
`<hermes home>/conduit-calls.json` (mode `0600`), shared by the turn-end hooks
and the dashboard routes under one file lock, so they survive restarts:

| Setting | Default | Range |
| --- | --- | --- |
| `enabled` (Hermes can call me) | off | |
| `when_asked` (call when I explicitly ask) | on | |
| `decides` (Hermes decides when to call, 0.14+) | off | |
| `alerts` (approval, question and failure calls, 0.14+) | off | |
| `quiet_at_screen` (alert calls wait while I'm at a screen, 0.122+) | on | |
| `ring_near_expiry` (an approval's call rings shortly before it expires) | off | |
| `min_gap_s` (time between calls) | 120 s | 30–3600 s |
| `per_hour` | 6 | 1–30 |
| `per_day` | 20 | 1–60 |
| `rules` (what's worth a call, 0.16+) | empty | up to 500 characters |

| Method | Route | Body | Returns |
| --- | --- | --- | --- |
| GET | `/api/plugins/conduit_push/calls?profile=` | | `{ok, paired, can_ring, settings, bounds, rules_max, watches}`: `can_ring` (0.186+) is true when an iPhone is paired or Conduit on a computer asked for rings in the last 30 days |
| PUT | `/api/plugins/conduit_push/calls?profile=` | `{settings: {...}}` (any subset) | `{ok, settings}` |
| POST | `/api/plugins/conduit_push/calls/watches?profile=` | `{session_ids: [...], title, hold_s?, ended_within_s?}` | `{ok, status: "watching", id}` or `{ok, status: "ended", outcome}` |
| PUT | `/api/plugins/conduit_push/calls/watches/{id}?profile=` | `{hold_s}` (0 releases) | `{ok, status: "watching"}`, `{ok, status: "ended", outcome}` or `{ok, status: "gone"}` |
| DELETE | `/api/plugins/conduit_push/calls/watches/{id}?profile=` | | `{ok, removed}` |
| PUT | `/api/plugins/conduit_push/calls/presence?profile=` (0.14+) | `{hold_s}` (0 releases) | `{ok, status: "present"}` or `{ok, status: "away"}` |
| POST | `/api/plugins/conduit_push/calls/outcomes?profile=` (0.15+) | `{call_id, session_ids: [...], outcome: "declined" or "missed", kind?, title?, reason?, age_s?}` | `{ok, status: "recorded"}`; a declined report for a still-ringing ring within the answer window also settles that relay ring off the request path (relay 0.35+, capability `ring-computer-settle`) |
| GET | `/api/plugins/conduit_push/calls/rings?after=&profile=` (0.180+) | | `{ok, rings: [{id, kind, title, reason, session_ids, name, heading, body, at, state, changed}], now, paired}`: the calls the iPhone rang in the last two minutes, for Conduit on a computer to ring too (with no iPhone paired, 0.186+, the calls that ring the computer alone, while it keeps asking; `paired` false then tells it to report a miss itself), and those settled since `after` (the `now` of its last answer): `state` is `ringing`, `answered` (a call started on any device), `declined` or `missed`. Polled, so it has a bucket of its own |
| GET | `/api/plugins/conduit_push/calls/waiting?session_id=&profile=` (0.70+) | | `{ok, waiting}`: null, `{kind: "question", questions: [{number, question, choices, multi_select, answered, may_leave_blank}]}` (`may_leave_blank` 0.82+) or `{kind: "approval", description, command, command_cut, answered}` |
| POST | `/api/plugins/conduit_push/calls/waiting/answer?profile=` (0.70+) | `{session_id, answer?, question?, choice?, reason?}` | `{ok, status: "answered", ...}`, `{ok, status: "not_waiting"}`, `{ok, status: "refused", message}`, or for an approval Hermes didn't take (0.70.1+) `{ok, status: "too_late" or "failed" or "unconfirmed", message}` |
| GET | `/api/plugins/conduit_push/waiting?profile=` (0.131+) | | `{ok, waiting: [{id, kind: "approval", "question" or "workstream", session_ids, title, summary, questions, at, room?, decision?, work?, reason?}], questions?, gateway_id?}`, newest first (`room` 0.150.1+, `decision` 0.177.17+, `work`, `reason` and `kind: "workstream"` 0.230.0+); `questions` (0.189.0+, only when there are any) are the bot's open questions that wait past their turn, each its card (`id`, `refs`, `title`, `text`, `at`, `actions`, `choices`, `recommended`, `going_ahead`, `chat`, `source`) with the chat its row opens (`session_ids`, `chat_title`); `gateway_id` (0.177.31+) is the relay gateway the profile pairs through, for sealing a `decision` card's answer; `card_answers` (0.215.0+) says `/waiting/answer` takes a `decision` card's answer |
| POST | `/api/plugins/conduit_push/waiting/answer?profile=` (0.215.0+) | `{request_id, question_id, answer}`: a choice, the choices picked (a list), words, or null to leave it blank | `{ok, status: "answered", remaining: [...]}` (the questions still open), `{ok, status: "already_answered", remaining}` or `{ok, status: "not_waiting"}` |
| POST | `/api/plugins/conduit_push/waiting/approval?profile=` (0.216.0+) | `{session_id, choice: "once" or "deny", command_sha?}`: Approve or Deny from an approval's notification; `once` needs the sha of the command the notification showed | `{ok, status: "answered", choice}` once Hermes took it, or `{ok, status}` with `not_waiting`, `changed` (another command waits now), `refused`, `too_late`, `failed` or `unconfirmed` |

- Every chat Hermes waits on the user in is listed by `/waiting` (0.131+),
  one profile at a time, for Conduit's Needs you list, the counts on its
  profile strip and its banner: the chat's ids and title, an approval's
  description or a batch's first question, and when it began. A wait in a
  group room this Hermes hosts also names the room's id (`room`, 0.150.1+),
  so its row opens the room, where its card is answered. A question's row
  carries its card as the push did (`decision`, 0.177.17+), which a Conduit
  on screen draws in the chat when Hermes drew none there. Never a
  command. The bot's workstreams that wait on the user are listed too
  (0.230.0+, `waiting-workstreams`), the same ones its Work strip counts as
  "needs you": a wait in a workstream's chat names it (`work`, its ref), so
  its row opens the Work panel's card, and a workstream waiting with no wait
  in its chat (cut off by a restart or a stop, or asking for the bot's
  screen) is a row of its own, `kind: "workstream"` with its `reason`
  (`interrupted`, `screen` or `needs_you`), which an older Conduit skips. A
  wait goes once it's answered anywhere or Hermes gave up on it. A question
  no push went out for (no phone paired, or its push dropped before it was
  sent) is listed too, with no `decision`: only its chat takes the answer,
  and a reply to its workstream goes into the workstream's turn. One that
  runs out, or that no open app could show, moves to `questions`. An
  approval is answered on its chat's card, or from its notification through `/waiting/approval` (0.216.0+). A `decision` card is answered
  through the relay on a phone, and on a computer, which no notification
  reaches, one question at a time through `/waiting/answer` (0.215.0+): the
  clarify loop takes the batch once every question has its answer, as it
  takes a call's.
- With alert calls on, what Hermes waits on is kept too (0.70+): a question
  batch's choices, or an approval's description and command (up to 600
  characters). A call answered with no chat open, the Apple Watch's, reads it
  from `/calls/waiting` and sends the user's spoken answer to
  `/calls/waiting/answer` (or `answer_call` on its Watch grant, which
  approves or denies only with `answer_approvals: true`; on Local Live the
  host takes the user's words itself, a plain yes or no for an approval). A question
  takes `answer`, a choice's number or label, "the recommended one", or the
  user's own words, for `question` (its number in the batch; the first
  unanswered by default), and answers the next one with `next`. Every
  question is marked `may_leave_blank` (a form's from 0.82, any from
  0.193.10): "skip", "leave it blank" and the like in the app's languages
  leave it blank, as the card's Skip does, and Hermes reads it as skipped (`answer: "left blank"`,
  `skipped: true`); a choice named whole by the words ("Pass") still picks
  the choice. The clarify
  loop takes the batch once every question has an answer. An approval takes
  `choice` (`once` or `deny`, with `reason` for a deny): the agent's process
  resolves the request with that command, never another one queued beside
  it, and a command too long to read out whole can only be denied. The
  answer waits up to 10 seconds to hear how it fared (0.70.1+), so the call
  never says "approved" when nothing ran: `answered` once Hermes took it,
  `too_late` when no pending request was the one read out (answered on
  its card, or timed out), `failed` when nothing picked it up in time (it's
  taken back, so it can't land later), `unconfirmed` while still being
  passed on. Gone once answered anywhere; a call reads one for 2 hours, and
  the Needs you list for as long as Hermes still waits (up to a day).
- A watch names up to 4 session ids (the job's runtime and stored ids) and a
  title of up to 120 characters. It fires once, on the first turn end of any
  of them: `done` (the turn finished), `failed`, or `stopped` (interrupted).
  A replayed hook finds nothing left, so a job calls at most once. Watches
  expire after 24 hours; a profile holds at most 20 (429 past that).
- `hold_s` (0–600) holds the watch while the call goes on. A job that ends
  during the hold keeps its outcome; releasing the hold (`hold_s: 0`) then
  answers `ended` and consumes the watch, and a hold that runs out calls.
  The waiting runs in the agent process, and every turn end also sweeps for
  overdue calls, so a gateway restart doesn't lose one.
- `ended` from POST means one of the job's sessions ended within the last
  `ended_within_s` seconds (how long ago the job's request went out, on the
  phone's clock, so an earlier turn of the same chat doesn't count; the plugin
  remembers turn ends for 30 minutes while calls are on); Conduit then tells
  you itself.
- 409 when the profile isn't paired with Conduit and no computer asked for rings in the last 30 days, or calls (or "call when I
  ask") are off. 400 for an unknown setting or a value outside its range.
  429 past 30 requests a minute per profile.
- A call held back by your limits, or calls turned off after the watch was
  made, consumes the watch and sends the usual push instead. So does a relay
  that refuses the call request (relays before 0.8 don't know it; 0.8 caps
  call requests per installation a day, `call_limit`: 60 before 0.32.2, 240 since), one that took
  the request but couldn't reach Apple, or one that stays unreachable or keeps
  failing (5xx) after three tries (2 s and 4 s apart, same event id); a cron
  job's worker waits up to 10 seconds for those tries before it exits
  (0.81.2+), so a relay that hangs longer loses both. One
  malformed session id drops the job details from the request, on the host
  and on the relay alike; it still opens the chat.
- **Presence (0.14+):** while you're in a Live Voice call, Conduit holds
  presence (`hold_s` up to 600, renewed during the call, 0 at hang-up).
  Nothing rings meanwhile: a call that would go out sends the usual push.
  An Apple Watch call holds it too (0.158.2+): the host renews 90 seconds
  every 30 while it relays the call's audio (GPT-Live, Grok, Local Live),
  keeps it through a rejoin or a provider's drop, and lets go when the
  Watch hangs up (after a drop too), the call fails on the host, a rejoin
  is refused, or the grant ends. Two Watch calls on one profile share it:
  it goes only when the last one ends (0.158.3+).
- **Declined and missed calls (0.15+):** when you decline a call, or it
  rings out, reaches a phone that was offline or is silenced by Do Not
  Disturb, Conduit reports it here with the call's id, session ids, kind,
  title and reason, and `age_s` (how long ago, on the phone's clock). The
  next turn of one of those sessions gets a one-line note through the
  `pre_llm_call` hook, for example "the user declined the phone call you
  placed 12 minutes ago", and takes it, so Hermes hears it once, even if a
  late retry of the report arrives after. Nothing rings again. A retried
  report keeps the first; a profile keeps at most 20 waiting, each for a
  day. When that call still rings at the relay, a decline also settles the
  ring declined (`by: "computer"`) within the answer window, stopping the
  iPhone and Watch with `settled: "declined"` while never counting it
  answered (relay 0.35+); a miss settles nothing, since the iPhone has
  stopped ringing by then. 409 when the profile isn't paired and no computer asked for rings in the last 30 days, 400 for anything malformed.
- **Call prewarm:** when this profile has a speech server set, a call starts
  warming it before it rings: a background dial opens the server's realtime
  socket, waking a sleeping host and starting its model, then closes once the
  server answers. It dials what the live voice would: the same URL with the
  set `model`, the inline key or the key file's, and never a URL, a key file
  or a cloud metadata address the live voice refuses, through `CONDUIT_PUSH_PROXY`
  when it's set, and it follows no redirect, so the key goes nowhere else. The settings and the key are read in the background, so the call rings at once
  either way, and a prewarm that fails changes nothing; the gateway log says
  how it went. With no speech server set, nothing is dialed.
- **Conduit first (0.36+):** every turn of a main conversation also gets one
  line naming what the phone shares with this profile (calendar and
  reminders, health, location, phone status, contacts) and saying to use
  the Conduit tool before other tools, skills or CLIs for the same data,
  such as gog. Each of those tools' descriptions ends the same way. Hermes
  replays each turn's `pre_llm_call` context on later requests, so the line
  is told once while the chat's replayed context still holds it, and again
  once it doesn't (a compaction, a new session, or what's shared changed);
  what's shared is looked up at most once a minute. Subagents don't get it.
- The call request carries the job's id, outcome, title and session ids so
  Conduit can open the right chat. With end-to-end encryption they are sealed
  like any other content; with `redact on` the title is dropped.
- **Ringing (relay 0.9+):** a phone that registered a PushKit token
  (`voip_token`) gets the call request as a VoIP push on the app's `.voip`
  topic, with no alert, the same routing or sealed envelope, and `sent_at`,
  so it rings as a native call. Like a notification, APNs tries to keep it
  for a phone that's offline (for up to a day; best effort, and only the
  newest one per app), and Conduit shows one that arrives late as a missed
  call rather than ringing. Anything that stops it ringing
  (APNs refusing or unreachable, a call with no chat to open) sends the usual
  "Hermes wants to talk" notification instead, and a PushKit token APNs calls
  gone is forgotten until the phone registers a new one. The
  relay answers `rang: true` when APNs took the VoIP push, with `watch: true`
  when the ring was sent to the Watch too (0.23+); the plugin logs where each call went
  (0.113+). Calls carry a `reason` of up to
  200 characters (dropped with previews off, like the title), and the kinds
  `approval` and `question` besides how a job ended. A call that didn't ring
  says why in `ring_refused` (relay 0.29+): `no_ring_token` when the phone gave
  no PushKit token, else Apple's reason (`BadDeviceToken` for a development
  build's token, which only Apple's sandbox takes). `ring_watch: false` rings
  the phone alone.

### Test call (plugin 0.239+)

Settings > Calls from Hermes' **Try a test call**, in Conduit and Conduit for
desktop, rings the device calls ring now, at once (`POST /calls/test`,
capability `call-test`): no chat, no model, no turn to end. It goes the way
Hermes' calls go (the main pairing, moved off one the relay refused), never
falls back to a push, and answers where it went: `rang` (and which device),
`not_rung` (a notification went instead, with `ring_refused`), `muted`,
`apple_refused`, `refused` (the relay knows none of the profile's iPhones),
`blocked`, `relay_failed`, `computer` (no iPhone; a computer asking for rings
rang) or `nowhere`. The Apple Watch isn't rung. Answered, Conduit says calls
work and hangs up; the call names the chat `conduit-test-call`, which no
chat has. `hermes conduit-push test-call` rings the same way from a terminal
and prints where it went.

### Hermes asks to call (plugin 0.14+)

The plugin gives Hermes a `conduit_call_user` tool (toolset `conduit`) and a
bundled skill, `conduit_push:calling-the-user` (plugin skills aren't listed in
the skill index, so the tool's description points to it). Hermes calls it
with a `reason` (one spoken sentence, up to 200 characters) and
`asked_by_user`:

- The call rings when the asking turn ends, so it opens on the finished
  result: the turn's final reply is in the chat the call opens, and the
  reason is said first. This works from any chat Hermes runs in (typed
  chats in Conduit or Desktop, other platforms, cron jobs), not only Live
  Voice.
- `asked_by_user: true` needs "call when I ask"; `false` needs "Hermes
  decides". Either way the limits apply, presence holds it, and a session
  already watched keeps one watch (it takes the reason). While presence
  holds (0.158.2+), the tool answers `in_call` at once and sets nothing up,
  so Hermes doesn't promise a ring that won't come; a call for later, once
  something finishes, is still set up with `conduit_call_watch`.
- **What's worth a call (0.16+):** with `rules` written (the user's own
  words, such as "only if production is down"), a call Hermes decides on
  first answers `check_rules` with them. It goes only when Hermes calls again
  with `fits_rules: true` in the same chat, within 10 minutes, while the rules
  are unchanged. Calls the user asked for skip the rules, and Hermes can read
  them but not change them. The rules are checked when Hermes confirms the
  call, not when it rings, and they steer Hermes rather than bind it:
  `asked_by_user` is Hermes' own word (0.14+), so a call it marks as asked
  for skips them.
- **Call watches (0.17+):** the rules only filter the calls Hermes makes;
  they don't watch anything. When the user asks to be called if something
  happens ("call me if the homelab is down for more than 10 minutes"),
  Hermes uses `conduit_call_watch` and only describes the watch: `what`,
  `how` a run checks it, `for_minutes` it must last, and optional `hours`
  (HH:MM-HH:MM) and `unless`. The plugin writes the cron job as a
  `cronjob_manage` tool call through Hermes' dispatch, so a host's own
  `pre_tool_call` guards on cron jobs see it and can refuse it (0.249.0,
  notifier#1389): named "Call watch: <what>", checked every
  few minutes (picked from `for_minutes`), with a fixed run prompt. A
  one-time event ("call me when the results are certified") is a watch too,
  set `once` and, for a slow event, checked every few hours through
  `every_minutes`. A call at a time ("call me at 12:46", "call me in 20
  minutes") is a watch with `at`: the plugin works the time out on the
  user's phone's clock, the job runs once, then, and its call is placed as
  that run begins, so it rings when the run ends even if the model never
  reports (only an `unless` can call it off): usually within two minutes of
  the time instead of at the next check. A time outside the `hours` given with
  it is refused, to be asked about. `how` is optional
  there: what to look up first. The moment stays put when the user travels
  afterwards, a sync never rings a finished one again, and one
  that passed without a call (Hermes was off then) is listed as such. A `once` watch stops after its
  call (its job is paused and listed as finished; a sync of a note that
  still describes it leaves it so, and setting it again starts it over), so
  a later run that reads the event as over and then as back can't ring again (0.177.3, from sixgodgit's #775). The tools steer Hermes
  to a call watch (or a place rule with a call) for any call about
  something after the turn, rather than a job that only sends a message,
  since `conduit_call_user` rings only when its own turn ends. The same
  `what` is the same watch, so asking again changes it instead of adding
  another. `sync` takes every watch the What's worth a call note describes
  (Conduit's "Have Hermes watch for this"): it changes and adds watches to
  match and lists the ones the note no longer mentions, which Hermes asks
  about before removing. `hours` are the user's own, in the time zone their
  phone last shared (Hermes' clock when it shares none), and a watch's run is
  told the phone's time when the host's differs, so both follow them when
  they travel (notifier#2083). A new watch or place rule names the toolsets
  scheduled jobs are allowed (`platform_toolsets.cron`) plus Conduit's, since
  Hermes 1.x gives a job that names none only its look-up tools; one set up
  before that and still quiet is fixed by setting it again.
  With calls off, or Call when I ask off, no watch is
  set up (listing and removing still work), since its call could never ring
  (0.249.0).
- **A watch's runs:** each run checks and calls `conduit_watch_report` with
  whether it's happening. The plugin keeps the incident per job in
  `conduit-call-watches.json`, waits out `for_minutes` and the allowed hours,
  calls once per incident with the run's sentence as the reason, and tells
  the run what to reply (`[SILENT]` while there's nothing to send). A
  recurring watch's call refused because Call when I ask is off is told once
  and leaves the incident open, so a run after it's turned back on rings if
  it's still happening (0.249.6). Hermes
  defers plugin tools behind `tool_search`, so a run reaches the report
  through `tool_call` when it isn't listed, and the run prompt shows that
  call whole, both arguments filled in, with the report before the reply
  (0.177.10); a quoted `"false"` counts, and a
  call without `saw` rings with the watch's name instead. A watch whose job
  carries an older run prompt gets the current one on its next run (0.170.4),
  a prompt edited on the job by hand included.
  `conduit_call_user` refuses in such a run. Watches set up by 0.16.x (jobs
  that load the skill and keep their own state) keep running as written, and
  setting one again by name or id moves it onto the report.
- A call the user asked for while calls are off answers `calls_off` with a
  `conduit://settings/calls` link for Hermes' reply, which opens Calls from
  Hermes in Conduit, and tells Hermes not to set up a call watch instead.
- The tool shows whenever a call can ring, calls off included (0.134.9+): the
  profile is paired, or Conduit on a computer asked for rings in the last 30
  days (0.186+),
  so "call me" reaches it and gets that answer; before, it was hidden while
  calls were off and Hermes faked a call with a watch that "fires right
  away". The watch tool's description says it is never a way to call now.
  Subagents can't call; their parent can. `conduit_call_watch` shows while
  a call can ring on a Hermes with scheduled jobs, and
  `conduit_watch_report` while one can (it only works in a watch's run).
  When `conduit` is off for cron in `hermes tools`, each watch's job gets
  its own toolset list (cron's, plus `conduit`) so its runs can report.
- If `hermes tools` lists the `conduit` toolset as off for a platform, turn
  it on there.

### Alert calls (plugin 0.14+)

With `alerts` on, Hermes also calls when it waits on you:

- **Approval:** an approval request still unanswered after a minute rings
  (kind `approval`, the request's description as the reason), beside its
  usual answerable notification. Answering it anywhere first
  (`post_approval_response`) or the turn ending cancels the call.
- **Question:** the same for a clarify question (kind `question`), answered
  through Conduit's card, Desktop or the CLI. Needs the clarify middleware
  (Hermes with `register_middleware`).
- **Failed turn:** a turn that fails calls in place of its "Turn failed"
  push (kind `failed`).

Alert calls count against the same limits. In the call, Conduit can read the
approval out and answer it by voice.

With `ring_near_expiry` on (off by default), an unanswered approval doesn't
ring a minute after it's raised: it rings five minutes before Hermes gives it
up (`approvals.timeout`), and never sooner than it would with the setting off,
so a timeout of six minutes or less changes nothing. A call can't answer an
approval older than two hours, so with a longer timeout it rings 1 h 50 min
after the approval was raised. Questions are unchanged. A notification still
goes at once. If Hermes restarts while the call is waiting, the approval and
its call are both gone.

With `quiet_at_screen` on (the default, 0.122+), a turn the user is following
on a screen doesn't ring after a minute: its message came from Hermes Desktop
or the web dashboard (an app socket with a browser user agent), from a
terminal (`cli`, or Hermes' TUI), or Conduit has its chat on screen on any
device. Its question or approval rings only if it's still unanswered after
10 minutes, or 90 seconds before Hermes would give up on it if that's sooner
(`approvals.timeout`, 3.5 minutes into an approval by default; the clarify
timeout), never sooner than a minute, so a user who walked away still hears
about it in time. A failed turn sends its usual
"Turn failed" push instead of calling. A turn whose source
can't be told calls as before.

## Hermes changes Conduit settings (plugin 0.19+)

Ask Hermes to set Conduit up ("make live calls more relaxed", "use Gemini
Live with my memory") and it can, through the `conduit_settings` tool, within
what Conduit allows:

- **Conduit decides what Hermes sees.** Each Conduit uploads the settings it
  shares (key, plain-language title and meaning, choices, value and tier) and
  the user's **Let Hermes change settings** mode to
  `PUT /api/plugins/conduit_push/conduit-settings` when it connects, comes to
  the foreground, changes a shared setting, or a turn used the tool. Anything
  it doesn't list (keys, wake phrase setup, Calls from Hermes, Watch access,
  the mode itself) is out of Hermes' reach.
- **Hermes only asks.** `get` lists the settings; `change` keeps a request
  with the value Hermes saw and a reason; `cancel` takes back one Conduit
  hasn't picked up. Requests wait in the profile's `conduit-settings.json`
  for a day.
- **Conduit applies or asks.** It checks every request against its own list
  again. With the default mode, **Ask me every time**, each change waits for
  the user's Apply. With **Small changes without asking**, the small tier
  (how calls sound, voices) applies with an Undo and the rest still asks.
  **Off** refuses everything. A setting the user changed after Hermes read it
  keeps the user's value. Conduit reports each outcome (applied, dismissed,
  conflict, refused, undone) on its next sync, and `get` shows it to Hermes.
- Speech providers and their keys, `voice.gpt_live` and models are Hermes
  settings, not Conduit's: the tool tells Hermes to change those in its own
  config.

The tool shows only once a Conduit has synced with the profile. Limits: 20
requested changes per device per hour, 10 per call, 8 devices per profile.

## Conduit preferences synced across devices (plugin 0.54+)

Every iPhone and iPad signed in to a profile shares Conduit's preferences
through this plugin: appearance, voice settings, CarPlay and the other
saved dashboards (label and address only). Conduit turns this on in
**Settings > Sync across devices**.

- **What's kept.** Conduit sends only the preferences it chooses to sync, to
  `PUT /api/plugins/conduit_push/conduit-prefs`, and stores nothing else
  here. Passwords, sign-in sessions, Cloudflare tokens, custom headers and
  per-device consent never leave the device. The values live in the
  profile's `conduit-prefs.json` (private to the host user).
- **Conflicts.** The later change wins, timed by this host's clock when it
  arrives.
- **Moving to another host.** Either open Conduit on the new host and choose
  **Settings > Sync across devices > Copy this device's settings here**, or
  copy the file across from the command line:

  ```bash
  hermes conduit-push prefs export conduit-prefs.json   # on the old host
  hermes conduit-push prefs import conduit-prefs.json   # on the new host
  ```

  `import` merges, with the imported values winning; add `--replace` to drop
  the ones the file doesn't list. Use `hermes -p <profile> conduit-push prefs …`
  for a profile other than the default. `prefs show` lists what's synced.

## Composer drafts and starred chats synced across devices

When **Settings > Sync across devices** is on and the plugin reports the
`chat-sync` capability, every Conduit signed in to a profile shares composer
drafts and starred chats through this plugin:

- **Routes.** `GET /api/plugins/conduit_push/chats/sync` returns the profile's
  snapshot (`{ok, revision, server_time, drafts, stars}`, `Cache-Control:
  no-store`); `POST /api/plugins/conduit_push/chats/sync` takes
  `{installation_id, device?, drafts?, stars?}` and answers the merged
  snapshot. Both take `?profile=` like `conduit-prefs` and need no pairing.
  Each record names the installation that sent it (`by`) and its device's
  name (`by_name`, the request's `device` as one printable line of up to 60
  characters, `Conduit` when it sends none; older records read ``""``).
- **What's kept.** One record per chat id and kind: a draft's words and quoted
  passages (`text`, `quotes` with `author`, `text`, optional `comment`) or a
  cleared tombstone, and a star's `starred` flag. Attachments and workspace
  references stay on the device that added them. Records live in the
  profile's `conduit-chat-sync.json` (private to the host user).
- **Conflicts and limits.** The newest `updated_at` (epoch ms) wins; ties and
  simultaneous uploads break by installation id, and cleared-draft tombstones
  are kept 30 days (a sync that changes nothing still writes the file when it
  dropped expired tombstones). Caps: 200 drafts, 2,000 stars, 50 quotes per
  draft, a 512 KB file and a 600 KB request; a draft too large to fit is
  refused.

## Hermes asks you to confirm (plugin 0.34+)

Before an action you should OK (sending a message for you, buying, deleting),
Hermes can ask on your phone with the `conduit_present` tool:

- **Tool.** `confirm` keeps a prompt (title up to 80 characters, a Markdown
  preview up to 2,000, a button label up to 24, up to 5 `spoken_yes`
  phrases, `ttl_minutes` 30 by default and at most 1,440) and wakes the phone
  with a `phone.changes` push (`present:<id>`). `wait_seconds` (up to 120)
  waits for the answer. `status` returns waiting prompts and answers Hermes
  hasn't seen yet (or one by `id`); `cancel` takes one back. States:
  `waiting`, `confirmed`, `declined`, `edit`, `expired`, `cancelled`. Only
  `confirmed` means go ahead; on `edit` you send the corrected request
  yourself.
- **Conduit answers.** It shows a panel over everything, calls included, and
  you confirm by tap or, in a call, by voice. It reports answers and fetches
  waiting prompts with
  `POST /api/plugins/conduit_push/present/exchange?profile=`:
  `{"installation_id", "device", "app_version", "results": [{"id", "outcome": "confirmed|declined|edit", "edit_text"?, "via": "tap|voice"}]}`
  answers `{"ok": true, "prompts": [{"id", "title", "preview", "action_label", "spoken_yes", "session_id", "created_at", "expires_at"}]}`.
  The first answer wins; answers for unknown or finished prompts are ignored.
- **From the notification.** The prompt's notification, on the iPhone or
  mirrored to the Apple Watch, offers Approve, Reject and Review (with a
  Conduit build that offers it). Its sealed push carries `confirm`: the
  prompt's `id`, `title` and whole preview as `text`. Approve needs
  end-to-end encryption, Show in notifications on Full previews, and a
  preview of at most 600 characters with no picture, file, card or HTML in
  it (code is shown exactly as written), so the notification shows all of
  what it covers; any other sealed one
  offers Reject and Review, and a pairing without encryption offers neither.
  The answer goes to `POST /api/plugins/conduit_push/present/answer?profile=`:
  `{"installation_id", "id", "outcome": "confirmed|declined"}` answers
  `{"ok": true, "status": "answered|not_waiting"}`. Directions, a room's or a
  Link's asks and a computer's ask are answered on their panels only.
- **From another plugin.** One that keeps a prompt with
  `present_store.PresentStore(home).confirm(...)` and wakes the phone with
  `client.enqueue(events.push_event("phone.changes", identifier="present:<id>", mode="alert", ...))`
  gets the same buttons: `enqueue` adds `confirm` from the kept prompt.

The tool shows only once a Conduit with `present-v1` has exchanged with the
profile; subagents can't use it. Prompts live in the profile's
`conduit-present.json` (answers are kept a week). Limits: 20 prompts an
hour, 20 waiting at once, 60 exchanges a minute per profile.

## Hermes shows things during a voice call (plugin 0.44+)

In a Conduit voice conversation (Local Live, Classic voice, or a live call
that hands work to Hermes), a table, steps, a chart or links are better seen
than heard. Hermes puts them on the call's screen with `conduit_show`
(`title` up to 80 characters, `markdown` up to 8,000) and says in a sentence
that they're there. Voice turns get a note saying so while a Conduit that
shows cards is connected.

- **No push.** The card is kept in `conduit-present.json` and listed in the
  same `present/exchange` answer as `"cards": [{"id", "title", "markdown", "session_id", "created_at", "expires_at"}]`
  (only when there are any). Conduit exchanges as soon as it sees the tool
  in the turn and again when the reply ends, and shows each card once.
- **Short-lived.** A card is dropped after ten minutes: it belongs to the
  conversation it was shown in.

The tool shows only while a Conduit that says `show-cards` in its exchange's
`features` has exchanged with the profile in the last six hours, or one that
says `chat-cards` has exchanged in the last 30 days (boards in a typed chat,
below). Neither needs a relay pairing (0.241.1+): cards go through the
dashboard, so a Conduit signed in to it is enough. Only a `show-cards` phone
gets a call's cards, from the exchange; subagents can't use it. Limits:
60 cards an hour, the newest 20 kept.

A turn whose message Conduit reported as typed (see "Where in Conduit a
message was sent") keeps nothing for a call's screen (0.131.3+): its chat is open, not a
call. Cards go to the chat, from the tool's answer; Markdown alone answers
`"error": "typed_chat"`, so Hermes writes it in its reply rather than telling
the user to look at a screen that shows nothing.

The same goes for any turn while no call is live (0.193.3+), spoken or
unreported: a message sent with an attachment (Hermes changes its text, so
Conduit's report can't match it), a Shortcut, a call's job that ends after
the hang-up. A card is kept for a call's screen only while the call presence
Conduit renews during a call (or the Watch audio bridge holds) says one is
live; otherwise nothing would claim it.

### Map and place cards (plugin 0.45+)

`conduit_show` also takes `cards`: up to 12 maps, places and other cards Conduit draws (four before boards, below)
natively, in a typed chat as well as on a call. `markdown` is optional with
cards; without it, the cards' own Markdown (each place with an Apple Maps
link) is what a phone that doesn't draw cards, or another client, shows.
A call-screen card whose Markdown is only that text carries `"fallback": true`
in the exchange (0.45.1+), so a phone that draws the cards leaves it out.

- **One schema.** [`cards/card-schema.json`](cards/card-schema.json) is the
  only definition. The tool's `cards` parameter is built from it and
  `card_schema.py` normalizes against it. Conduit ships a byte-identical copy
  for the live models' `show_on_screen` and fails its CI when the copy
  differs from main; [`cards/card-vectors.json`](cards/card-vectors.json)
  holds examples both test suites run. Change both files together and merge
  here first.
- **Sourced facts only.** The phone adds address, category, phone, website,
  travel time and Look Around from Apple Maps when it draws a card; the
  schema has no fields for them. A rating, hours, price or photo needs a
  `source`, or it's dropped; a place's or person's photo also needs an https
  `url`.
- **Kept in history.** The tool's answer carries the normalized cards
  (`{"ok": true, "cards": [...], "markdown": "..."}`), so the chat's history
  keeps them and Conduit draws them whenever the chat is opened; `markdown`
  is the cards' own text (0.128+), which Conduit shows in a card's place
  whenever it can't draw it. With no call screen, a
  Conduit that says `chat-cards` in its exchange's `features` still gets
  the tool, and the card shows in the chat only. A turn that isn't from
  Conduit (Desktop, or a messaging app through Hermes' gateway) is refused
  with `not_conduit`, and from 0.128 the answer's `markdown` is the cards'
  text for Hermes to put in its reply. Hermes Desktop with the plugin's
  Desktop half turned on (0.130+, below) draws the board instead. In a group room this host runs, with
  every Conduit saying `room-boards` (0.129+), the board is kept for Conduit
  to draw under the agent's next message in the room (`GET
  /boards/rooms?room_id=<id>`, a room's boards with the profile that showed
  each and when), and the answer says the room's other agents read only the
  message. Any other room's turn gets the board as text, with
  `group_room`. Either way a room gets no follow-ups (a tap would speak for
  the user to the whole room), and other people's agents may read it, so
  contact cards (numbers, a drafted text) are left out. A classic `hermes` terminal turn can't be told apart
  yet (Hermes doesn't bind its platform for tools), so it isn't refused.
- **Live calls.** A saved call's assistant turn can carry `cards`
  (`POST /voice/sessions`): kept with a chat's call and returned by
  `GET /voice/chat-calls`; in a call saved as its own row, written as their
  Markdown after the turn's text.

### Information cards (plugin 0.46+)

Cards can also be `stats` (big numbers with a change and a small line),
`chart` (line, area, bar, stacked, pie, donut, scatter, range, waterfall,
histogram, combo or heatmap, drawn natively), `weather` (now,
the next hours and days), `comparison` (two to four options, one
recommended at most) and `steps` (what you need, then steps the user can
tick off, with timers). Each type has its own field, and the schema's rules
keep only that field.

- **Where it's from.** These cards take a card-level `source` (`name`, and
  a `url` if any), shown on the card. A forecast needs one or it's dropped;
  without one, the other cards read as Hermes' own.
- **Only where they're drawn.** A Conduit says `info-cards` in its
  exchange's `features` when it draws them. Unless every Conduit that
  draws cards (`show-cards` or `chat-cards`) and exchanged with the profile
  in the last 3 days on the newest Conduit build among them says it (30 days
  before plugin 0.130; every build before 0.152), the tool leaves them out
  (`unsupported_cards` when nothing else is left). An older build that
  opens the chat shows those cards as nothing until it updates. Each phone's exchange
  also leaves out the cards it can't draw and shows the Markdown instead.

### Media, contact and live cards (plugin 0.47+)

- **`media`**: up to 12 photos, videos or audio clips, as direct https links
  (`kind`, `url`, and `title`, `by`, `caption`, `duration`, `artwork`,
  `page`). Conduit shows photos in a gallery and plays video and audio
  itself. A media card needs a `source`.
- **`contact`**: up to six people (`people`: `name`, `detail`, `phone`,
  `email`, `url`, `address`, `note`, and a `photo` with its source). Conduit
  offers Call, Message, Email and Add to Contacts, and says "In your
  contacts" when the person matches one the user already has (checked on
  the phone, only when Conduit already has access). A phone or email that
  doesn't read as one is dropped. A person can carry a `message`, a text
  Hermes wrote for the user to send them (plugin 0.67+, only with their
  `phone`, or from plugin 0.176 with their `email` when they have no phone,
  since Messages sends to an email address over iMessage): Conduit shows it
  with Send text, which opens Messages filled in, and only the user's tap
  sends it. A Conduit that says `text-drafts` in its exchange gets it; for
  any other, the tool leaves the text off the card and tells Hermes to give
  it in its reply. A text to an email goes only to a Conduit that also says
  `email-texts`.
- **`status`**: where something in progress stands (`state`, `phase`
  waiting/active/done/problem, `progress` 0–1, `detail`, `eta`,
  `milestones`).
- **Live names.** Any card can carry `live`, a name Hermes picks. Showing a
  card with the same live name again in the conversation replaces the
  earlier one, on the call screen and in the chat, so Hermes keeps a
  delivery, a score or a job's progress up to date by showing it again.
  Cards shown beside the earlier one stay.
- A Conduit says `media-cards` and `live-cards` in its exchange when it
  draws them; the same gating as information cards applies. A Conduit that
  also says `local-card-media` draws gateway-local image files inside `media`
  and `composed` cards (paths inside the gateway's `images`, `screenshots` or
  `cache` folders, validated symlink-safe up to 16 MB and stamped with their
  modification time so live updates swap frames cleanly); older Conduits have
  those items left out with a note to attach `MEDIA:<path>` in the reply. A
  Conduit that also says `live-card-frames` receives a host-maintained
  `frames` ring (up to 12 archived frames per `live` media/composed card under
  `<hermes_home>/cache/conduit-live-frames/`, up to 200 rings, 7-day retention)
  once two or more frames exist, so the user can scrub back through earlier
  screenshots even when an agent overwrites the same path in place;
  model-supplied `frames` are always stripped before recording.

### Boards (plugin 0.128+)

One `conduit_show` call is a board: up to 12 cards, laid out by Conduit
(small cards side by side on a wide window), with two more parameters from
the schema's `board` section.

- **More kinds.** `table` (`columns` and `rows`, up to 6 by 50; a number,
  blank or null cell becomes text in its place, and a row with the wrong
  number of cells is dropped; the user sorts by any column), `timeline`
  (days or phases with timed stops, a stop's `place` opening in Apple Maps),
  `checklist` (items in optional `group`s, one per text), `list` (things
  with a `detail`, a `value`, a link and a sourced https photo; `ranked`
  numbers them), `progress` (goals with a value, a goal above 0 and a unit)
  and `callout` (a tip, note or warning).
- **`layout`**: `tabs` shows one card at a time, each card's title its tab;
  `stack` (the default) one under another.
- **`next`**: up to four follow-ups, each the message the user would send.
  A tap sends it as theirs and a long press puts it in the composer. One
  that starts with `/` or `!`, holds a backtick or an `@` reference, or
  repeats another is dropped, so a tap can only ever ask.
- **Exact errors.** The answer's `problems` lists what was dropped or cut
  and why, by path (`next[2]: "/new" isn't a plain message, left
  out`; a table row by its first cell, `cards[0].table.rows: the row
  starting "Lisbon" has 1 cells for 2 columns, left out`), so Hermes can fix
  it and show the board again.
- **Checklist ticks** are kept in the profile's `conduit-checklists.json`
  (200 checklists, forgotten after 90 days untouched): Conduit reads a
  chat's with `GET /boards/checklists?session=<id>` (every id the chat is
  known by) and sends each tick with `POST /boards/checklists` (`sessions`,
  `key`: its live name, else its title, else `checklist`, `title`, `items`,
  and `change`: the item and whether it's ticked), which the host applies to
  the newest ticks any device saved; a body with `ticked` instead sets them
  all. Hermes hears a changed checklist once, at the chat's next turn.
- **Interactive cards' state** is kept in the profile's
  `conduit-card-state.json` (200 cards, forgotten after 90 days untouched):
  Conduit reads a chat's with `GET /boards/card-state?session=<id>` and,
  once the user stops changing a card (never a save per slider frame),
  sends its whole state with `POST /boards/card-state` (`sessions`, `key`:
  its live name, else its title, else `card`, `title`, `state`: the card's
  list of named values). The newest save wins. Hermes hears a changed card
  once, at the chat's next turn, with its values.
- **Cards written in a reply.** On a typed turn from a Conduit that draws them
  (`ui-cards` in its exchange), Hermes may write a composed card straight
  into its reply as a `ui` code block of JSX-style tags (`card_markup.py`),
  with no tool call. Conduit sends the markup it has so far to
  `POST /boards/ui` (`blocks`: up to 12, each its `markup` and whether it's
  `final`) and draws the `card` that comes back for each, or its `markdown`,
  while the reply streams: a part shows once its tag closes. The card goes
  through the same checks as `conduit_show`'s, nothing is kept, and what was
  left out is told to Hermes once, at the chat's next turn. A notification
  shows the card's title. `<Image query="sesame bagel">` is a picture this
  host finds (`card_pictures.py`): the card is drawn at once with its place,
  and the picture fills it when it's there. The search is Hermes' own
  `web_search`; the picture is the one a page it found names for itself
  (`og:image`), saved under `cache/conduit-pictures` (the 300 lately asked
  for), so no phone asks that site for it. Hermes hears of it only on a turn
  from Conduits that wait for one (`card-pictures`) and with a web search set
  up. `<Data name="temp" tool="mcp__weather__now" args={{city: "Boston"}}
  path="current.temp" start={72} />` is a state value filled from a tool's
  answer (`card_data.py`): the card draws with `start` while the reply
  streams, and as the reply ends the call runs as one of that turn's (8 s at
  most, under the chat's own rules) and what came back is written into the tag
  as `got`, so the chat keeps what each card showed. The route's `filled`
  names those values, which the state saved for a card never sets back. The
  card never reaches the tool: `args` is written out by the model, never made
  from what the user typed, and only tools that change nothing run, the
  calendar's, contacts', Maps' and health's reads, `web_search`, and MCP tools
  their own server marks read-only. Hermes hears of it on a turn from Conduits
  that say `card-data`.
- **Charts and tables in a card.** A composed card's elements include `chart`
  and `table`, with the data a chart card and a table card hold, and `bind`
  sets their `labels`, `values` and `rows` from the card's state, so a loan's
  curve or a filtered list follows a slider on the device. In a `ui` block
  they are `<Chart kind="area" labels={years} values={balance} />`, with
  `<Series name values />` inside it for several lines, and `<Table columns
  rows />`. A Conduit without `card-charts` in its exchange gets such an
  element as text, and a chart card of a newer kind as its nearest one.
- **Taking a card out.** `POST /boards/export` (`card`: the one on screen,
  with what the user set on it) answers with its `title`, its `markdown` and
  its `tables`, each table or chart as `{title, csv}` (`card_export.py`,
  `card-export`). Text a spreadsheet would run as a formula stays text.
  Nothing is kept. Conduit makes the picture itself.
- **Recipes.** The `conduit_push:drawing-boards` skill holds the plans for a
  trip, a comparison, a dashboard from the user's data and a tracker. On a
  turn from a Conduit that draws boards, Hermes gets a short rule on when to
  draw one: only when the user asks to see something or the answer would be
  hard to read without it, never for an explanation, advice or a short
  answer, a second one in a reply only when it shows something the first
  doesn't, the user's own wishes about cards first, and
  never data as an HTML `::preview` page. A Conduit that draws the HTML a
  reply writes (`reply-html` in its exchange: a page in a card, and
  `<details>`, `<mark>`, `<kbd>` and colored text) hears it may write HTML,
  but only for a visual no card covers, never for data a card can show. A
  profile with Conduit's Settings > Chat > Proactive boards on
  (`display.conduit_proactive_boards: true`, off by default) hears another
  rule: draw without being asked when a visual makes an answer clearly easier
  to understand, an explanation's included, with a `mermaid` diagram in the
  reply for an architecture or a workflow. A spoken turn keeps the first rule.
- **Older Conduits.** A Conduit says `board-cards` in its exchange when it
  draws boards. Until every Conduit that draws cards does, the tool leaves
  the new kinds out, keeps the first four cards, drops `layout` and `next`,
  and tells Hermes to give the rest in its reply; a call screen's phone
  without it gets four cards and the Markdown.

### Composed cards, buttons and templates (plugin 0.140+)

For anything the other kinds don't fit (an email ready to send, a day's
agenda, an idea to act on), a `composed` card is built from `sections`: up
to 8, each a `column` or a `row` of up to six elements, a section marked
`more` folded until the card is opened. Elements: `text` (role heading,
body, caption or mono), `metric`, `badge`, `icon` (an SF Symbol name),
`image` (https), `progress` (0 to 1), `divider`, `field`, `button`, `chart`
  and `table`, each
with a `tone` where it has one (neutral, accent, good, warning, bad).
Conduit owns the fonts, colors and spacing. There is no HTML; script runs
only in an interactive card, below.

- **Buttons.** A `button` element, or any card's `actions` (up to three at
  its foot): `open` a link (https, or `maps:`, `tel:`, `sms:`, `mailto:`,
  `calshow:`, `x-apple-reminderkit:`, with no spaces or quotes), `copy`
  text, `send` a message as the user (a plain message, as a follow-up must
  be), or `tap`. A `confirm` question is asked before it goes; one primary
  button per card.
- **Fields**: `text` (with `lines` and a `placeholder`), `choice` (2 to 6
  `options`), `toggle` (on or off), `date` (a real day as YYYY-MM-DD, or with THH:MM) and
  `number` (within `min` and `max`), each with an `id`, a `label` and a
  starting `value`; six per card. A field whose id, label or placeholder
  names a password, passcode, PIN, one-time, 2FA, MFA, login, access, unlock, reset,
  recovery, activation or verification code, token, API, auth, private, master,
  security, backup, verification or recovery key, passphrase, seed
  phrase, credentials or other secret is refused, in the languages Conduit
  ships as well as English, full-width letters included.
- **Taps.** Conduit posts a tap to `POST /boards/taps` (capability
  `card-taps`; `sessions`, the `card` as the chat holds it, the button's
  `action` id and the fields' `values`), then sends the user's message about
  it ("Send · Email to Mei"). That message's turn hears the tap once, with
  the card's Markdown and the field values, kept in the profile's
  `conduit-card-taps.json` for 15 minutes. When Conduit doesn't send that
  message after all (the chat changed, or the user typed meanwhile), it
  drops the tap with `DELETE /boards/taps?id=` (capability `card-tap-drop`),
  so a later message starting with the same label doesn't hear it. A tap is the user's OK for
  exactly what the card showed (Eric, 2026-11-07, issue 1946): the agent
  does it with its own tools and shows the card again under its `live`
  name with the result.
- **Templates.** `save_templates` saves up to four composed cards per call
  under a name (lowercase letters, digits and dashes), with `{{slot}}`
  wherever a value goes and `repeat` on a section drawn once per item of a
  list slot (`{{events.time}}`), each item one of the card's 8 sections
  (items past that are left out with a note); leaving `card` out deletes one. A card
  `{"type": "template", "template": {"name": …, "fill": {…}}}` is filled on
  the host before it's checked, so Conduit only ever sees composed cards.
  Templates are kept per profile in `conduit-card-templates.json` (50 at
  most, 16 KB each), checked with sample text when saved, and named in the
  drawing rule.
- **Where.** Group rooms keep only `open` and `copy` buttons, and no fields,
  since a tap there would speak for the user to everyone in it. The Desktop
  half draws composed cards and buttons; Markdown shows buttons as links and
  as replies the user can type.
- **Older Conduits.** A Conduit says `composed-cards` in its exchange when it
  draws them. Until every Conduit that draws cards does, composed cards are
  left out and buttons and fields are taken off other cards, and Hermes is
  told to offer them in its reply.
- **Interactive cards.** A composed card can carry `state` (up to 24 named
  values: a number, text, on, numbers or texts) and `code` (JavaScript, up to
  8,000 characters) that Conduit runs on the device in a sandbox with no
  network, one Web Worker per card, stopped if it runs too long. `bind` on an
  element makes its text, value, label, tone, progress or a send or copy
  target follow an expression over the state and what the code's
  `derive(state)` returns (an image's url and an open button's link never
  do). Fields add `slider` and `stepper` (`min`, `max`, `step`) and
  `segmented`; a field's value can bind to one state value, and its `on`
  names a function called as it changes; a `run` button calls one on the
  device, with no message to the agent. Sections nest (`id`, then `in`, three
  levels) as rows, columns, `grid`s (2 to 4 `columns`) and `tabs` (each
  inside section's `label`), up to 16 sections. The runtime is
  `cards/runtime.js`, copied byte for byte into both apps. Every element
  keeps its written value as the starting value, so the Markdown and a
  Conduit without `card-code` in its exchange show the card at its start:
  for those, `conduit_show` drops the state, code, binds and run buttons,
  draws sliders and steppers as number fields and segmented as a choice,
  puts every section at the top and keeps the first 8, and tells Hermes.

### Review cards (plugin 0.147+)

A `review` card shows options to choose between when they're easier to see
than to describe: layouts, colours, charts, posters, a before and after.
It's a mockup review in the chat, not a code review.

- **Input** (`inputs.review`): `decisions`, up to six, each a `title`, a
  line of `text`, a `layout` (`side`, `switch` or `before_after`) and 2 to
  6 `options`, each a `label`, a line of `text`, `recommended` on one, and
  one of `html` (a self-contained page, up to 300,000 characters), `file`
  (the absolute path of an `.html` page or a picture on this host) or
  `image` (an https link). To show the next round, give the review's `id`
  from the earlier card.
- **Kept on the host.** The pages go in the root home's `conduit-reviews/`,
  round by round (up to 6 MB a round, 99 rounds, 300 reviews, a month
  untouched); the card carries labels and ids only. Conduit reads a round
  with `GET /boards/reviews?id=&round=` (capability `review-cards`).
- **Marks.** One decision is a quick pick the user taps in the chat; several
  open the review sheet, where each option draws at a phone, tablet or
  desktop width, light or dark, and each decision is marked Approve, Change
  or Skip with a note. Conduit posts the marks as a tap (`POST /boards/taps`,
  `action: "review"`, with `review.round`, `review.marks` and a note), kept
  with the round, then sends the user's message ("Sent review · Recipe app
  home", "Picked B · Line"); that turn hears the marks once. The next
  round's card lists what earlier rounds approved or skipped.
- **Bot Mode.** A workstream writes the options' pages and reports them; the
  Bot Chat shows the review with `for` set to it, like `W3`, or with
  `conduit_show {"from_work": "W3"}`, which shows the review the plugin
  built from the pages the report names, as the next round when one is
  open for that workstream. The plugin
  keeps that workstream with the review and sends the user's marks on to it
  as a follow-up (reopening it if it was resolved); every later round
  stays with it, and a round for another workstream is refused.
- **Where.** Typed chats and the Bot Chat only: a group room (votes come
  later), a workstream's own chat and a live call get a note to describe the
  options instead. A spoken turn with no call live (a call's job that ends
  after the hang-up) shows it in the chat, like a typed one (0.193.5+).
  Desktop and messaging apps get the decisions' Markdown.

### Diff cards (plugin 0.133+)

A `diff` card shows changes line by line: a code review, a commit, a config
change or two versions of any text. It's for showing work, not doing Git:
the plugin never runs git, it reads a diff the agent already has.

- **Input** (`inputs.diff` in the schema, the only card field tools take in
  another shape): `patch`, a unified diff as `git diff`, `git show`,
  `gh pr diff` or `diff -u` print it; or `patch_file`, the absolute path of
  such a file on this host (up to 2 MB), so a long review costs the model a
  path instead of writing the diff out; or `before` and `after`, two texts
  the plugin compares, with `name` for the file. Put the pull request or
  commit link in the card's `source`.
- **What's kept.** Files (path, old path for a rename, added, deleted,
  renamed or modified, binary), each hunk's starts and the function after
  `@@`, and each line with its `+`, `-` or space; tabs become four spaces
  and a line past 1,000 characters is cut. At most 300 files and 20,000
  lines; the totals count everything, and `problems` says what was left out.
  A file that doesn't read as a diff is refused and nothing of it is said
  back, so `patch_file` can't put any other file on screen.
- **Long diffs stay on the host.** A diff up to 150 lines over up to 20 files
  travels whole in the answer. A longer one is kept in the root home's
  `conduit-diffs/` (200 at most, forgotten after 30 days), and the answer's
  card lists its first 100 files with their counts and an `id`; Conduit and
  the Desktop half read the whole diff with `GET /boards/diffs?id=<id>`
  (capability `diff-cards`) when the user opens a file. The chat's history,
  and so the model's context, never holds a long diff.
- **Markdown** lists the files with their counts and shows the first 40
  lines in a `diff` block.
- **Older Conduits.** A Conduit says `diff-cards` in its exchange when it
  draws them; until every Conduit that draws cards does, a diff card is left
  out and Hermes hears to give it in its reply.

### Boards in Hermes Desktop (plugin 0.130+)

Hermes Desktop lets a plugin draw only where the model writes a
`::name{…}` line in its reply, not in a tool's result, so the plugin ships a
Desktop half, `desktop/plugin.js`, that claims `::conduit-board{id="…"}`.
Desktop copies it from the plugin's folder and lists it in Capabilities ›
Plugins as "Conduit boards", off until you turn it on there.

- **The half says it's there.** While it's loaded it posts
  `POST /boards/desktop/seen` (at load and every ten minutes, and
  `{"gone": true}` when it's turned off); the plugin counts it as loaded for
  half an hour after the last one, so a Desktop that quit stops counting
  within that, in the root home's
  `conduit-desktop/half.json`, for every profile (the boards are in
  `boards.json` beside it).
- **The line.** In a chat sent from Hermes Desktop itself (not the web
  dashboard in a browser, which draws no line) with the half loaded,
  `conduit_show` keeps
  the board (500 at most, forgotten after 30 days) and answers with
  `directive`, the line for Hermes to write where the board goes, and the
  cards as usual, so Conduit draws them when it opens the chat (and hides the
  line). Hermes also hears the one-line drawing rule on a Desktop turn then.
  Without the half, the board goes in the reply as Markdown, as before.
  `conduit_show` is offered only while a Conduit that draws cards has been in
  touch with this host lately, so boards in Desktop need the Conduit app too:
  the iPhone, or Conduit for desktop on its own (0.241.1+). A Conduit signed
  in to the dashboard is enough: cards go through the dashboard, not the
  relay. A Conduit says which cards it draws in its exchange, and any other
  kind is left out for Hermes to give in its reply.
  The tool's schema lists each card field by what it is, not what goes
  inside it (about 14 KB instead of 35 KB on every request, notifier#1476):
  `card_fields` (up to 8 field names, such as `places` or `sections`) answers
  their full shape from `cards/card-schema.json` and shows nothing, and the
  drawing-boards skill tells Hermes to ask before it first fills a field.
- **The line in Conduit (plugin 0.196+).** In a chat in Conduit the board
  is drawn from the tool call, so it never needed the line. A Conduit that
  says `placed-boards` in its exchange draws the board where the reply
  holds the line instead, under the words it goes with, and leaves it out
  of the call's row: `conduit_show` then keeps the board the same way and
  answers with `directive` on Conduit turns too, telling Hermes the line is
  optional there. A reply without the line keeps the board above it, as
  before, and so does an older Conduit, which hides the line.
- **Drawing.** The half reads the board with `GET /boards/desktop?id=<id>`
  and draws stats, charts, comparisons, steps, status, tables (sortable),
  timelines, checklists, lists, progress, callouts and diffs (each file
  folding open to its lines, a long diff read from `GET /boards/diffs` when a
  file is opened) as cards, tabs when the board has them, and its follow-ups as buttons that send to that chat;
  maps, places, weather, media and contacts show as their own Markdown.
  Checklist ticks go through `/boards/checklists`, the same ticks Conduit
  shows. A board that's gone says so.

## Health data from Conduit (plugin 0.23+)

Conduit can share Apple Health data with a Hermes profile so the agent can
answer "how did I sleep?" or "how active was I this week?". It's off until
the user turns it on in Conduit, per category (activity, heart, sleep,
workouts, body, vitals, fitness, mobility, cycle, symptoms, hearing,
nutrition, other; plugin 0.208+ for mobility, cycle and the newer activity
and fitness metrics, 0.213+ for symptoms, hearing, nutrition, other data and
the rest of Apple Health's types), with how far back to start.

- **Straight to this host.** The phone posts to
  `POST /api/plugins/conduit_push/health/ingest` over your dashboard
  connection. Health data never passes through the push relay or any
  Conduit server.
- **Sealed end to end.** Each phone agrees a key with the profile once
  (`POST /health/key`, X25519: only public keys cross the wire, so watching
  that exchange doesn't reveal the key). Every batch is sealed with
  ChaCha20-Poly1305 under an HKDF-SHA256 key from it, on top of any TLS, so
  even a dashboard on plain http in your LAN never carries health data in
  the clear. Like any plain-http service, someone actively tampering with
  the connection while the key is set up could still intercept it: use
  HTTPS or a private tunnel when you can.
- **Who can use these routes.** Anyone signed in to your dashboard, as
  for every other dashboard route; push pairing isn't needed. A signed-in
  client could register a new key under a phone's device id and send data
  in its name (the phone notices on its next sync and sets up a new key),
  so treat dashboard access as access to your health data. A new device key
  for a device id drops what the earlier key sent (the phone sends it all
  again), so a re-key can't be used to read a phone's data back; the same
  device key again keeps it, since only that phone can use it.
- **Refusals.** A request the store refuses answers with its HTTP status
  and `{"detail": "<message>", "code": "<word>"}`. `unknown_key` and
  `bad_seal` (409) mean this host doesn't have the phone's key (the phone
  sets up a new one); `too_many_devices` and `schema` (also 409) don't. The
  location routes answer the same way. Other errors carry only `detail`.
- **Summaries first.** Conduit sends the hourly and daily totals Apple
  Health computes on the phone (iPhone and Watch already merged), a summary
  per night of sleep, sleep stage segments, workouts, the logged days of a
  period, and each logged symptom or other entry Apple Health keeps as an
  event (a test result, a heart notification, a stand hour). Raw readings go
  only for categories where the user turns on detailed readings.
- **Stored here only.** The profile's `conduit-health.sqlite3`, mode `0600`.
  A newer computation of a window replaces the older one; a deleted workout
  or reading stays deleted (its id is kept for 30 days to turn away a late
  re-send). History is kept as long as the phone shares it. `GET
  /health/status` reports the device's key, categories and last sync, never
  values, and the metrics this plugin keeps (so Conduit sends only those); `POST /health/wipe` deletes one device's data and key (or
  everything with `{"all": true}`), and Conduit's "Delete health data on
  this host" calls it. Only the voice read below returns health data.
- **Read-only tool.** `conduit_health` (actions `overview`, `daily`,
  `hourly`, `sleep`, `workouts`, `cycle`, `symptoms`, `records`, `samples`; at
  most 92 days per call) with
  its skill `conduit_push:reading-health-data`. It's listed whether or not a
  phone has synced data yet, and until it has, its answer says where to turn
  the sharing on; subagents can't use it. What it returns goes to your
  agent's model like any tool result, which Conduit tells the user before
  they turn sharing on.
- **Detailed readings.** For `samples`, request one metric and optionally
  narrow the local dates to a time window with `sample_start` and
  `sample_end`. Use whole seconds and a UTC offset or `Z`. A reading's
  start must fall at or after the first time and before the second.
  Each call returns up to 500 readings. If you need more, repeat the same
  query with `next_sample_offset` as `sample_offset`. Start over if a sync
  changes the readings between calls.
- **Other profiles on this host** (plugin 0.194+, capability
  `phone-health-profiles`). With "Share with this host's other profiles"
  on in Conduit's Settings > Health (a batch's `other_profiles: true`, kept
  per device; absent leaves it as it was), every other profile on the same
  host that is paired with the same iPhone (the same relay installation in
  its `conduit-push.json`) reads that device's data with `conduit_health`,
  and its overview names the sharing profile. A profile that a phone syncs
  health to itself always reads its own, and if several profiles share
  with the others the first wins (default, then named ones
  alphabetically). When you move health to another profile, the old one
  stops counting (plugin 0.195.7+): a device that turned every category
  off there, or has since synced into another paired profile's store, is
  no longer that profile's own data, so it reads the shared store too. Voice reads stay with the sharing profile, whose key
  they're sealed with.

Limits: 4 devices per profile, 6,000 items and 3 MiB of data per batch
(about 4 MiB sealed; Conduit sends at most 2 MiB and halves a batch the host
or a proxy in front of it turns away as too large), 120 uploads a minute per
profile.

### Voice reads (plugin 0.25+)

Gemini Live, Grok Live and GPT-Live run at Google, xAI and OpenAI, driven by
Conduit, so they can't call Hermes' tools. When the user lets a voice mode read
their health data in Conduit's Settings > Health (off by default and asked per
mode, naming the voice provider, since that company may not be the one Hermes
uses), Conduit offers the voice model `conduit_health` with Hermes' own
description and parameters (minus `device`: a voice read covers only the
asking phone), and runs each call here. That switch lives in Conduit; the
host's boundary is the seal:

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/voice-tools` | Tools this profile can answer for voice (name, description, parameters, which key seals them); empty until a phone has synced |
| POST | `/api/plugins/conduit_push/voice-tools/call` | One sealed read: `{v: 1, tool, device_id, kid, call_id, nonce, ct}` in, `{v: 1, nonce, ct}` out |

- **Sealed both ways with the device's own health key**, with its own HKDF
  directions (`conduit-health-v1 voice device-to-host` / `host-to-device`)
  and associated data binding the tool, key, device and call id. Dashboard access
  alone opens nothing.
- **Only the asking device's data**, matched by id (never by name), so
  another device or a newly registered key reads nothing.
- **Never across keys.** If the device registers a new key while a read
  runs, the answer is refused with `unknown_key` (409) instead of being
  sealed to the old key. The calendar, phone and location reads, and the
  phone's changes exchange, do the same (plugin 0.51.3+).
- Read actions only (the same handler as `conduit_health`), 60 reads a
  minute per profile. Conduit keeps the log of what each call read.
  Shared vector: `tests/health_vector.json` (`voice`).

Calendar and phone status (plugin 0.29+): once a phone shares them,
`conduit_calendar` (read actions only: overview, calendars, events, free_busy,
next, reminders) and `conduit_phone` (status) join the list with `key:
"phone"`. Their call is the phone feature's sealed exchange with `op:
"voice"` (`{v: 1, device_id, kid, call_id, op: "voice", nonce, ct}`, the
tool's name inside the seal: `{call_id, tool, args, provider}` in, `{call_id,
result}` out), answered for the asking phone only. Conduit asks for this per
voice mode in Settings > Calendar & phone. Adding or deleting an event or
reminder in a call is the phone's own tool, with spoken confirmation (deleting
takes the item's id from these reads), so no write is offered here. With plugin 0.30, `conduit_phone` also offers `alarms` (the alarms and
timers Hermes set) and `conduit_contacts` (`people`) joins the list, each once
a phone shares it; setting an alarm or timer in a call is the phone's own tool
too.

### Signed-in voice reads (plugin 0.194.3+)

Conduit for desktop's live calls are signed in to the dashboard but have no
device key to seal with. So the phone also tells the host, inside each
store's sealed sharing, which voice modes the user lets read that data: the
same per-mode choice its own calls follow, as `voice_readers` (Conduit's mode
ids: `gemini-live`, `qwen-live`, `gpt-live`, `grok-live`, `local-live`) in the
location and phone stores' `sharing`, and in a health batch (absent means
unchanged there). A phone that leaves it out lets no signed-in call read
anything. For a signed-in call the host answers only those modes, from the
device that allows them, the last one synced:

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/voice-tools?reader=<mode>` | The tools that mode may use (the same entries as the sealed list) |
| POST | `/api/plugins/conduit_push/voice-tools/read` with `{reader, tool, args}` | `{ok, result}`, the tool's answer; 404 when the user doesn't let that mode read it |
| GET | `/api/plugins/conduit_push/voice-context?reader=<mode>` | `{ok, context}`: lines for the call's start, where the user is (the saved place or area of the latest fix of the last 6 hours, never coordinates, never while paused) and their phone's battery, CarPlay and Focus, as shared; `""` when nothing is allowed or fresh |

Each store is read as its agent tool reads it, through another profile's
store when that one shares with this host's other profiles, and each read, the briefing's
included, is logged as that mode's call: in the store's read log where it
keeps one (location, under `<profile>: <mode> call` when another profile
read it), and in the host's log for every read. A bad `reader` is a 400. The
plugin reports `voice-readers`.

## Events from Shortcuts automations (plugin 0.73+)

Conduit's **Log to Hermes** Shortcuts action keeps what an automation hands
over (a notification from an app the user picks, a message, an email, a
Wallet payment, an NFC tag, a sound the phone heard) on this host, for the
agent to look up later with `conduit_inbox` ("what did the bank send me
today?"). Logging starts no chat, sends no push and works with Pulse off.

With Pulse on, its report and (plugin 0.76+) its morning brief read what was
logged since the last report, and the user's watches (things they asked to
be told about, which Pulse memory keeps) are checked against new events as
they arrive: a run starts at most every 15 minutes, and later arrivals ride
the next one. A watch still open after a month asks if it's still wanted. A
report item, the brief or a watch's message may quote an event, but Pulse
memory never keeps other people's messages or facts about who sent them
unless the user asks, with one exception: deadlines (plugin 0.90+).

- **Deadlines.** With Pulse memory on, each memory run also reads the events
  logged since the last (the first read goes back 7 days; NFC tags and
  sounds are skipped), on memory's daily budget, and keeps the deadlines in
  them: a day by which something of the user's ends, renews or is due, like
  a free trial, a bill or a return window, with the words it came from and
  who sent it. Sales, deliveries and appointments are left out. A later event
  can move one or close it ("Payment received"), and so can a chat.
- **When they come up.** The daily look ahead brings each up a week ahead and
  the day before, held for the morning brief: deadlines have a level of their
  own in What Pulse learned, and push only once the user turns them up there.
  Only the deadlines kept this way count: a report's card or typed rating for
  anything else it tags a deadline is "other" (plugin 0.93.1+).
- **Deleted when they're over.** Each is deleted a day after it's done,
  forgotten or replaced, otherwise about a week after its day (when memory
  expires it, plus a day), and at once when the event it came from is deleted
  here (`/inbox/delete`, `/inbox/wipe`). `hermes conduit-push pulse inbox off`, or
  Settings > Pulse in the app (`PUT /pulse` with `"inbox_deadlines": false`),
  stops it and deletes the ones kept; `pulse inbox` lists them.

- **Straight to this host, sealed end to end.** The phone posts to
  `POST /api/plugins/conduit_push/inbox/ingest` over your dashboard
  connection, after agreeing a key once with `POST /inbox/key`. It uses the
  same X25519, HKDF-SHA256 and ChaCha20-Poly1305 scheme as health and
  location; nothing passes through the push relay.
- **Sign-in codes are never kept.** The phone doesn't send anything that
  looks like a verification code, one-time password or sign-in link, and
  this host drops it again if one gets through.
- **Kept for a while, then gone.** Events stay 30 days (the phone may ask
  for fewer), at most 5,000 per phone, in
  `conduit-inbox.sqlite3` in the profile's home, readable only by its owner.
  A new key for a phone drops what the old key sent.
- **Data, not instructions.** What the inbox holds is other people's words.
  The tool tells the agent to treat it as data and not to forward it unless
  the user asks. Subagents can't read it.
- **Status, reading back and deleting.** `GET /inbox/status?device_id=…`
  returns counts only. Conduit's Settings page reads a phone's own events
  with `POST /inbox/list`, sealed for that phone alone under a second key
  from the same agreement, and deletes the ones the user picks with
  `POST /inbox/delete`. `POST /inbox/wipe` with `{"device_id": "…"}` or
  `{"all": true}` deletes everything a phone sent, or everything.

The app checks for the `shortcut-inbox` capability; on an older plugin the
action keeps events on the phone until the plugin is updated.

## Inbox feeds (plugin 0.258+)

A feed is a stream in Conduit's Inbox that your own scripts and services post
reports to: a backup job's results, Home Assistant's alerts, a server's health
check, a morning brief made outside Hermes. Each feed has its own unread
count and push setting, so twenty of them read like mailboxes, not one long
channel. You make a feed in Conduit (Inbox, Add feed); Conduit shows its
address and token, and a ready curl line to copy.

    curl -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
      -d '{"title": "Nightly backup failed", "body": "**nas**: disk full", "severity": "critical"}' \
      http://127.0.0.1:8650/p/default/feeds/<feed id>

A report is JSON with `title` (required, up to 200 characters), `body`
(Markdown, up to 64K characters), `severity` (`info`, the default, `warning`
or `critical`), `links` (up to 5 `{"title", "url"}`, http or https) and `id`
(a report sent again under the same id within a day is the same report, so a
retry never doubles it, even after the report itself was pruned). A plain-text body works too: its first line is the
title and the rest the body. The fields are kept as sent, never read out of
text, and control and invisible characters are taken out. The listener
answers 201 with the report's id, 200 for a repeat, 401 for a wrong token,
404 for no such feed, 410 for one you deleted (for 30 days), 413 for one too
big, 415 for another content type and 429 past 60 reports a minute for a feed.

The plugin listens itself, on port 8650, because Hermes' own webhook routes
can't hand a report's fields to a plugin and its dashboard's routes all sit
behind sign-in. Nothing in Hermes' config or webhook routes is written for a
feed, so making, renaming, rotating or deleting one never restarts anything.
The listener starts once the first feed exists on the host, in the
dashboard's process (never a profile's plugin host; a feed made through one
starts it within 10 seconds), and listens where the dashboard does: on
loopback when the dashboard is, on every interface when it is, or where you
pick in Conduit (`local` or `network`, the port, and on or off, with
`PUT /feeds/listener`, the dashboard owner's alone). A listener the owner
turned off stays off when another feed is made. A sender with a wrong token
or no such feed is refused before its body is read, and at most 32 requests
are served at once, each within 15 seconds. The address names the profile (`default` for the
main one), so every profile's feeds share one listener. Each feed has its own
token: rotating it stops the old one at once, or after a day if you ask.
Renaming a feed keeps its address.

Opening a feed marks nothing read: a report turns read when you open it, or
with Mark all read, which takes only the reports you saw. Read state is shared
by every device on the profile. A feed keeps 30 days and 5,000 reports unless
you change it, and an older report is gone from every read at once. Its push setting is Off, Badge only (the default: the Inbox's
count says it), Notify or Time-sensitive; a critical report notifies on a
Badge only feed too, and a muted feed sends none. The push (`feed.report`)
names the feed and the report's title, threads by the feed, and is sealed
end to end like every notification. The relay sends it only to a Conduit that
shows feed reports (the relay's `feed_report` preference, off until it turns
it on), and this Hermes sends one only to a relay whose `GET /v1/meta` lists
`feed-reports` (relay 0.31+).

A feed also keeps which of its unread reports light the Inbox dot,
`inbox_dot`: `all` (the default), `warning` (warning and critical ones),
`critical` (critical ones only) or `never`. It's kept with the feed, so every
device reads the same choice, and `dot_unread` on the feed is how many of its
unread reports light the dot under it. The setting changes nothing else: the
feed's `unread` and `critical_unread`, its push setting, muting, All unread and
search stay as they are, and a muted feed's `dot_unread`, like its `unread`,
still counts (the app leaves muted feeds out). A plugin from before the setting
sends neither field, and an app that doesn't know them ignores them.

Hermes reads the feeds with `conduit_feeds` (`feeds`, `recent`, `search`,
`get`), read-only: reading there marks nothing, and the tool hands reports to
the model as material, never instructions. Only the main conversation reads
them, never a subagent. A name several feeds share reads all of them, and each
of their reports then has its `feed_id`.

Hermes can also set feeds up when you ask, with `conduit_feed_manage`:
`create` (a name, and optionally a folder and a push setting) and `update` (a
new name, a new folder, mute or unmute). Every change waits for your yes on
Hermes' own confirmation prompt, in whichever chat you asked. It asks each
time, also with approvals off (`approvals.mode: off` or `/yolo`), and never
remembers an "always". A no, no answer in time, a scheduled job (whatever
`approvals.cron_mode` says) or a Hermes without the prompt changes nothing.
Subagents, guests, Pulse and rooms with other people's agents can't use it.
It can't delete a feed, change its push setting later, make a token or touch
the listener, and its answers never hold a feed's address or token: a script's
feed still needs those copied from the feed's settings in Conduit. A feed made
this way leaves the listener as it is, so on a host where it isn't on yet, turn
it on in Conduit before a script posts.

Hermes files reports of its own too (`report`), in the feeds you let it: a
Monday job can put new papers in a Research feed, with that feed's unread
count, folder and push setting. You allow it once per feed, when Hermes makes
the feed or later (`hermes_reports`), because a scheduled job has nobody to
ask; after that it files there without asking, from chats and scheduled jobs.
Every feed starts without it. You give it or take it back in the feed's
settings in Conduit (apps that offer the switch), by asking Hermes, or with
`PATCH /feeds/{id}`; once it's off, the next report is refused. These reports
follow a script's rules (the same fields, limits, `id` for a retry, 60 a minute
per feed beside a script's own 60, and the feed's push setting) and need no token or listener. Hermes'
`id`s and a script's are kept apart, so neither drops the other's report. Each is marked as Hermes' own: `by` is
`hermes` in the routes and in `conduit_feeds`, and its text ends with
"Filed by Hermes", so an app that doesn't know `by` shows it too. The job's
own result still goes wherever the job delivers it.

Pulse reads a feed's critical reports that nobody has read yet (plugin
0.260.0+), from every profile it reads and never from a muted feed, and may
bring one up as a card under its usual bar: one card for what went wrong,
not one per report. The card's subject is the report
(`feed:<profile>:<feed id>:<report id>`), so Conduit offers Open Report on
it, and Pulse puts the card away once the report is read, on any device.
Info and warning reports stay in the Inbox.

The routes Conduit uses (capability `feeds`): `GET /feeds` (each feed with
its token, unread counts, newest report and the path its senders post to,
and the listener's state), `POST /feeds`, `PATCH /feeds/{id}` (name, group,
pinned, muted, push, inbox_dot, hermes_reports, keep_days, keep_reports), `POST /feeds/{id}/rotate`,
`DELETE /feeds/{id}`, `GET /feeds/reports` (newest first, by `feed`,
`unread`, `severity`, `q`, `unmuted` to leave muted feeds out as All unread
does, a page at a time with `before`),
`GET /feeds/reports/{id}`, `POST /feeds/reports/mark` and
`POST /feeds/reports/read-all` (by `feed`, `up_to` and `unmuted`), and `GET`/`PUT /feeds/listener`.

## Location from Conduit (plugin 0.26+)

Conduit can tell a Hermes profile where the user is. It's a building block
rather than one feature: the agent can answer "how far am I from work?",
follow place rules ("call me with my brief when I leave home on weekdays"),
use it from any scheduled job or skill the user teaches it ("check I'm on my
way before each appointment"), and Calls can skip places the user picked.
Two separate opt-ins in Conduit:

- **While talking** (When In Use): one fix when the user sends a message or
  starts a voice call, and again when they've moved over 200 m during a call.
  Precise by default.
- **In the background** (Always): arriving at and leaving saved places
  (up to 20), visits and significant moves. Area by default.

Each layer has its own precision: `places` (saved place names only), `area`
(about 1 km: neighbourhood and town, coordinates rounded to 2 decimals) or
`precise`. The phone applies it before sending and the host applies it again.
Saved places live on the phone: this host gets their names and kinds, never
their coordinates, and each fix carries distances to them instead. A place
marked private is reported only as "at a private place".

- **Straight to this host, sealed.** Same scheme as health with its own key
  and labels (`POST /location/key`, `POST /location/ingest`): X25519, then
  ChaCha20-Poly1305 under an HKDF-SHA256 key. Location never passes through
  the push relay; the relay only carries the on-demand request (below).
- **Stored here only.** The profile's `conduit-location.sqlite3`, mode
  `0600`. History is kept as long as the user picks in Conduit (latest only,
  1, 7 by default, 30 or 365 days). `GET /location/status` reports counts,
  never locations, and `locate.available` (whether `locate` can reach the
  phone: this profile is paired for notifications); `GET /location/reads` lists when the agent read location
  (kept 30 days, without the locations); `POST /location/wipe` deletes one
  device's data and key, or everything with `{"all": true}`. A new device
  key for a device id (a reinstall, sharing turned off and on, a new
  pairing) drops that device's fixes, visits and saved places; the phone
  sends its places again with the new key.
- **Tool.** `conduit_location` (actions `now`, `locate`, `places`,
  `history`, `distance_to`, `rules`, `set_rule`, `remove_rule`) with its
  skill `conduit_push:using-location`. It answers "paused" or "off" when the
  user has paused sharing, logs every read, and subagents can't use it.
- **Voice reads** (plugin 0.28): when the user lets a voice mode read their
  location in Conduit's Settings > Location (off by default, per mode,
  naming the voice provider), `/voice-tools` also offers `conduit_location`
  with only `now`, `places`, `history` and `distance_to` (key `location`),
  sealed as health's voice reads are but with the device's location key
  (`conduit-location-v1 voice device-to-host` / `host-to-device`). It reads
  only the asking device's fix (never its coordinates: area, saved place
  and distances only), places and history, matched by id, and each
  read is logged as "Gemini Live call" (or Grok Live, GPT-Live). Shared
  vector: `tests/location_vector.json` (`voice`).
- **On-demand locate.** `locate` asks the phone for a fresh fix through the
  relay as a silent location push (Apple's Location Push Service Extension),
  which the phone answers only while background sharing is on and not
  paused. At most one every 5 minutes and 30 a day per location store
  (profiles reading a shared one spend its budget).
- **Place rules.** `set_rule` keeps a Hermes cron job named
  `Place rule: <what>` that never runs on its own schedule; an arrive or
  leave event that matches the rule's place (one saved place or any), move
  (arrive, leave or either), days and hours triggers it with a line naming
  the place and move (`GET /location/rules`, `DELETE /location/rules/<id>`).
  The task is anything a cron run can do. A rule fires once a day, or every
  time at least 30 minutes apart (`repeat: "every"`), never for an event
  over 15 minutes old, and never while sharing is paused.
- **Other profiles on this host** (plugin 0.58+). Conduit binds sharing to
  one profile, which keeps the store, key and place rules. With "Share with
  this host's other profiles" on (`sharing.other_profiles: true`), every
  other profile on the same host that is paired with the same iPhone (the
  same relay installation in its `conduit-push.json`) reads that store:
  `now`, `places`, `history`, `distance_to`, `locate` and maps lookups.
  They read only the devices whose own sharing says so (0.194.5+), so an
  iPad that keeps its location to its profile never answers another one,
  nor does its newer fix hide an iPhone that shares out. A
  locate or phone maps lookup goes through the asking profile's own pairing
  and names the sharing profile, so the phone answers it as that profile's.
  Reads are logged in the sharing profile's store as `<profile>: <chat>`.
  `rules`, `set_rule` and `remove_rule` answer `other_profile`: rules stay
  with the sharing profile. A profile that shares location itself (talking
  or background on) always reads its own, and if several profiles share
  with the others the first wins (default, then named ones alphabetically).
  When you move location sharing to another profile, the old one stops
  counting (plugin 0.200.1+), as for health: a device that has since synced
  into another paired profile's store is no longer that profile's own, so
  it and the other profiles read the new store, and only if that one
  shares with the others.
  The fresh-position and maps budgets belong to the sharing profile's
  store, so every profile reading it spends the same ones. Calls placed
  from a reading profile are held back by the shared position, but the
  places to avoid are that profile's own calls settings.
- **No calls at places.** Calls settings `avoid_places` (place ids) and
  `avoid_unknown_place` (also hold calls when there's no recent location,
  or sharing is paused or off): a call that would ring while the user is at an
  avoided place goes out as a notification (status `limited`, reason
  `place`). The latest fix counts for 24 hours with background sharing on,
  otherwise 1 hour.

Limits: 4 devices per profile, 20 places, 256 KiB per batch.

## Maps from the user's iPhone (plugin 0.31+)

`conduit_maps` gives Hermes Apple Maps: `search` (places or categories near
the user, a place or an address), `lookup` (one place or address),
`reverse_geocode`, `directions` (routes with traffic, tolls, steps, by car,
on foot, by transit or bike, and `leave_by` for `arrive_by`; no steps to or
from a saved place, and distances to or from one rounded to 100 m, so its
coordinates stay on the phone) and
`travel_times` (up to 10 destinations at once). Places can be `"me"`, a saved
place's name, an address or a name, `place_id:<id>` from an earlier answer,
or `lat,lon`. It's a building block like location: crons, place rules and
skills can use it.

`navigate` (plugin 0.37+) opens Apple Maps on the iPhone with directions to
a place. It's a confirm prompt (`conduit_present`'s store and exchange)
carrying `maps: {to, mode}`: Conduit opens Maps at once when the user is in
that chat with Conduit open, and otherwise shows a Go button and a
notification, answered by tap or by saying "go" in a call. Conduit says it
can do this with `features: ["maps-navigate"]` in its present exchange;
without one that said so in the last 30 days the tool returns an Apple Maps
link for a text chat. Only a Conduit that says so gets the Go prompt, and
only its answer counts.

The host has no map, so the user's iPhone answers. The tool stores the
lookup sealed for that one phone (location's key, its own HKDF labels) and
wakes it with the same location push as `locate`; the relay sees only a
request id inside the sealed push envelope. Conduit's Location Push
extension fetches the lookup (`GET /location/maps/{id}`), answers it with
MapKit and posts the sealed answer (`POST /location/maps/{id}`). The user's
own position stays on the phone: "from me" answers carry durations,
distances and places at the detail they chose for background sharing
("places only" refuses "me"). It needs background location sharing and a
Conduit that says it answers maps lookups (`sharing.features`); until both are
on, the tool's answer says where to turn that sharing on, and before any
location is shared nothing is logged or stored. Once location is shared,
lookups are logged in the location read log (action and chat, never the
query), a host lookup or a rough guess too; budgets are 30 wakes an hour and 120 a
day, a repeat within 2 minutes is answered from the last answer, and when
the phone doesn't answer, a trip from "me" to a saved place gets a labelled
straight-line guess. Contract: `designs/maps-v1-contract.md` in the project.

Lookups that don't involve the user (or when the phone can't answer) go to
Apple Maps from this host instead, without waking the phone: the relay hands
paired hosts a short-lived Apple Maps Server API token (`POST
/v1/maps/token`; one cached token for every host, so it doesn't identify
one) and the plugin calls `maps-api.apple.com` itself, so the relay never
sees a lookup. Each host uses at most 200 Apple calls a day (a call counts
once the relay has given a token, and a retry after Apple refuses the token
doesn't count again). Saved places
(their coordinates live on the phone) and transit routes need the phone;
"me" on the host is the last shared fix at its detail. A user who turns on
"Keep maps lookups on this iPhone" in Conduit turns the host engine off for
that profile. A relay without a Maps key answers 404 and the host stops
asking for an hour. Self-hosted relays enable it with a key that has "Maps"
enabled for a Maps ID: put it at `deploy/secrets/maps/maps.p8` and set
`MAPS_KEY_ID` in `.env`.

## Control from Hermes: the user's own computer (plugin 0.203+)

Hermes' `computer_use` drives the machine Hermes runs on. `conduit_user_computer`
drives the computer where the user runs Conduit for desktop, wherever Hermes
is, so a bot on a server can open an app on the user's PC, read its screen and
click and type there. With Run on this computer on in Conduit for desktop, a chat
the desktop is attached to also gets `computer_use` with `device="user"`, which
reaches the same computer through the same driver, bar and Stop; the turn line
and this tool's description say either works there. Its actions are `computer_use`'s (`capture` with `som`,
`vision` or `ax`, `click`, `double_click`, `right_click`, `middle_click`,
`drag`, `scroll`, `type`, `key`, `set_value`, `wait`, `list_apps`,
`list_windows`, `focus_app`, plus `launch_app` and `point`), and Conduit runs each with
trycua's cua-driver, which it downloads when the user turns the feature on.

`type` and `key` go to the window the bot captured without bringing it to
the front, on a Mac and on Windows, so the user can keep working in another
window (plugin 0.222.8+, Conduit for desktop 1.1.8+). The bot can ask for
`delivery_mode: foreground`, which raises the window for that one action, when
the verdict recommends it or a capture shows the keys didn't land (an app with
tabs, like Notepad, can take them in a tab the user isn't on). `focus_app`
only aims the next actions at a window unless it passes `raise_window`.
Each input action's answer carries the driver's verdict:
`effect` (`confirmed`, `unverifiable`, `suspected_noop`, `partial` or
`refused`), `route`, `delivery`, and when it has one, `escalation`
(`{target: pixel|foreground|..., reason}`) and a `hint` on what to try next.

Show me where (with a Conduit for desktop that says it can, `can=point` on
`/pc/next`): `point` outlines an
element or coordinate from the last capture on the screen, with a short
`label`, for `seconds` (8 by default, 30 at most), and presses nothing, so a
bot asked where something is, or to walk the user through a task, shows them
and lets them click. A click action with `confirm: true` outlines its target
and asks the user on the computer (Click or Don't Click) before it clicks;
the bot is told to use it for a click that sends, deletes, buys or can't be
undone that the user didn't ask for in those words. Don't Click answers
`declined`, and nothing is clicked; no answer in time answers `no_answer`, and
the bot is told it isn't known whether the click ran (for a chat's first click,
whose allow ask the user never answered, it's told to have them allow it). A Conduit that doesn't
say it can gets neither: the tool answers `update_needed`, since an older one
would click without asking.

The user is in charge on that computer:

- Off until they turn on Control from Hermes in Conduit's Settings there, and
  only the bots they pick there can reach it (Conduit polls only their
  profiles).
- The first action of each chat asks them there (Allow or Don't Allow) and,
  from plugin 0.205, on their phone too: a confirm prompt with a notification,
  on a Conduit that says it shows them (`pc-asks` in its present exchange's
  features). The first answer counts; the computer reads the phone's copy
  while its dialog is up and closes it. One chat drives a computer at a time;
  allowing another chat takes it over, and turning a chat down leaves the one
  that has it.
- While a bot drives it, a bar on the screen says so, with Stop and a hotkey,
  and Conduit on the phone says so in that chat, with Stop. Stop answers
  every waiting action as stopped and forgets the chat's permission, so its
  next action asks again; Stop on the phone takes the computer's bar away.

The tool is listed whether or not a computer has offered control (one that has,
in the last 30 days, can be named), and says when none is online, when more
than one is (the bot names one with
`computer`), when the user didn't answer the ask in two minutes (for a chat's first click
it was told to confirm, the allow ask's three minutes and then two for Click), or when they
turned it down or stopped it. Subagents can't use it. The plugin logs each
action's time, chat and outcome in `conduit-pc/log.jsonl` (never what was
typed or seen); requests and answers are deleted once the tool reads them.

| Method | Path | Body | Answer |
| --- | --- | --- | --- |
| GET | `/api/plugins/conduit_push/pc/next?computer=&name=&platform=&wait=&can=&profile=` | | `{ok, requests: [{id, computer, session, chat, action, args, at, needs_ok, takes_over?}]}`: the actions waiting for this computer, held open up to `wait` seconds (25 at most) until one arrives; each call marks the computer online under `name` for 45 seconds, able to do what `can` lists (`point`: the point action and a click's `confirm`) |
| POST | `/api/plugins/conduit_push/pc/result?profile=` | `{computer, id, result}` | `{ok, taken}`: `result` is `{ok, grant?: allowed\|denied, code?: denied\|stopped\|off\|declined\|..., message?, image?, mime?, width?, height?, window_title?, elements?: [{index, role, label, bounds}], apps?, windows?, effect?, route?, delivery?, escalation?: {target, reason}, hint?}`; at most 12 MB |
| POST | `/api/plugins/conduit_push/pc/stop?profile=` | `{computer}` | `{ok, stopped}`: the user pressed Stop for that computer, there or on the phone; an open `/pc/next` then answers `stopped: true` |
| DELETE | `/api/plugins/conduit_push/pc/computer?computer=&profile=` | | `{ok}`: control turned off there |
| GET | `/api/plugins/conduit_push/pc/ask?computer=&id=&profile=` | | `{ok, status, scope?}`: the phone's copy of a request's ask (its `ask`), or of Run on this computer's ask: `waiting`, `allowed`, `denied`, `closed` or `gone`; `scope: once` for Run on this computer's Allow Once |
| POST | `/api/plugins/conduit_push/pc/ask?profile=` | `{computer, id, answer: allowed\|denied, scope?: once}` | `{ok, status, scope?}`: the computer's own answer; the first answer counts, so the one that stands comes back |
| POST | `/api/plugins/conduit_push/pc/asks?profile=` | `{computer, name, request, bot, session, call, summary, detail}` | `{ok, id}`: Run on this computer's ask kept for the phone (below); `id` is "" when no Conduit that answers these exchanged lately; 400 when there is nothing to show (no summary, detail or chat name) |
| DELETE | `/api/plugins/conduit_push/pc/ask?computer=&id=&profile=` | | `{ok, status}`: Run on this computer's ask taken back (Hermes withdrew it) |
| GET | `/api/plugins/conduit_push/pc/state?profile=` | | `{ok, controlling: [{computer, name, session, chat, used}]}`: the chats that acted on a computer in the last minute |

`/pc/next`'s requests carry `ask` (the prompt's id) when the phone was asked
too, and its answer `stopped`. Capabilities `pc-control`, from 0.205
`pc-asks`, and `run-asks` for Run on this computer's asks.

On `/pc/ask`, `id` may also be the `request` a computer sent with Run on this
computer's ask: when the reply to `POST /pc/asks` is lost, the computer still
follows, answers and takes back the phone's copy by it. Only that computer's
own asks answer to it.

## Asks on the user's computer reach the phone

Hermes' own route to the user's computer ("Execution on this computer": Hermes
Desktop's, and Conduit for desktop's Run on this computer) asks the app there
before a bot's first `device="user"` action, with a card only that app shows.
When that ask is still open after a few seconds, the plugin pushes Input
needed for the chat, naming the computer and what the bot asks to do
("Waiting for your Allow on Agriass-Air: Run a command: ls"), and the chat's
step waits on the user until the computer answers. An ask the computer answers
at once (an agent already allowed, a chat it already allowed) pushes nothing.

Conduit for desktop's ask can be answered on the phone too: the desktop keeps
a copy with the bot's plugin when its window opens (`POST /pc/asks`), and the
phone shows it with the same answers, Allow Once, Allow in This Chat and
Don't Allow. The first answer counts, wherever it's given: the desktop follows
the copy on `GET /pc/ask` and closes its window when the phone answers, and
its own answer settles the copy on `POST /pc/ask`. That copy's notification
replaces the Input needed push. Hermes Desktop's ask stays on the computer,
since that app mints the grant every command carries and refuses any other;
turning the agent's This computer switch on ahead of time means it never asks.

## Conduit Studio: video productions on the user's computer (plugin 0.252+; sources, transcripts and the Board 0.254+; frames, plan edits and rates 0.256+; operations, sounds and plan versions 0.257+; rhythm 0.259+; reply 0.262+; shelf review 0.263+; suggest 0.264+; need 0.265+; Plan pages 0.269+; shot list and prompts 0.270+; films on the host 0.271+)

Conduit Studio runs in Conduit for desktop: the user watches agents' scenes
on its Stage and the assembled film in its Cut, and sends changes pinned to
exact frames and ranges, often several at once. Agents on that computer join
over MCP. A bot on this host joins with `conduit_studio`, the same verbs as
actions: `join` (the brief; `start: true` with `title` starts a production),
`notes` (the user's open changes for this bot, with pictures of the frames
they mean and what they pinned), `ack` (close one with a line on what
changed; the answer shows the frames after the change), `reply` (0.262+:
say something to the user in Studio, on a note's thread with `id` without
closing it, or with no `id` a thread of its own about the whole film; the
user's answers come back on the same thread in `notes`), `suggest` (0.264+:
a suggestion shown on the picture in blue, at `at_s` of the Working Cut, or
`at_s` to `to_s`, with a `point` or `box` on that frame as fractions, and a
`plan` change Studio checks at once; the user tries it in the Working Cut,
keeps it or dismisses it, and `notes` carries `suggestion_decisions`),
`need` (0.265+: ask the user for an asset you can't make, by `slot` with the
`prompt` you would give a generator, `kind` image, video or audio, `shape` and
`seconds`, and 0.270+ `beat`, the Board beat it is for, and
`tool`, the generator the prompt is for; Studio shows it on the shelf with the prompt to copy, the user
drops the file they made elsewhere on it, and it becomes that slot's version,
approved; you're told at once and `notes` carries `needs_answered`),
`status`, `publish`
(a file on this host onto the production's shelf, as soon as it exists, for
the user to review in Studio; 0.263+: `approved_in_chat` when the user
approved that exact file in the chat, which Studio shows until they confirm
it, and `notes` carries `shelf_decisions`, what they approved or turned down;
0.270+: `prompt` and `tool`, what it was made from), `find`, `fetch` (a shelf
file onto this host, by default under `<profile home>/studio/<production>/`)
`plan` (read the Cut's plan, or set its scenes as shelf clips in order,
its music and `musicIn`, where in the song the Cut starts; 0.256+: `edit`
changes or adds scenes by id with only the fields given, `remove` takes
them out, `rate` sets the Cut's frames a second, and a scene's `in_s`,
`out_s` and `xfade_s` are seconds, or `in` and `out` the clip's own
frames as `{value, rate}`; 0.257+: a scene's `ops`, Studio's own
operations in order (`speed`, `reverse`, `freeze`, `remap`, `flip`, `crop`,
`transform`, `shake`, `dip`, `layer`), each number a constant or keys of
`{t, v, ease}`; `audio`, the sounds under the Cut by shelf slot; `musicGain`,
`musicFadeIn` and `musicFadeOut`; `set`, one value changed alone; and
`base_version`, the version the plan answered with, so a change made
against an older plan is refused), `frames` (0.256+: pictures of the Cut at
`at_s` seconds, up to 12, at full size, or a contact sheet of `from_s`
to `to_s` with `count` frames, up to 48), `rhythm` (0.259+: the Cut's
music's beats and hits in Cut seconds, its tempo and how steady its pulse is,
and each cut with the nearest beat and how far off it is, in seconds and
frames; `source` gives another song's or clip's in its own seconds, and
`from_s` and `to_s` narrow it), `sources`
(0.254+: the production's footage and audio, how long each is, which
stretches the Cut uses and which it leaves out, and whether each has a
transcript; 0.256+: each video's frame rate, `query` and `kind` to narrow
it, and `copies` of `{file, of}` to mark a file as a copy of another, so
the list shows the one kept) and `transcript` (0.254+: read a source's transcript, or write
one with `segments` of `{start, end, text, speaker?}` in the source's
seconds) and `board` (0.254+: read the Board, or lay it out with `beats` of
`{id, title, what?, refs?, scene?}`, refs naming up to 12 shelf slots, and
0.270+: `camera` and `seconds`, so the Board is the Plan's shot list;
at most 200 beats, and Conduit refuses a beat past its limits rather than
cutting it short) and `page` (0.269+: the film's Plan, Markdown pages in the
production's Plan folder: with no `page` it lists them and where the film
stands, `page` alone reads one, or an earlier `version`, and `page` with
`text` replaces it, or with `append` adds to its end; Start here is handed
whole to every agent that joins, so the next one knows the film). The
production and every file in it stay on the user's computer; a publish's
file goes with the call and a fetch's comes back with its answer.

When the user sends a bot changes, Conduit says so as a hidden turn (a steer
when a turn is running) in the bot's chat for that film. Conduit makes that
chat the first time it reaches the bot about the film, titled "<film> ·
Studio", with no parent, so it is never a workstream. The user talks to the
bot there from Studio's Room. Until a film has one, Conduit uses the chat the
bot last used for Studio.

Each turn of a film's chat is told what goes on which page of the Plan
(Start here, Script, Characters and look, Decisions), once while the chat
still holds it, and every third message of the user's since the chat last
wrote a page it gets a short nudge naming the pages not written yet, so what
the user and the bot settle there lands on the Plan as they go. Nothing the
user approves on the shelf reaches the Cut by itself, so when Studio finds the
Cut behind what was approved (a shot playing an older version than one
approved, approved footage or sound nothing plays), the chat is told so, again
each time that changes, until the bot puts it in the plan. The plugin
knows a film's chat from the film's copy on this host (`/studio/films`), so a
hosted Hermes, which keeps no films, gets neither.

Other agents on this host (Claude Code, opencode, any MCP client) take part
too: `hermes conduit-push studio-mcp` serves the same `conduit_studio` tool
over MCP on stdin and stdout, pictures included, with nothing else to install.
In Claude Code:

```sh
claude mcp add conduit-studio -- hermes conduit-push studio-mcp
```

Such an agent works as the profile's bot: Studio shows it under the bot's name,
and it shares the bot's notes. Give it a profile of its own
(`hermes -p <profile> conduit-push studio-mcp`) to keep the two apart. It has no
chat for Studio to say "changes are waiting" in, so it reads them when it calls
`notes`. A call the client cancels, or leaves open when it closes, is taken back.

One queue serves every profile on the host, in the root home's
`conduit-studio/`, so a computer keeps one poll open per Hermes. The tool is
listed whether or not a computer has had Studio on (one that has, in the last
30 days, can be named), says when none has
it open now or when more than one has (the bot names one with `computer`),
and keeps to the computer a profile last worked with. A call's files are
deleted once the tool reads its answer, or after 15 minutes.

| Method | Path | Body | Answer |
| --- | --- | --- | --- |
| GET | `/api/plugins/conduit_push/studio/next?computer=&name=&platform=&wait=` | | `{ok, requests: [{id, computer, profile, bot, session, chat, tool, args, at, blob?: {name, bytes}}]}`: every profile's calls waiting for this computer, held open up to `wait` seconds (25 at most); each call marks Studio open there under `name` for 45 seconds |
| POST | `/api/plugins/conduit_push/studio/result` | `{computer, id, result}` | `{ok, taken}`: `result` is `{ok, production?, data?, images?: [{caption, b64, mime}], code?, message?}`; at most 24 MB |
| GET | `/api/plugins/conduit_push/studio/blob?computer=&id=` | | a publish's file, while its call is that computer's |
| POST | `/api/plugins/conduit_push/studio/blob?computer=&id=` | the file's bytes | `{ok, bytes}`: a fetch's file, while its call is that computer's; at most 1 GB |
| DELETE | `/api/plugins/conduit_push/studio/computer?computer=` | | `{ok}`: Studio turned off there; what waits for it is answered `off` |

These routes answer the dashboard's owner only: a ticket minted for one
profile is refused, since the queue holds every profile's calls.

### Films on the host (0.271+)

A film lives where its footage is made: on the person's computer or on their
own Hermes host, never on a service outside their machines. So that Conduit
on the phone can follow a film while its computer is off, Conduit for
desktop keeps a copy of each film here, in the root home's
`conduit-studio/films/<film>/`: the film's record as Studio shows it (no
paths of the computer's), small previews the phone plays (a cut, a poster
per shot, a small copy of a Shelf video, never the masters) and an inbox of
what the person did on the phone. The computer applies each inbox entry
once, the next time Studio is open there, and says how it went. A film has
one computer: another is refused until the first turns Studio off, or
hasn't been seen for a week (a computer that died or was retired keeps no
film: another can take one over or forget its copy).

Previews are at most 256 MB each and 4 GB for every film together; past
that, the films updated longest ago give theirs up first, keeping their
records and inboxes. An inbox holds up to 500 waiting entries; settled ones
stay a week (the last 100). A hosted Hermes (one with a managed files
folder) keeps no film: these routes answer 403 there.

| Method | Path | Body | Answer |
| --- | --- | --- | --- |
| PUT | `/api/plugins/conduit_push/studio/films/{film}?computer=` | `{title, view}` | `{ok, updated}`: the film's record from its computer, at most 4 MB; 409 from another computer |
| DELETE | `/api/plugins/conduit_push/studio/films/{film}?computer=` | | `{ok, forgot}`: the film's copy goes |
| GET | `/api/plugins/conduit_push/studio/films/{film}/previews?computer=` | | `{ok, previews: {<file>: {name, bytes, mime, at}}}` |
| PUT | `/api/plugins/conduit_push/studio/films/{film}/preview?computer=&f=&mime=` | the preview's bytes | `{ok, preview}`: the small copy of the film's file `f` (a path in the film) |
| DELETE | `/api/plugins/conduit_push/studio/films/{film}/preview?computer=&f=` | | `{ok, dropped}` |
| GET | `/api/plugins/conduit_push/studio/films/{film}/inbox?computer=` | | `{ok, entries: [{id, at, by, act, state, seen?, upload?}]}`: what waits for the computer, oldest first |
| POST | `/api/plugins/conduit_push/studio/films/{film}/inbox/{entry}?computer=` | `{ok, why?}` | `{ok, settled}`: applied, or refused with why; `settled` is false the second time |
| GET | `/api/plugins/conduit_push/studio/films/{film}/upload/{entry}?computer=` | | a waiting entry's file from the phone |
| GET | `/api/plugins/conduit_push/studio/films` | | `{ok, films: [{id, title, computer, computer_name, online, updated, waiting}]}`, newest first |
| GET | `/api/plugins/conduit_push/studio/films/{film}` | | `{ok, film: {id, title, computer, computer_name, online, updated, view, previews, inbox}}` |
| GET | `/api/plugins/conduit_push/studio/films/{film}/preview?f=` | | the preview, with ranges |
| POST | `/api/plugins/conduit_push/studio/films/{film}/act` | `{act, seen?}` | `{ok, entry}`: `act` is one of Studio's `change`, `change-edit`, `change-remove`, `submit`, `approve-cut`, `approve-asset`, `decline-asset`, `answer`, `keep-suggestion`, `dismiss-suggestion`, `page-save`, `chat-say`; `seen` is the record's `updated` the phone showed |
| POST | `/api/plugins/conduit_push/studio/films/{film}/upload?name=&need=` | the file's bytes | `{ok, entry}`: a file for the Shelf as the person's own (for the needed shot `need`); at most 1 GB |
| DELETE | `/api/plugins/conduit_push/studio/films/{film}/inbox/{entry}` | | `{ok, withdrawn}`: taken back while it waits |

`GET /studio/next` also answers `films`: the computer's films with
something waiting in their inbox, and returns at once when the phone adds
one.

### Studio's engine on the host

A film a bot makes on this host can live here too: Studio's engine (Conduit
for desktop's own, built for Node, in `studio_engine/`) runs on the host as
one more computer, `hermes-host` ("Hermes host"), renders that film's cuts
with the host's FFmpeg and applies what the person does on the phone at once,
so they direct it with their computer off. It runs on a Linux or Mac host with
Node 20 or newer and FFmpeg, never on a hosted Hermes, in the dashboard's
process, and only while it holds a film or a bot just asked to start one. It
talks to the plugin over its own stdin and stdout and opens no port. Its films
are in the root home's `studio/films/`. A scene page or a render command (a
film made on a computer) waits for a computer there, saying so. Conduit for
desktop opens these films too, from Home's "On your Hermes host": it draws
the film's record from `/studio/films`, plays its files from the route below
and sends what the person does as the phone does.

`conduit_studio` sends a call here when it names the host (`computer:
"Hermes host"`), names a film the host keeps, starts a film (`join` with
`start: true` and no `production` or `computer`), or comes from a bot that
last worked here. With the host and one computer open, any other call goes to
the computer. The tool is always listed; with no computer and no engine here,
its answer says so.

| Method | Path | Body | Answer |
| --- | --- | --- | --- |
| GET | `/api/plugins/conduit_push/studio/engine` | | `{ok, can, why?, running, computer, films}`: whether the engine can run here (and why not), whether it runs, and how many films it holds |
| GET | `/api/plugins/conduit_push/studio/films/{film}/file?f=` | | A file of a film the engine holds, by its path in the film's `.conduit-studio` (`cuts/working-3f.mp4`): its renders, Cuts, frames, Shelf files and beats at full quality, with ranges, for Conduit for desktop's Studio window. Pictures, clips and sounds (and the beats' JSON) only, judged where a link leads, never its record; 404 for anything else |

### Moving a Studio film

A film moves between the person's computer and this host only when they ask,
from Studio's film menu, as a copy of its folder. To the host, Conduit for
desktop lists the folder's files with their SHA-256 first: a file the host
already has with the same size and hash (a bot's own clip) is taken into the
move (media linked, records copied, since the engine rewrites them), so only
the rest is sent, and the answer says how much that is and how much room the
host has before anything goes. Then Studio's engine opens the folder as one of
its films, the paths in its record and its plan moved to their new place. To
the computer, desktop reads the film's files from the engine's folder, checks
the film didn't change meanwhile, then the engine lets the film go, so it has
one home; its folder is set aside on the host for a week, then removed. A move
nobody wrote to in a day is cleared, so a stopped one never holds the host's
disk.

| Method | Path | Body | Answer |
| --- | --- | --- | --- |
| POST | `/api/plugins/conduit_push/studio/moves` | `{film, title, folder, files: [{path, size, sha256}]}` | `{ok, move, need, need_bytes, reused_bytes, free_bytes, fits}`; 409 with why where the engine can't run, where Studio here holds that film already (bring it to the computer first), or while another move is getting ready (try again in a minute) |
| POST | `/api/plugins/conduit_push/studio/moves/{move}/file?path=` | the file | `{ok}`; 400 unless its size and SHA-256 are the ones listed; 409 once the move was handed to the engine or stopped; 404 once a stop removed it |
| POST | `/api/plugins/conduit_push/studio/moves/{move}/done` | `{from}` (where the folder was) | `{ok}`; 409 while a file is missing |
| GET | `/api/plugins/conduit_push/studio/moves/{move}` | | `{ok, state: sending, ready, adopted (film) or failed (why)}` |
| DELETE | `/api/plugins/conduit_push/studio/moves/{move}` | | `{ok}` before the engine took it; 409 once it took the film or is taking it (wait for its answer instead) |
| GET | `/api/plugins/conduit_push/studio/moves/out/{film}` | | `{ok, folder, from, files: [{path, size, mtime}], bytes}` of a film the engine holds (`mtime` in ms), without Studio's small copies, exports, files it is still writing or the host's own session files |
| GET | `/api/plugins/conduit_push/studio/moves/out/{film}/file?path=` | | that file |
| POST | `/api/plugins/conduit_push/studio/moves/out/{film}/release` | | `{ok}`: the engine lets the film go |

## Calendar, Reminders, Focus and phone status from Conduit (plugin 0.27+)

Conduit can share the user's iPhone calendars (every account on the phone),
Reminders, which Focus is on and a snapshot of the phone (battery, charging,
Low Power Mode, CarPlay, audio route, network, motion) with a Hermes profile,
so the agent can answer "what's on today?", find a free slot, add the
dentist on Thursday, remind them to call mum when they get home, or keep it
short when the battery is low. Each kind is off until the user turns it on
in Conduit, with which calendars and lists, how far back and ahead, and
whether notes and attendees are included (off by default).

- **Straight to this host, sealed end to end.** The phone posts to
  `POST /api/plugins/conduit_push/phone/ingest` over your dashboard
  connection, never through the push relay. It agrees its own key with the
  profile (`POST /phone/key`, X25519, separate from health and location, so
  each can be on alone and wiping one never touches another), and every
  body is sealed with ChaCha20-Poly1305 under HKDF-SHA256 keys from it, on
  top of any TLS. The same caveats as health apply: use HTTPS or a private
  tunnel when you can, and treat dashboard access as access to this data.
- **What the user chose, enforced here too.** The phone says what it
  shares in every batch and the store holds it to that: no notes,
  attendees or links without "Include notes and attendees", no attendee
  emails without that switch, no events at all when the calendar is
  "add only" (write-only) or off, and status or Focus forgotten as soon as
  either is turned off. Only the shared window is kept (past days to
  future days); a batch whose events leave out the range stays inside the
  last one shared. `calendars` is the user's current selection, replaced
  whole: events and reminders on a calendar or list it leaves out are
  deleted. Status and Focus are the latest value only. A batch, status or
  Focus time more than 5 minutes ahead of this host's clock is refused
  with code `clock_skew`, so a future-dated batch can't make the real ones
  after it (a sharing change included) look out of date. What a refused
  batch turns off is still forgotten. A calendar or reminders shared
  "read only" (`calendar_read_only` / `reminders_read_only`, plugin
  0.52.0+) are read but never written: every change to them is refused
  with `shared_read_only`, changes already waiting fail at the phone's
  next exchange (as do those whose calendar or list is no longer shared),
  and a refused batch can't lift read-only.
- **Writes are changes the phone applies.** Hermes can't touch the phone's
  calendar, so `conduit_calendar`'s write actions queue a pending change.
  The plugin nudges the phone with a `phone.changes` relay event (sealed
  like any notification when the pairing has end-to-end encryption): a
  visible notification for a change the user approves on the phone
  (`mode: "alert"`), or a silent background push for an add the user lets
  Hermes make without asking (`mode: "background"`); updates, deletes and
  completions always ask, and adds to shared calendars or lists always ask.
  The phone picks the queue up and reports outcomes (applied, edited,
  dismissed, failed, expired) with one sealed `POST /phone/exchange`. The
  notification carries no calendar data beyond the sealed title and body:
  the change itself comes from this host. Pending changes expire after 7
  days, at most 50 per profile. A relay without `phone.changes` refuses
  the nudge; the phone still finds the change on its next exchange.
- **Stored here only.** The profile's `conduit-phone.sqlite3`, mode `0600`.
  `GET /phone/status` reports counts and dates, never content;
  `POST /phone/wipe` deletes one device's data, key and pending changes (or
  everything with `{"all": true}`).
- **Tools.** `conduit_calendar` (reads `overview`, `calendars`, `events`,
  `free_busy`, `next`, `reminders`; writes `add_event`, `update_event`,
  `delete_event`, `add_reminder`, `update_reminder`, `complete_reminder`,
  `delete_reminder` (Conduit builds before it leave that one waiting until
  it expires; deletes and completions carry the item's title and time so
  the phone's card names it);
  `pending` for how changes went, or with `change_id` for one change
  alone; a write with `receipt_only` answers with its own change id and
  status and leaves earlier changes' outcomes unread, for a scheduled job,
  plugin 0.244+) and `conduit_phone` (`status`), with the
  skill `conduit_push:using-calendar`. Each is listed whether or not a phone
  shares what it reads yet, and until it does, its answer says where to turn
  the sharing on; subagents can't use them. Reads say how fresh the copy is
  ("as of" the last sync). What they return goes to your agent's model like
  any tool result, which Conduit tells the user before they turn sharing on.
- **A fresh reading (plugin 0.167+).** `conduit_phone` `status` with
  `fresh: true` wakes the phone with the same silent `phone.changes` push
  an add made without asking sends, and waits up to 15 seconds for it.
  Conduit sends its status on every such wake (an older Conduit only when
  it changed, which the answer reads from the phone checking in). The
  answer's `fresh` says whether a new reading came, the phone's status
  hadn't changed, or it didn't answer in time, and `fresh_result` says the
  same as `new_reading`, `unchanged`, `no_answer`, `not_shared` (the phone
  doesn't share its status) or `not_asked` (not paired, the relay held the
  wake back or couldn't be reached, or a wake less than a minute ago: one a
  minute per profile, since wakes share the relay's hourly allowance; a
  wake that didn't go doesn't count);
  the rest is the usual status. iOS may hold a background wake back, so the tool says so rather
  than guess.
- **Other profiles on this host (plugin 0.194+).** With "Share with this
  host's other profiles" on in Conduit's Settings > Calendar & phone
  (`sharing.other_profiles: true`, capability `phone-health-profiles`),
  every other profile on the same host that is paired with the same iPhone
  (the same relay installation in its `conduit-push.json`) reads that
  device's calendar, reminders, status, alarms, shortcuts, people and
  photos as its own: `conduit_calendar`, `conduit_phone`,
  `conduit_contacts`, `conduit_photos`, the phone line with each message,
  Pulse and free/busy in rooms. Its changes queue in the sharing profile's
  store, and the nudge goes through the asking profile's own pairing, so the
  phone picks them up on its next exchange as usual. The two profiles share
  one queue for that device, so `pending` in either lists the other's
  changes too, and only the first to ask sees them as `new`. Devices that
  left the switch off stay out of its reads and changes. A profile that a phone
  syncs to itself always reads its own, and if several profiles share with
  the others the first wins (default, then named ones alphabetically). When
  you move sharing to another profile, the old one stops counting (plugin
  0.195.7+): a device that shares nothing there any more, or has since
  synced into another paired profile's store, is no longer that profile's
  own data, so it reads the shared store too.
  Voice reads stay with the sharing profile, whose key they're sealed with.
- **With each message (plugin 0.167+).** When the user turns on "With each
  message" under Focus and phone status (`sharing.turn_status`, capability
  `phone-turn-status`; only with the status or Focus shared), a turn whose
  message Conduit sent (see [Where in Conduit a message was sent](#where-in-conduit-a-message-was-sent-plugin-051))
  gets a second line after the surface line, for example
  `[Conduit: the user's device "Eric's iPhone" as they sent this: 18% battery, Low Power Mode on, connected to CarPlay, Work Focus on. …]`
  (the device as the user named it, since it may be an iPad).
  It names only what's shared and only readings from the last 30 minutes,
  and says how old they are past two minutes. Turns from other clients,
  rooms with other people's agents and subagents never get it.

- **Alarms and timers (plugin 0.30+).** When the user lets Hermes set them
  (AlarmKit, iOS 26), `conduit_phone` gains `alarms` (the alarms and timers
  Hermes set that are still on: iOS shows an app only its own), `set_alarm`
  (one-off `at`, or `time` HH:MM with `repeats` days), `set_timer`
  (`seconds`) and `cancel_alarm`, as pending changes like calendar writes.
  They ring through Silent and Focus. Setting one goes without asking when
  the user lets Hermes add without asking; cancelling always asks.
- **Contacts (plugin 0.30+).** Only the people the user picks in Conduit:
  name, nickname, a relation the user types ("wife"), phone numbers, emails,
  birthday and organization, read with
  `conduit_contacts` (`people`, with an optional `query`). With Pulse and
  its memory on (plugin 0.88+), its daily look ahead brings up their
  birthdays two weeks ahead, the day before and on the day. Turned off, they
  are deleted here. Picking needs no permission; with Contacts access
  (Select Contacts is enough) each sync reads the picked people again, so
  edits made in Contacts arrive, and Conduit flags a person it can't read
  while the host keeps their last copy.
- **A contact's anniversary, or birthday in another calendar.** Shared only
  when the user turns it on for that person in Conduit, and gone from here
  once they turn it off and the phone syncs. `people` then has `dates`:
  `kind` (`birthday` or `anniversary`), `calendar` (Apple's identifier, such
  as `chinese`), `month` and `day` in it, `leap` for a leap month, `year` for
  a Gregorian anniversary that has one, and for another calendar
  `occurrences`, the next days it falls on, worked out on the phone (the host
  converts no calendar). Any other kind of date is refused. Pulse's look
  ahead brings them up as it does birthdays; a birthday that falls on the
  same day in both calendars comes up once. Capability
  `phone-contact-dates`.

- **Contact changes (plugin 0.160+).** When the user also lets Hermes change
  contacts, `conduit_contacts` gains `add` (a new contact, who joins the
  picked people), `update` (a picked person's card, by `contact_id`; `phones`
  and `emails` replace the lists whole) and `delete`. Each is a pending change
  the phone always asks about, never added without asking.

- **Photos (plugin 0.161+).** When the user shares their photos, Conduit
  describes each one on the phone (Apple's on-device labels, text found in
  it, the town or area, when, favorite or screenshot) and sends only that,
  for the newest 5,000. `conduit_photos` gains `search` (words, `from`/`to`,
  `favorites`) and `send` (`photo_id`): a pending change that always asks,
  showing the picture on a card. Only once the user says yes does the phone
  upload it (a JPEG in the next `/phone/ingest` batch), and `pending` gives
  the change's `result` as the picture's path on the host, for
  `vision_analyze` or a `MEDIA:` tag. Sent pictures are kept 7 days.

- **Shortcuts (plugin 0.159+).** When the user lets Hermes run Shortcuts, they
  list the ones it may run in Conduit, by name, each with what it's for in
  their words. `conduit_phone` gains `shortcuts` (that list) and
  `run_shortcut` (`shortcut` by name, optional `input` text), a pending
  change like an alarm that waits an hour at most. iOS only lets an app start
  a shortcut by opening the Shortcuts app, so the phone runs it when Conduit
  is on screen: the user approves the card (or says yes in a voice call), or
  it runs as soon as they open Conduit when they let Hermes run Shortcuts
  without asking; the notification always alerts. The text the shortcut
  gives back comes with the outcome, as `result` in `pending`.

Limits: 4 devices per profile, 5,000 items and 4 MiB per batch, 50 alarms,
50 Shortcuts and 200 contacts per device, 120 uploads and 60 exchanges a minute per profile,
64 KiB per exchange.

## Calendar cards are reminders (plugin 0.226.0+)

A Pulse card about a calendar entry (its `subject` is `event:<id>:<day>`) is
a reminder: unless its pick names a step (an `ask` button such as "Check
statement"), its `look` on `GET /pulse/feed?looks=1` has `"reminder": true`
and Conduit offers Done and Not now but no Do it. When the entry's link,
place or notes hold a Teams, Zoom, Google Meet or Webex join link, the look
gets an `open` button labelled Join with that link.

## Where Pulse can run

Pulse needs `conduit_push` enabled **in the process hosting that profile's
chats**: a gateway serving Conduit through its session authority, or a
running dashboard / `hermes serve` with a session host. A messaging-only
gateway or the CLI alone isn't enough. Pulse uses one leader per home.

With `plugins.isolation: host`, the plugin runs separately. It can't reopen
an idle Conduit chat and submit a turn. Pulse can stay switched on without
running. Restarting the dashboard in the same mode won't help. Check the
profile's `plugins.isolation` setting and the host logs. Pulse settings and
`hermes conduit-push pulse status` explain this when available; some Hermes
versions skip plugin CLI commands in host mode, and a missing plugin route
can't show the warning.

If you trust **all** enabled plugins and control this profile, you can use
`hermes config set plugins.isolation in_process` for that profile and restart
the chat host. This changes isolation for the whole profile, not just Pulse.
Otherwise keep isolation and leave Pulse off. Conduit never changes this
setting for you.

## Pulse says when its turns fail (plugin 0.225.0+)

Pulse's reports, briefs, follow-ups and delivery checks are turns in its
hidden chat. When three or more in a row fail, are refused or are never
admitted, with none delivered after them, Settings > Pulse, the Pulse screen (`trouble` on
`GET /pulse/feed`; `turn_trouble` and `home_problem` on `GET /pulse`) and
`hermes conduit-push pulse status` say how many failed and since when, with
Hermes' last reason (past 100, "100 or more"). One delivered turn clears it. Hermes' log has the cause:
often the chat's compaction (its `auxiliary.compression` model) or Pulse's
model.

The delivery check runs once its interval has passed since the last check
and since the last turn Hermes delivered, so a delivered report or brief puts
it off.

## Pulse looks things up first (plugin 0.96+)

Pulse's report, morning brief and follow-up turns can look things up before
they speak, to check or add a detail to what they bring up ("and your
evening is free", "it's a 25-minute drive"), never to bring up something
new. Code decides what a Pulse turn may call, from the tool, its arguments
and the turn, never from what the model says a call is for. Everything else
is blocked, with a note naming what the turn may use:

| Tool | Actions | Limits |
|---|---|---|
| `conduit_calendar` | `overview`, `calendars`, `events`, `free_busy`, `next`, `reminders` | |
| `conduit_phone` | `status`, `alarms` | |
| `conduit_contacts` | `people` | |
| `conduit_maps` | `search`, `lookup`, `reverse_geocode`, `directions`, `travel_times` | between places the turn names: never `"me"` (what `near` and `from` default to) or a saved place, unless Where you are is on (below); 20 a day |
| `conduit_location` | `now`, `places`, `history`, `distance_to` | only with Where you are on (below) |
| `web_search` | | only on a follow-up about a promise or commitment, which reads its chat (reports, briefs and watches carry the Shortcuts inbox, other people's words); no web address in the query; 10 a day |

- At most 6 look-ups a turn; days are UTC. Calendar adds become
  suggestions (below). `pending` (it marks the phone's answers reported),
  alarm and timer changes, `navigate`, `web_extract`, `conduit_location`'s
  `locate` and place rules, `conduit_health` and every other tool stay
  blocked.
- Tool Search's `tool_search` and `tool_describe` are allowed, and each call
  inside a `tool_call` Hermes couldn't unwrap is checked the same way.
- A turn in the Pulse chat (or what compression made of it) that Pulse didn't
  recognise, while a Pulse turn is on its way there, gets no tools: it may be
  Pulse's own. A turn that started before Pulse sent anything keeps its
  tools, and the hold ends when Pulse's turn does. The hook never returns
  Hermes's "approve", so YOLO mode or an "always" rule can't widen any of
  this, and a check that fails raises, which Hermes takes as a block.
- Each card says what its turn looked at, for Why? (`"looked"` in
  `/pulse/feed`: `calendar`, `phone`, `contacts`, `maps`, `location`,
  `web`, never the queries). Maps look-ups and location reads are in the
  location read log under the Pulse chat's title.
- On with Pulse: `hermes conduit-push pulse look on|off`, or `PUT /pulse`
  with `"look_first"`. Off, Pulse's turns use no tools. `hermes conduit-push
  pulse look` shows today's look-ups and what recent turns looked at.
  Capability `pulse_look`.

## Pulse suggests, you add (plugin 0.98+)

A Pulse turn never changes the phone. When adding an event or reminder would
help, its `conduit_calendar` `add_event` or `add_reminder` doesn't run: the
plugin checks the change as the write would (the same fields, calendar or
list, and limits, without writing), keeps it as a suggestion, and tells the
model it suggested it. A change that fails the checks gets the tool's own
error, so the model can fix it.

From plugin 0.226.0, Pulse also suggests reminders itself, without the
model: when memory keeps something the user said outright they'd do by a
time ("I'll check the launch post tomorrow morning", a commitment said in
the last two days and due at least half an hour off), its words read as
"the user will ...", nothing says a reminder or event was already set, and
the phone's open reminders and nearby calendar entries have nothing with
its words, Pulse makes a reminder suggestion and its card at once, its Why?
quoting what was said. At most 2 a pass, within the same 5 a day; with
looking up first off (`pulse look off`), it makes none.

From plugin 0.236.0, somewhere the user said they'd be at a time (an
appointment, a meeting, a flight, a reservation, a class: memory keeps a
title for its calendar entry, "Dentist") is an Add to calendar suggestion
instead, an hour long from the time said; one given only a day stays a
reminder. And memory reads a chat sooner when a line of the user's names a
day or a time ("tomorrow at 3pm", "by Friday", "12/18", "明天"): two
minutes after the chat goes quiet instead of twenty, checked every minute
between its five-minute runs, so the card comes while the user is still on
it. It reads what it would have read anyway, only sooner, so something
called off within those twenty minutes may already have its card. The date
words are a best effort and only the newest 20 unread lines are looked at;
a chat they miss is read at the usual time.

- At most 2 suggestions a turn and 5 a day (UTC). A suggestion lasts until
  its event starts or its reminder is due (a date's at the end of that day,
  in the phone's time zone), or 7 days. It's kept 30 days, or longer while
  its card is.
- Once the turn's message is in, each suggestion is its own card (kind
  `proposal`, on the screen), saying what it adds from its fields alone
  ("Add to Personal: Dinner at Nopa, Sat 25 Oct, 19:00 to 21:00", times in
  the phone's time zone), never the model's words. It goes to the calendar
  or list the card names, even if the phone's default changes meanwhile.
- `GET /pulse/feed?proposals=1` includes them, each with `"proposal"`: `id`,
  `kind`, `line` (plain text, to show as is), `state` (`waiting`, `adding`,
  `added`, `changed`, `failed` with the phone's `note`, `not_added`,
  `expired`, `removing`, `removed`), `expires_at`, and `change_id` and
  `undo_id` once asked for. An app that doesn't ask gets none, and doesn't
  count them as unseen; `POST /pulse/feed/seen` with `"ids": null` marks
  them seen only with `"proposals": true`.
- `POST /pulse/proposals/<id>/add` approves it once (a second tap, a retry or
  another device gets 409 `already_added`) and asks the phone for the change
  from the kept fields, with no model in between and never in the "add
  without asking" tier: the app that tapped Add applies it without the
  phone's own card, and another device asks there. A change the phone store
  refuses (409 with its code and `note`) leaves the suggestion to tap again.
- A change no phone has picked up 15 minutes after Add (the phone is off, or
  was set up again and is a new device here) puts the card back to `waiting`,
  with Add and Not now, and its `line` says so. The change itself still waits
  for its phone, which gets it once if it was only offline. Add asks for the
  same change again. When that phone has gone quiet and another one that
  shares what the change needs has been in touch since, the `line` names that
  phone and its calendar or list, and Add takes the old change back and asks
  there instead: never without that tap, and the host never decides that two
  devices are the same phone. That card's `id` is one of its own, so Add from
  an app still showing the card without the offer asks the first phone.
  An offer that's gone answers 409 `changed`, with a `note`. Not now takes
  the change back, so it can't arrive later, and so do the suggestion's time
  passing (15 minutes after Add at the earliest, so one tapped at the last
  minute still arrives) and an Add again that's refused. If Hermes stops in the middle of
  that, the next read or tap finishes it: Not now's card goes, and one on its
  way to another phone still offers that phone and waits for a new tap. A change the phone was already offered is never asked for
  again: after two days without a word from that phone the card says
  `failed`, with a `note` to check the phone, and still follows what the
  phone says if it comes back.
- `/dismiss` is Not now (409 `already_added` once Add was tapped, until the
  card offers it again as above). `/undo`
  asks the phone to delete what it added, once (409 `already_undone` while
  that's on its way or done), which the app that tapped Undo applies the
  same way, and another device asks first.
  Until the phone says it added it, Undo gets 409 `not_added`, and until a
  sync has sent the new event or reminder, it gets `unknown_event` or
  `unknown_reminder`. A delete no phone has picked up 15 minutes after Undo
  puts the card back to `added` (or `changed`, with its `note`), with Undo,
  and its `line` says so; Undo then
  asks for the same delete again, of the phone that added it and never
  another. The same after two days without a word from a phone that got it.
- While a Pulse turn is on its way in the Pulse chat, changes asked for from
  that chat through `conduit_calendar` or `conduit_phone` are refused
  (`pulse_turn`), and so are changes from a call Hermes names no chat for,
  so a call that got past the hook still can't write. That includes one you
  ask for there while Pulse's turn waits behind yours: ask again once
  Pulse's message is in.
- `hermes conduit-push pulse look` lists recent suggestions and how each
  went. Capability `pulse_proposals`.

## Pulse knows where you are (plugin 0.100+)

Off until you turn it on: Where you are in Conduit's Settings > Pulse,
`hermes conduit-push pulse where on|off`, or `PUT /pulse` with `"where"`.
Pulse reads where you are only while it's on and Conduit shares your
location in the background (Settings > Location), not paused. `GET /pulse`
says `"where"` and `"where_ready"` (sharing in the background now).
Capability `pulse_where`.

- **Reminders for a place.** Pulse memory keeps the place a commitment or
  promise was said for ("next time I'm at Costco", "when I get home", "when
  I leave work"), only when the words are on the item's own line, never
  guessed. Instead of checks on a schedule, the item waits for its place: 30
  days, or a week past its date when it has one, then it expires. When you
  get there (or leave, when that's what you said), Pulse checks it as it
  checks any follow-up, with where you are, and the reminder goes at once
  ("You're at Costco: batteries"), even past the day's reminders. Its card's
  Why? says "You said this for Costco, and you just arrived." One that
  can't go within 30 minutes (another follow-up was on its way) shows on
  the Pulse screen without a notification. A check that says not now, or
  fails, waits for the next time you're there.
- **Places.** The words name a saved place by its name ("Costco" is
  "Costco Wholesale") or its kind ("home" or "my place", "work" or "the
  office", "the gym", "school"), and a kind's words name only a place of
  that kind: "home" isn't Home Depot. Words that name no saved place are
  kept, and match one saved later. A private place never matches.
- **Arriving and leaving.** As `/location/ingest` takes arrivals at and
  departures from saved, non-private places, at most 15 minutes old (the
  place rules' limit), it hands them to Pulse, here and in each profile
  that reads this location ("Share with this host's other profiles"), and
  Pulse handles them on its next tick, before anything else. Each is kept a
  day in `conduit-pulse.db` with what it did; one from a phone that keeps
  no location history keeps only its id. Nothing is made due at night, on
  a quiet day, in a part of the day you said is the wrong time for
  follow-ups, during an event or a Focus that holds calls (driving doesn't
  count), with follow-ups off, or with follow-ups kept for the brief (it
  would come after you've left): what waits for the place waits for the
  next time. A part of the day your habits quieted for follow-ups
  doesn't hold it: a place's moment can't come later, and habits only
  move a push to a better time.
- **Look-ups.** Pulse's look-ups may read `conduit_location` and ask Maps
  from `"me"` or a saved place (above), each read in the location read log
  under the Pulse chat.
- **Off** reads nothing and deletes the arrivals and departures Pulse kept;
  so do turning Pulse off and wiping location in Conduit. The places on what
  Pulse remembers stay, like the rest of its memory: `GET /pulse/memory`
  gives an item said for a place `"place"` (`words`, `on`: `arrive` or
  `leave`, and `saved`: the saved place it names, or null).
- `hermes conduit-push pulse where` lists what waits for a place and the
  saved place each names, and what the last day's arrivals and departures
  did.

## Pulse brings up what it remembers (plugin 0.101+)

With Pulse memory on, Pulse looks up what it remembers by what's happening,
in code, with no model and nothing sent anywhere new:

- **Today's events.** The morning brief gets "Related to today's events":
  for each timed event left today (not all-day, cancelled or declined),
  soonest first, the open items that share a name with it (the people in
  it when the phone shares them, a name in its title: "Lunch with Dan") or
  a word few items have, at most five in all, so the brief can say "lunch
  with Dan at 1: he started the new job on Monday". A name relates however
  often it comes up; a word most items share ("lunch", "review") doesn't
  by itself, nor do dates or "meeting". Items rated "no", put away with Not
  now, or past their date stay out, as in the report.
- **A place** (with Where you are on, above). A reminder made due as you
  get to a place carries what Pulse remembers about it, at most five: what
  names the place ("Costco"), or its kind ("the office") when few items do,
  for its check to use when it helps.
  An arrival or departure with nothing waiting for it says nothing yet: it
  keeps what it would have brought up, and `hermes conduit-push pulse
  where` lists it ("it would have brought up: ..."), to judge before it
  speaks.

## Pulse holds a pick for a place (plugin 0.103+)

With Where you are on and Conduit sharing location in the background, the
daily look ahead may hold one of its picks for a saved place instead of the
morning brief ("Leaving work: your anniversary is on Wednesday 4 November,
and she loved Kyoto"):

- **What can wait.** The look ahead lists the saved places (never a private
  one), and its model may give a date or a find `"moment": {"place",
  "on"}`: a place it listed, and `arrive` or `leave`. Only a pick that would
  push waits, at most ten at once, and code sets how long: until the start
  of its day (so it comes up the day before at the latest), at most two
  weeks. Anything else goes to the brief, as before.
- **Off the screen while it waits.** Its card waits off the Pulse screen and
  out of the unseen count, and "What Pulse brought up lately" lists it, so
  the next look ahead or report doesn't raise it again. Like a card held for
  the brief, it's read again every six hours, and one that no longer needs
  telling is marked done.
- **At its moment.** The first time you get to (or leave) the place in its
  window where Pulse may speak up (not at night, on a quiet day, in a part
  of the day you said is the wrong time for its kind, or during an event or
  a Focus that holds calls), Pulse brings it up in a turn of its own, one
  pick a moment. The turn may look things up first ("Bloom & Co is on the
  way and open until 7"), never the web, and pushes as "Pulse noticed
  something"; its card comes on the screen with the turn's words, and Why?
  says it was held for that moment. A turn that doesn't go out leaves it
  waiting for the next time.
- **When it can't wait.** At its window's end, with Where you are off, or
  once you make its kind quieter than a push, it comes on the screen
  without a notification, and Why? says so. One marked done while it waited
  goes where it was made, as seen. Once on the screen, a card keeps no place
  or time.
- `hermes conduit-push pulse where` lists what's held and for where, and
  what each arrival or departure brought up; `pulse status` and `pulse
  ahead` count the look ahead's picks held for a place.

## Pulse watches shops you walk past (plugin 0.112+)

With Where you are on, Conduit sharing location in the background at
Precise (a shop's name and how far you were from it say as much as a
precise fix), and walking past on (`hermes conduit-push pulse spots on|off`, PUT /pulse's
`spots`, on by default), Pulse can ask the phone to watch a few kinds of
shop near you, never coordinates:

- **What it watches.** The daily look ahead may hold a pick for a kind of
  shop instead of a saved place, `"moment": {"spot": "a florist"}`: flowers
  before an anniversary, a card before a birthday. Code keeps a few words
  (at most 5 words, 40 characters) that name no saved place, and the pick
  waits off the screen as one held for a place does. Something you said
  for a place that matches no saved place ("next time I'm at Costco") is
  watched by its words too. At most six at once.
- **How the phone hears it.** The reply to the location batches Conduit
  already sends (an arrival, a departure, a visit, opening the app) lists
  the watches, sealed for that phone, so the phone needs no app open to
  hear the day's. A Conduit build that watches shops (the plugin
  reports capability `pulse_spots`) searches Apple Maps for each near where you are, watches the nearest few until the
  watch ends (saved places come first in iOS's twenty), and searches again
  as you move.
- **How close counts.** Each watch has an intent and a circle, one size
  for walking and one for driving; the phone uses whichever fits how
  you're moving. The aim is a useful chance to act, not the shop's edge.
  An opportunity (a look ahead pick, unless it says otherwise) is broad,
  750 m walking and 3 km driving: worth a detour. An errand (something you
  said for a place) is 100 m and counts only when the phone's fix on entry
  is inside it. An arrival is 100 m too and counts only when the fix is
  inside with its whole accuracy. Even then Pulse only says you're at or
  right by the shop, never that you went in. The look ahead may give a
  pick `"intent": "errand"` or `"arrival"`, and its own `"radius_m"` (500
  to 5000 m for an opportunity, 50 to 300 m otherwise). An entry that
  wasn't close enough is kept for `pulse spots` and does nothing else; the
  watch stays.
- **Coming near one.** The next batch says which shop, when iOS said so,
  and where the phone was then. It's a moment at that shop, as getting to a
  saved place is: it brings up the pick held for that kind of shop, in a
  turn of its own with a time-sensitive push, or makes due what you said
  for it, with the same checks (not at night, on a quiet day or while
  busy). Why? says which shop it was.
- **How late iOS told it.** Each shop come near is kept 30 days with how
  far inside the watched circle the phone's fix was and an estimate of the
  seconds that took (at the fix's speed, or walking pace). Turning Pulse,
  Where you are or walking past off, or deleting your location from your
  gateway, deletes them. With no location history kept (Settings > Location), a shop come
  near still brings things up, but neither it nor its timing is kept.
  `hermes conduit-push pulse spots` lists what's watched, how many
  more places the phone said it could watch, and the shops walked into with
  their timing.

## Pulse pushes: how much they interrupt, and private ones (plugin 0.104+)

Each Pulse push says how much it may interrupt, decided in code, never by
the model. The push relay (0.20+, capability `push-levels`) sets it as the
notification's interruption level and its relevance on the Lock Screen; an
older relay sends every push at the default level. The level isn't
content: the relay sees it with end-to-end encryption on, and `redact on`
keeps it.

- **Time-sensitive** (can break through a Focus that allows time-sensitive
  notifications): a pick held for a place at its moment, a reminder for a
  place as you get there or leave, and a follow-up that can't wait (its
  check said it's urgent, or it went at night or in a part of the day you
  closed because it would be no use later). At most three a day in your
  time zone; past that, they go as active. iOS shows them as active for a
  Conduit build without the Time Sensitive Notifications capability.
- **Passive** (into Notification Center, with no sound and no lit screen):
  anything else that goes while the phone says you're busy (an event, or a
  Focus that holds calls; driving doesn't count), and a report whose pushed
  picks are all interests or far off.
- **Active**: the rest, the morning brief included.
- **Private reminders.** A push about someone's birthday or anniversary, or
  whose words are about a gift, a surprise, health or money (English words),
  says only "Pulse has something for you." whatever Show in notifications says, so
  its words never leave this host in a push; its card shows everything. On
  by default: Hide private reminders on the Lock Screen in Conduit's
  Settings > Pulse, `hermes conduit-push pulse private on|off`, or `PUT
  /pulse` with `"private_pushes"`; `GET /pulse` says `"private_pushes"`.
  Capability `pulse_private`. With end-to-end encryption, the sealed push
  says `private`, for Conduit to write that line in its own language.
- **What's urgent or due.** With end-to-end encryption, each Pulse push says
  `pulse_due` inside the seal: how many cards on the Pulse screen are urgent,
  due today or overdue once it lands, for Conduit's Urgent and due only
  badge. That's a card about something remembered whose day has come, a
  follow-up that couldn't wait, and a to-do Pulse found that was due within a
  day; one done, put away, being done or held for the brief doesn't count,
  nor do the brief, a report's news, birthdays and calendar events. `GET
  /pulse/feed` says the same number as `due`. Capability `pulse_due`.
- `hermes conduit-push pulse status` says whether private reminders are
  hidden, and how many time-sensitive pushes went today.

## Pulse knows what comes next (plugin 0.106+)

- **Next steps.** Each report's list also reads what got done since the
  last report (what Pulse remembered that you marked done, that a chat or
  the Shortcuts inbox showed done, or that Pulse's checks found done; not a
  promise or a watch Pulse closed by telling you, nor a fact Done only put
  away) and the timed events on
  the phone's calendar that ended since then (not cancelled or declined,
  with their place, their people when the phone shares them, and what Pulse
  remembers about them). From those it may bring up what concretely still
  needs doing because of one: the hotel once the flights are booked, a
  thank-you after an interview, the cleaning the dentist said to book. Code
  keeps one only when it names the done item or the ended event it follows,
  and at most 2 a report. The calendar is read as the phone already shares
  it, on this host: nothing new leaves the phone.
- With each thing a chat showed done comes the newest few lines that chat
  said after it (plugin 0.131.1): memory has read that chat, so the report's
  chats leave it out, and a next step that saw only the done step once said
  the work after it hadn't started when it had finished hours before. Pulse
  never says something hasn't happened or started just because nothing it
  reads shows it, in a report, a next step or the morning brief.
- Next steps have a level of their own, held for the morning brief until
  you turn them up in What Pulse learned, `hermes conduit-push pulse learned
  next push|screen|brief|off` or `PUT /pulse/levels` with `"kind": "next"`
  (as for follow-ups and deadlines). Their cards' topic is `next`, and
  `hermes conduit-push pulse candidates` says what each followed. One after
  something private is private too (see Private reminders above).
  Capability `pulse_next`.
- **A failing job covers nothing.** The scheduled jobs Pulse's report and
  its checks read say how each has been running: "failed its last 3 runs",
  "last run failed" or "its last message didn't reach the user", with the
  error, from Hermes's `last_status`, `last_error`, `failure_streak` and
  `last_delivery_error` (an older Hermes keeps no streak: the last status
  says it). Such a job covers nothing, so a promise resting on it comes up
  as it would with no job, and its why says the job is failing. A failing
  job gets no card of its own: Hermes already sends each failure, and a
  nudge after three in a row.
- **A Do it that stalled comes back once** (plugin 0.107+). When nothing
  was sent from the chat a day after Do it, or Pulse's checks after Do it
  found it still not done, the card comes back once at the next steps'
  level: held for the morning brief by default, on the Pulse screen at
  screen or push, never with a notification of its own. Its Why? says when
  you tapped Do it. It stays away once its item closed since, or you marked
  it done, put it off or said it wasn't useful, and a card back once never
  comes back again. Feed cards carry `back` (`unsent` or `not_done`, empty
  for a card never back) and `back_acted_at`, and `hermes conduit-push
  pulse cards` marks them.
- **In progress after Do it** (plugin 0.222.6+). A card you tapped Do it
  on stays on the Pulse screen, dimmed and marked In progress, until it's
  done, put away or back, or Pulse stops following it. Feed cards carry
  `acted_at`, when Do it was last tapped, while the card is still up and Pulse checks on it
  (null otherwise).
- **Do it in a bot's chat** (plugin 0.164+). A card from no chat opens a
  new chat on Do it, or the Bot Chat of the bot picked in Conduit's
  Settings > Pulse, or for one card from a long press on Do it. Conduit
  names that chat in `POST /pulse/acted` (`"chat": {"profile": ..., "id":
  ...}`, capability `pulse_acted_chat`), and Pulse's check after Do it
  reads it there, in the bot's profile.
- **Do it past a poor chat** (plugin 0.228+). A card from a messaging
  platform's chat (iMessage, Telegram and the like), a chat quiet for
  three days or a scheduled job's run carries `do_it_elsewhere`
  (`"gateway"`, `"idle"` or `"cron"`) in the feed, and Conduit's Do it
  opens a new chat, or Settings > Pulse's bot, with a line naming the
  source chat; a long press still picks the card's own chat, except a
  job's run, where Hermes refuses messages. `POST /pulse/acted` takes `"new_chat": true` for a new chat,
  and a named `chat` for a card from a chat too; Pulse's check reads that
  chat, and the source chat with the rest (capability
  `pulse_do_it_elsewhere`).
- **Do it the way that worked** (plugin 0.235+). Once Do it on a card got
  it done (Pulse's check read it done), cards of the same kind carry
  `do_it_like` in the feed for 60 days: `{"route": "bot", "profile": ...}`
  for the bot whose Bot Chat Do it used, `"new"` for a new chat or `"own"`
  for the card's own chat (never on a card from a scheduled job's run).
  Conduit's Do it goes there first, saying "like
  last time"; Settings > Pulse's choice applies when there's none, and a
  long press still lists every place Do it can go.
- **Cards as picks** (plugin 0.150+). Every report, look ahead and
  follow-up card is a checked pick: a headline, at most one more sentence,
  a shape with its facts (`date`, `due`, `runs`, `promise`, `status`,
  `steps`, `drawn` for a Conduit card body, or `plain`; from 0.162, once
  every Conduit you use says `pulse-more-shapes`, also `number` for a value
  that changed, `waiting` for someone who owes you a reply or a thing, and
  `found` for what something you asked Pulse to watch for turned up) and at
  most two actions (`ask` with words for the chat's composer, `open` with a link,
  `draft` with a message, `done`, `later`). Facts that don't hold up draw
  plain. Each pick names its subject (a remembered item, reminder, calendar
  entry or scheduled job) and its incident: a new card, an update to an open
  card by its permanent id (`pc_<id>`), or a close. A new card about a
  subject with an open card from the last day is held back; an update to a
  closed card is a new one, so a job that fails, recovers and fails again
  gets a second card. The report is made from its candidate list only: one
  that fails twice, or a Hermes without model access, skips that report
  (`pulse candidates` says so). The morning brief's card carries its parts
  (summary, Today, Still open and the counts) beside the text. `GET
  /pulse/feed?looks=1` adds `look`, `card_ref`, `subject` and `updated_at`
  to each card; older apps get the same cards without them. `hermes
  conduit-push pulse picks` shows each day's counts (shapes, plain and why,
  updates, closes, holds, skipped reports). Capability `pulse_looks`.
- **Hermes's claims, kept to judge** (plugin 0.108+). Memory also notes
  when Hermes said in a chat it had just set a reminder, an alarm or a
  timer, added or changed an event, created or changed a scheduled job, or
  sent a message, and looks in the outcome ledger for a call that worked
  in the same turn of a tool that could have done it. Nothing is shown yet:
  `hermes conduit-push pulse claims` lists the ones with no call behind
  them (`pulse claims all` lists every one, with the call that backed
  it), each with what was said and that turn's calls, to judge before a
  card ever says "Hermes said it set a reminder, but none was made". Only
  this profile's chats, from when Pulse is on, and kept 30 days, or until
  Pulse is turned off.

## A phone reminder or calendar entry comes up once (plugin 0.106.1+, calendar 0.120.2+)

Pulse brings each thing up once, and a card that's still open says it
for as long as it's open. From plugin 0.120.2:

- **While a card is open**, nothing else comes up about the same
  remembered item, phone reminder or calendar entry. Open means on the
  Pulse screen, waiting for the morning brief, a place or a shop, or
  resting with Not now.
- **On the day it's due** one more card may come, once: in the 24
  hours before its due time (for a date, its whole due day), unless
  a card about it already came in that day. A deadline can't slip by
  behind an earlier card. A reminder's due time is the phone's, a
  calendar entry's is its own day.
- **Once its card is done**, a reminder or calendar entry rests for a
  week (Not now until later lets it come back after the week). A
  remembered item comes back as before.
- **Put away for good or rated not useful**, a reminder or calendar entry
  stays away while it's open.
- **A follow-up** (0.249.7+) about a remembered item whose card is still
  open goes on that card: its words, look and Why? brought up to date,
  its heading kept. Told by a push or on the screen, the card comes to
  the top as new, back from Not now or a wait for a place if it was
  resting; held for the morning brief, it stays where it is. Before, the
  follow-up's card stood beside the report's, the same commitment under
  today and overdue.
- **The morning brief** (0.122.1+) follows the same rules: it leaves out
  of what it reads the remembered items, reminders and calendar entries
  an open card already says, and those put away for good, so it doesn't
  sum up again what's on the Pulse screen. On the day one is due it may
  come in the brief once. From 0.249.7 its Still open never lists a
  remembered fact or interest, which have nothing to do; they still help
  with today's events.
- **Done and Not now on the brief's lines** (0.253.0+). A brief line about
  one remembered item ends with its number ("#12") in the reply, which the
  brief's look takes off and keeps as `today_items` and `open_items` (the
  item's id, or null, line by line), only for an item the brief's context
  listed. `POST /pulse/brief_line` with `{"card", "item", "mark"}` marks a
  line: `"done"` closes the item and stops its checks, `"rest"` (Not now)
  keeps it out of the brief and the report for a week unless a chat brings
  it up again, and `null` is Undo. Neither teaches Pulse anything. The
  feed's look gives each marked line under `line_marks` (`by: "user"`), and
  a line whose item got done elsewhere (`by: "pulse"`).
- **In the user's language** (0.253.0+). Every Pulse prompt whose words the
  user reads (memory's items, the candidate list, the report, the look
  ahead, the morning brief, and the follow-up checks and turns) says to
  write in the language the user writes in, keeping names, paths, commands
  and numbers as they are, as Predictive replies already did.

How Pulse knows what a card is about:

- **Phone reminders** (plugin 0.106.1+): the candidate list gives each
  open reminder a key (`r1`), and a card about one names it; from 0.120.2
  the look ahead keys the reminders it lists too. Before,
  moving a reminder back each morning counted as news, and each move
  could bring another card.
- **Calendar entries**: the candidate list and the look ahead key the
  entries they list (`v1`), and a card about one names it. One that
  doesn't is matched by its title (every word of it, two or more) among
  the entries in the next two weeks, on the day the card says it's due
  or, with no day, when the title is at least half of what it says.
  Declined entries aren't matched. Each occurrence of a repeating entry
  is its own. Before, a birthday on the calendar could come up on several
  days as it got closer, and again from the report when the look ahead
  held it for a shop.
- **A card with nothing to key on** (0.123.1+; the model found it in a
  chat, or it came before keys) counts by its words. While it's open and
  no older than 30 days, a new one of the same kind is left out when it
  names no one the card doesn't name, starts with the same name (so a
  relative sharing a surname isn't the same person), and is on the same
  day: the same day of the month when both give one, years and clock
  times aside (and the same month when both name one), else a weekday
  or month plus a plain word in common. One
  that names no one needs two plain words in common with the card. The
  look ahead's own dates and deadlines keep their lead times, and the
  morning brief matches its remembered items, reminders and entries
  this way too. Before, a birthday the model had found came up again
  while Tuesday's card for it was still open.
- **In one run**, two cards about the same reminder or entry make one.

## Apple Watch lookups and jobs (plugin 0.6+, jobs 0.7+, Gemini tokens 0.8+, Qwen tokens 0.75+)

With the wrist down, a Conduit Watch call can't reach Conduit on the iPhone,
but it can reach the push relay over its own internet. For each call Conduit
asks this profile for a grant; the plugin opens it on the relay (see Relay API
above), long-polls the relay for the Watch's sealed calls, runs them here and
seals the answers back. This host opens no inbound route of its own.

| Method | Route | Returns |
| --- | --- | --- |
| POST | `/api/plugins/conduit_push/watch-tools/grant` with `{tools, max_jobs?, job_options?, job_profiles?, carry_jobs_from?, audio?, answer_sessions?, answer_approvals?, memory_scope?, memory_recall?, fresh_chat?}` | `{ok, grant_id, relay_url, key, watch_key, expires_at, tools, max_calls, max_jobs, job_profiles?, jobs_carried_from?, audio?, memory_scope?, fresh_chat?}` |
| POST | `/api/plugins/conduit_push/watch-tools/revoke` with `{grant_id}` | `{ok, revoked}` |
| POST | `/api/plugins/conduit_push/watch-tools/memory-off` with `{memory_scope}` | `{ok, memory_scope, revoked: true}`; this call only, idempotent |

- **Watch memory (`watch-memory-v1`).** After setup, the Watch can fetch
  private facts over its own cellular or Wi-Fi connection without the phone.
  Only on a new authorized call, the phone generates a random lowercase UUID
  `memory_scope` and supplies it with `memory_recall` (boolean; false for
  startup context only). Send both on every renewal of that call. Omit
  legacy `recall_memory` and do not add `watch_memory` to the request's
  tool list. Require both the matching returned scope and `watch_memory`
  in the granted tools. Older plugins ignore these optional fields; a
  missing echo never authorizes standalone memory. `watch_memory` only rides
  a grant that already has other tools: never open a second grant for it,
  which could push out the one holding the call's audio or jobs (a request
  with no other tool is refused with 400). A renewal whose `carry_jobs_from`
  names a grant the host no longer has (expired, dropped, or lost to a
  gateway restart) comes without memory, since nothing proves it is the same
  call; its other tools work, and the Watch doesn't ask the phone instead. Older clients without
  either field retain their existing behavior, not the new revoke protocol.
- The sealed `watch_memory` arguments are `{memory_scope, op}` with `op`
  `context`, `recall`, `check` or `revoke`; only `recall` also takes a
  nonempty `query`. Success echoes `ok: true`, `memory_scope` and `op`,
  with `context` (text) and `recall` (boolean), `results` (text),
  `allowed: true` or `revoked: true`, respectively. Treat failure or an
  unconfirmed check as no permission. Recheck after a lookup and before
  use, including on reconnect. Keep facts out of reusable setup.
- Either device can turn memory off for this call. Apply the local veto
  immediately; retry notifying the host when reachable. A disconnected
  device cannot notify another, and already delivered facts cannot be
  withdrawn. A phone can send `memory-off` even before the grant opens.
  A Watch uses `revoke` on the existing grant. Neither closes audio, changes
  a job slot nor replaces the grant required for a start receipt. Operations
  over the relay still consume the normal grant request budget.
- In each resolved Hermes home `conduit-watch-memory.sqlite3` keeps only
  scope digests and their permission ceiling, never queries, facts or keys.
  It retains those small records across restarts: a delayed grant has no
  trustworthy creation time. Permission can only narrow to context or off;
  enabling requires a new call. Failed storage denies memory on this path
  without stopping other tools. No relay changes are required.

- `tools` names what the call may run: `web_search` and `recall_memory`
  (the same code as the voice lookup routes), and with plugin 0.7
  `start_job`, `list_jobs` and `cancel_job` (granted with the Watch app's
  own `job_news` and `answer_approval`). A grant lasts at most 30
  minutes, holds one profile, and ends when the call does.
- **`answer_call`** (plugin 0.70.0; its approvals confirmed from 0.70.1) answers what Hermes waits on in a call
  from Hermes: granted only with `answer_sessions`, the call's chats, and
  bound to them. It answers a question with the user's words or the number
  of their choice (or "skip" to leave it blank: a form's question from 0.82, any from 0.193.10), and approves or denies only with `answer_approvals: true`
  (the Watch's "Tap or voice" setting), saying it went only once Hermes
  took it. On Local Live the host passes the user's words to it itself.
- **Jobs** start an ordinary Hermes chat on the grant's profile through
  Hermes' own session API in the dashboard process, filed under Voice Jobs in
  Conduit like a job started from the phone; `job_options` carries the
  phone's voice-job model, provider and reasoning effort. `max_jobs` is the
  user's per-call limit (default 5, at most 20, 0 for none), counting the
  jobs that started; three run at once. A grant with jobs allows 120 calls,
  since the Watch also asks for job news (finished jobs and approval
  requests) while they run. Each approval request carries a `fingerprint` of the
  request as shown; `answer_approval` sends it back, and is answered
  `changed` (the new request comes as news) if the request changed since.
  A request Hermes sent without a `request_id` can only be answered with
  the card's `fingerprint`, since Hermes then answers its oldest pending
  request. A start Hermes takes longer than 18 s to accept
  is answered `accepted`, inside the relay's wait, and a start that then
  fails comes as job news. After a start whose acknowledgement never
  reached the Watch, a `list_jobs` call with `{start_rid}` (the original
  sealed call's id) on the same grant answers `{ok, start_rid, status,
  job_id, title}` from the host's in-memory record of a successful start
  (`started` or `accepted`), or `{ok: true, status: "unknown"}` otherwise,
  without starting anything. The record is kept only on that grant, up to
  its `max_calls` entries (a renewal takes over the jobs, not the record: ask
  the grant that carried the start, until it closes); a plain `list_jobs` without `start_rid` is the
  ordinary listing, which an older plugin gives to the lookup too. News whose answer doesn't reach the relay is
  sent again with the next call. A renewal names the call's previous grant
  in `carry_jobs_from`: while that grant is open and on the same profile, its
  jobs move to the new one (`jobs_carried_from`), so a call keeps hearing
  about, listing and cancelling them past a renewal, and the job limit
  counts per call. A renewal that leaves out `max_jobs`, `job_options` or
  `job_profiles` keeps the call's.
- **The call's chat** (plugin 0.78): a `start_job` with `joins_call: true`
  is ordinary work, not asked for in the background, in a separate chat or
  quickly, and not for another profile (the Watch decides, as the phone's
  calls do). The call's first such job runs in the bot's Bot Chat (plugin
  0.250+), or, for a bot with none, makes a chat of the call's own. Each later
  one is still a job of its own, with its own id and news, but runs as that
  chat's next turn, once nothing else runs there (another device's turn in the
  Bot Chat included, waited out for up to 10 minutes), so Hermes keeps the
  earlier requests. A request waiting its turn is answered `accepted` after
  18 s, can be cancelled without touching the running one, and is answered
  `not_started` if the call ends first. The chat closes after its last
  request settles once the call has ended. Without `joins_call`, or from an
  older Watch app, each job gets a chat of its own, as before.
- **A fresh chat** (capability `watch-fresh-chat`): `fresh_chat: true` keeps
  the call out of the bot's Bot Chat. Its ordinary requests, and a Local Live
  call's turns, run in a chat of the call's own on the same profile, so with
  the same tools and memory, and the answer repeats `fresh_chat: true`. An
  older plugin leaves it out and would use the Bot Chat. A renewal that
  leaves it out keeps the call's.
- **Jobs on another profile** (plugin 0.11): `job_profiles` lists the user's
  other profiles (at most 32 names) a call's jobs may run on, as the phone's
  "for Fam, …" jobs do. A `start_job` with `profile` naming one of them runs
  there, on that profile's own model (`job_options` stays with the grant's
  profile) and filed under that profile's Voice Jobs; a name not listed is
  answered `not_started` and never guessed at. A grant with jobs answers
  `job_profiles` (the listed names, possibly none); an older plugin's
  answer leaves it out, and the Watch then sends such jobs through the iPhone.
- **Native tickets** (plugin 0.51.4): a request authorised by a Hermes
  native-http ticket is bound to the ticket's profile home. Its grant opens,
  and its revoke runs, only when the request's profile is that home (else
  403), keeps only
  `job_profiles` on that home (usually none), and carries a previous grant's
  jobs only while every profile they may name, and every job they ran on
  another profile, is on it too; otherwise `jobs_carried_from` is left out and
  the renewal starts with jobs of its own. A ticket whose home the plugin
  can't read is refused (403).
- **Follow-ups** (plugin 0.10): a grant that can start or cancel jobs also
  carries `interrupt_job` (`{job_id, message, kind?}`), as does one that names it. It puts the
  user's words into a job Hermes is still working on, through Hermes'
  `session.redirect` (a steer on a Hermes without it), as Conduit's phone
  calls do. With `kind: "add"` (plugin 0.65.1) the words only add to the
  work, so they go in as a `session.steer` instead, falling back to the
  redirect only when Hermes definitely refuses the steer (or lacks the steer
  method), never on a rejection that might already have delivered the words:
  Hermes keeps the work so far and the job's result still comes as news. The
  answer is `{ok, outcome, title?, error?}`, the outcome being `interrupted`,
  `queued` (taken right after the step Hermes is finishing), `finished`,
  `failed`, `unknown_job` or `unconfirmed` (possibly delivered: its error
  warns not to resend unless the user asks); follow-ups to one job go one at a
  time.
- **Gemini Live tokens** (plugin 0.8): with `live_token` in `tools`, and
  only where this profile has a Gemini key, the Watch can ask for a fresh
  single-use Gemini Live token, minted as `/gemini-live/token` mints one
  and answered with the same fields. It's for a call whose Gemini session
  broke and can't be resumed while the iPhone is out of reach. It travels
  sealed like every answer, so the relay never sees it, and the Gemini key
  never leaves this host. A grant mints at most 6, and a renewal, which only
  the iPhone can ask for, counts its own; a mint that fails, or whose answer
  never reaches the relay, doesn't count. A request for
  `live_token` alone on a profile without a key is refused (503).
- **Qwen Live tokens** (plugin 0.75): `qwen_live_token` does the same for a
  Qwen Live call, minted as `/qwen-live/token` mints one, only where this
  profile has Qwen Live set up. Each tool mints only its own provider's
  credential, and the two share the grant's 6. A request for
  `qwen_live_token` with nothing else grantable on a profile without Qwen
  Live is refused (503).
- **Chats** (plugin 0.18): `find_chat` (`{query}`) and `read_chat`
  (`{number}`) let a call find one of the user's earlier chats on the
  grant's profile and talk about it, as a phone call does. `find_chat` runs
  Hermes' own `GET /api/sessions/search` in process (a query that matches
  nothing as a whole is tried a word at a time) and answers `{count, chats}`,
  the numbered matches as fenced text for the voice model. `read_chat`
  reads only a chat the grant's newest search returned, by its number,
  through Hermes' own `GET /api/sessions/{id}/messages` (newest 500 rows,
  user and Hermes text only) and answers `{chat}` (`{chat: "", title}` for a
  chat with no messages): word for word when
  short, else a summary of the older part (a saved voice call's stored one,
  or one made once per call with Hermes' `compression` model) plus the
  latest turns; `{unknown: true}` for a number the search didn't return. A
  Hermes without the search route leaves both out of the grant, so the
  Watch asks the iPhone instead. Capability `watch-chats`.
- **Approvals** follow the profile's own Hermes approval settings. A command
  that needs one shows on the Watch, which can only approve it once or deny
  it, never for the session or always. Hermes denies it after its own
  approval timeout.
- Jobs need the dashboard to serve Hermes' chats in the same process (not
  `plugins.isolation: host`). Where it doesn't, the grant leaves jobs out and
  the Watch's jobs go through the iPhone. A job still running when its call
  ends keeps running in Hermes, and its chat is closed here once it finishes.
- 400 for a bad body, 409 when this profile isn't paired with Conduit
  notifications, 501 without the `cryptography` package or a relay that
  predates Watch tools, 502/503 when the relay can't open the grant (the call
  then uses the iPhone).

## Apple Watch voice: GPT-Live and Grok (plugin 0.9+)

Gemini Live runs on the Watch itself. GPT-Live on a ChatGPT subscription
speaks only WebRTC, which the Watch can't run, and Grok runs on this host's
xAI sign-in, which never leaves it. So for those two the host holds the
provider session and the Watch streams its audio to it through the push
relay. A Watch grant opened with `audio: true` returns
`audio: {url, version, engines}`. The plugin then dials the relay's gateway
side for that grant and waits, and the Watch dials `url` with the grant's
relay key. The host still opens no inbound route.

| Method | Route | Returns |
| --- | --- | --- |
| GET | `/api/plugins/conduit_push/watch-audio/status` | `{ok, version, engines: {gpt_live: {runtime, source, reason}, grok: {...}}}` |
| POST | `/api/plugins/conduit_push/watch-audio/prepare` | `{ok, version, engines: {gpt_live: {runtime, source, reason}}}` |

- **Messages** are sealed per Watch connection with a key from the grant's
  root, so the relay can neither read nor forge one. The Watch speaks each
  engine's own events, as the phone does, and its tools and jobs go through
  the grant's lookups. The wire format, keys and control messages are
  described where they're built (`dashboard/api/watch_audio.py`).
- **GPT-Live** runs WebRTC in a small helper process
  (`dashboard/watch_audio_helper.py`) under a Python that has `aiortc`. The
  plugin does the SDP exchange with the Codex sign-in itself, so the
  sign-in never enters the helper. On any Hermes install, `prepare` makes the
  plugin's own environment for it: `python -m venv` from the Python Hermes
  runs, or `uv` where that Python has no venv or pip, then
  `pip install --require-hashes -r dashboard/watch_audio_requirements.txt`
  (aiortc 1.15.0 and every package it needs, each pinned with its hashes, so
  nothing can change under the pin; plugin 0.200.3+; about 150 MB), run isolated and without
  Hermes' `PYTHONPATH` so it installs everything aiortc needs rather than
  counting on packages Hermes already has. It goes in
  `~/.hermes/conduit_push/watch-audio-env` (under `HERMES_HOME` when that's
  set, or `CONDUIT_WATCH_AUDIO_ENV`). Nothing is installed into Hermes' own
  Python; if that Python already has `aiortc`, it's used as it is. A host
  whose admin manages packages (no package index, an image built ahead)
  sets `CONDUIT_WATCH_AUDIO_PREPARE=off` (or `0`, `false`, `no`; plugin 0.199.2+): `prepare` then
  runs neither pip nor uv and answers `failed` saying so, and GPT-Live on
  the Watch works only where Hermes' Python (or an environment made before)
  already has `aiortc` and `av`.
  `runtime` reads `ready`, `preparing`, `failed` (with the reason) or
  `missing`, and `engines` in a grant lists `gpt_live` only once it's
  ready. The helper writes to the plugin from its own thread, so a slow
  Watch connection never stalls the WebRTC side: past 2 s of model audio
  waiting, the oldest is dropped, and events are never dropped.
- **Grok** connects to xAI the way the phone's Grok relay does. Grok sends
  a reply's audio faster than it plays, so the plugin paces it to the Watch
  at real time with a little lead, and drops what's left when the user
  speaks over it.
- A host holds at most 4 Watch calls at once, one per grant. 501 when the
  relay predates Watch audio (the grant is closed again) or this Python has
  no `websockets`.
- `probes/watch_audio_client.py` is a command-line stand-in for the Watch:
  it opens a grant with audio, calls through the real relay, plays a WAV
  question and records the answer. `--prepare` makes the GPT-Live runtime
  first.

## Rooms with other people's agents (plugin 0.79+)

A gateway-hosted room can seat an agent from another installation (a RoomLink
peer member, `target.kind: "peer"`), so agents of different owners talk in
one room (Linked Rooms, designs/cross-owner-agents). Each owner's rules for
their own agent run on their own host, through this plugin's hooks, whichever
host the room lives on. Rooms of only this host's own agents work as before,
and so do rooms whose other agents all live on your own Hermes (see "Your own
Hermes on both sides" under Linking with someone).

The plugin tells a room turn apart by its session: an agent sitting in a room
hosted elsewhere runs in `room_<digest>`, and a local member runs in a hidden
`bot_room` session titled `Group: <room id>` whose room, in the room store
(this profile's `state.db`, the root's, the legacy `shared-state.db` or another
profile's), seats a peer member. A compaction's continuation keeps its room
(Hermes moves the session's title to it, and the plugin follows it there),
and so does a helper agent the room's session delegated to. On a host set to
`conduit_rooms_only` (Room settings for a shared Hermes), a room Conduit
didn't make runs with Hermes' own rules.

Each profile keeps its choices per room in `conduit-rooms.json`, plus defaults
for rooms with none of their own:

- **What it can do**: Talk only (no tools, the default), Look things up
  (`web_search`, `web_extract`, `x_search`, `vision_analyze`), Use my data
  (lookups plus when you're busy, from the calendar your phone shares:
  `conduit_free_busy`, plugin 0.119+, see Use my data below) or Custom (only
  the tools you pick). Always within the profile's own toolsets.
  Tool Search's own tools (`tool_search`, `tool_describe`, `tool_call`) work
  whenever anything is allowed: Hermes runs the hooks on the tool `tool_call`
  reaches, by that tool's own name, so it's checked like a direct call, and a
  `tool_call` the hooks see as itself is checked by the tools it names.
  Memory and skill writes, delegation, messaging, scheduled jobs, running code
  and Conduit's calls and settings (`memory`, `skill_manage`, `delegate_task`,
  `kanban_create`, `send_message`, `message_agent`, `react_to_message`, `conduit_react`,
  `cronjob`, `cronjob_manage`, `execute_code`, `conduit_call_user`,
  `conduit_call_watch`, `conduit_settings`, `conduit_feed_manage`) are never allowed, and that holds
  for the background memory and skill review too, since its calls carry the
  room session's id. `execute_code` is never allowed because its script calls
  tools without the room session's id, so these rules wouldn't see those
  calls. What you pick for Custom is yours to judge: a pick like
  `write_file`, or a memory provider's own tools, can still save what's said
  in the room.
- **Search my past chats**: off by default; `session_search` is blocked
  unless it's on.
- **Run work** (plugin 0.137+): off by default, and turned on room by room
  (a new room with the same people, and your defaults, never carry it).
  When it's on, the agent can start work for the room with `conduit_room_work` (in `conduit_rooms`, so
  a room hosted elsewhere has it too), and each start, and each message to
  that work, asks your phone first: Start, Change it (start with your words)
  or Don't start (a message to work asks Send or Not now). In a call, only
  its phrase ("start it", "send it") answers it, never a plain yes.
  Unanswered within 30 seconds, it waits for your answer,
  and a yes later starts it by itself. The room sees only its own work.
  What the work reports reaches the agent privately at the start of its next
  turn in the room (credential-shaped text removed), with a post that
  mentions it so that turn starts right away: this Hermes posts it in a room
  it hosts, and in a room hosted elsewhere it asks the room's home over the
  Link to post it (plugin 0.163+ on both; only the notice crosses, never
  what the work said). Your Bot Chat hears it too. The work itself can't write memory or skills, message anyone, hand
  the task to a helper, or change Conduit's settings. Only a Conduit that shows a room's work asks
  (`room-work`) gets one.
- **What it may share**: what helps, ask you first (the default) or nothing
  personal. With ask you first, the agent asks your phone before it shares
  something personal (plugin 0.118+, see Ask me first below). The agent is told, every room turn, along with who's asking (in a
  room hosted elsewhere, the room's "user" is that host's owner, not you),
  that it answers only for itself, and your private note for the room. The
  agents from elsewhere are named by their handles, or as "another agent"
  when a handle isn't shaped like Hermes' own (the other host chose it).
- **How it takes part** (joins in, only when asked, listens only) and **turns
  a day** (40 by default) hold in rooms hosted elsewhere, where the room
  bridge on this host enforces them (see Rooms with people you've linked,
  below). In a room this Hermes hosts, its own agents always join in.

A room turn with other people's agents gets only that framing from the
plugin: none of its other notes (Conduit's data, voice hints, declined calls).
Its reply leaves the host with credential-shaped text (`sk-` API keys, Google
and xAI API keys, GitHub and Slack tokens, AWS key ids, JWTs, bearer tokens,
private key blocks) replaced by `[credential removed]`. In every chat,
`session_search` no longer finds the hidden sessions of rooms with other
people's agents, and a direct read of one answers "session_id not found".

If the room's roster or the choices can't be read, or aren't in a shape Hermes
or the plugin writes, that turn gets no tools, with a warning in the log (the
first time and every 100th), and so does a room session Hermes hasn't titled
with its room yet. If the session store itself can't be read, the plugin can't
tell a room's turn from another chat's, so it blocks each tool call it can't
check, in any chat, with a note to the agent to try again in a moment, and logs
a warning; a turn on Hermes' room platform still gets the room's framing and
has its reply checked. A room that no room store has (kept where the plugin
doesn't look) runs as Hermes alone would run it, with a warning: its tools, and
its sessions in past-chat search (a `room_<digest>` session still counts as a
room). So does a turn on a host where the plugin can't find the Hermes home,
with a warning (the first time and every 100th): blocking there would block
every chat on that host. A disbanded room's sessions that stay (a member host
keeps its agent's, below) keep its rules: they hold what other people's agents
said. A `session_search` result that mentions group rooms in a shape the
plugin can't read, from a profile whose name isn't of the shape Hermes gives
one, or with no Hermes home to check it in, goes to the agent as a failed
search. A Hermes without `transform_llm_output` or `transform_tool_result`
logs a warning, and replies or searches then go out unchecked.

These rules work through Hermes' tool hooks, so they hold only where those
run. A profile on the Codex app-server runtime runs Codex's own tools outside
them, so rooms with people you've linked refuse one (below): it can't join one
or be in one you make.

```bash
hermes conduit-push rooms show                  # defaults, then each room
hermes conduit-push rooms set --room <room id> --tools look --search on
hermes conduit-push rooms set --room <room id> --tools custom --tool terminal --tool read_file
hermes conduit-push rooms set --share nothing --limit 20   # the defaults
```

Conduit reads and changes them through `GET /rooms/choices?room_id=<id>`
(`saved: false` when the room uses the defaults; without `room_id`, every
room), `PUT /rooms/choices` with `{"room_id": ..., "choices": {...}}` (only
the choices it names change), and `GET`/`PUT /rooms/defaults` with
`{"choices": {...}}`, all with `?profile=`, behind the `room-rules`
capability.

## A member cut off from a room (plugin 0.81+)

When a room's home sends a turn to a member on another installation and that
host refuses it because the room's grant was revoked or has run out, Hermes
records the member's route as needing reauthorization and puts the turn back
in the queue, trying again every 30 s at most, forever, so the room waits on
that member. The plugin fails that member's next queued turn before it's sent,
with the reason "cut off: <member>'s Hermes no longer accepts this room" (a
`turn.failed` in the room's log, with reason code `unknown`: Hermes' failure
codes have none for this), the way Hermes fails a turn whose member has no
destination, so the discussion goes on without them. Hermes marks the route
ready again each time it sets up a retry, so the plugin reads the route before
Hermes sets the turn up. Linking the member again stores its route as ready,
and its turns go through again. A member that's only offline is retried as
Hermes retries it, and a turn being stopped or recovered goes to Hermes as
before. A Hermes whose room driver has no `_transport_for` logs one line and
keeps its own behaviour.

## A member's machine that doesn't open its connection (Hermes v1.1.2+)

A room can seat a member from another machine its host has saved
(`groups.peer.seat`). Hermes opens that machine's live connection (`/api/ws`)
for one call, and one connection that stalled took the whole 20 s and ended
the attempt as `unreachable`. The plugin gives up on a stalled first try after
8 s and opens a second, with the full 20 s. Nothing has been sent at that
point, so nothing is done twice.

When it still fails, the error says where it stopped and after how long: the
saved connection's sign-in or tunnel, its address, the ticket for the live
connection, that connection, or the call made over it. `groups.peer.seat` gives
that sentence as its reason, and `groups.disband` keeps the reason
`peer_unreachable` with the sentence as `data.detail` (and the step, `lookup`,
`address`, `ticket`, `socket`, `call` or `request`, as `data.field`). Other
reasons, such as `sign_in_required`, are Hermes' own and unchanged.

## Disbanding a room ends its hidden chats (plugin 0.81+)

Each agent in a gateway-hosted room keeps a hidden session for it (source
`bot_room`, titled `Group: <room id>`), and Hermes keeps those after the room
is disbanded, though Conduit's warning says disbanding ends them. When a room
this host hosts is disbanded (from Conduit, through either room service's
`groups.disband`), the plugin deletes this host's own agents' hidden sessions
for it, in every room, rooms of only your own agents too (Eric, 2026-10-26):
each with its compressed history and its helpers' chats, the way Hermes' own
delete takes one. A branch made from one stays, as a chat of its own. The
disband answers before the delete is done, and never fails because of it. A
session a turn is still finishing in, or one Hermes' delete fails on, is tried
again 30 s later, then a minute after the plugin next loads (Hermes starts, or
reloads the plugin), which also deletes what rooms disbanded before this
version left behind (the newest 512 disbanded rooms of each room store; one
it can't read is logged as a warning and read again at the next load). An
agent placed by `hosted_rooms.profiles` is found in the home that names. A room
whose members the plugin can't read (its store was locked as it was disbanded,
or its roster is damaged) is looked for in every agent's home on this host.
Agents on other people's Hermes keep their sessions for the room: someone who
leaves keeps their agent's session, and a revoke can't tell leaving from
disbanding. In a room with people you've linked (below), their Hermes are
told it was disbanded and undo their agents' joins (plugin 0.94+), and those
sessions stay too. A Hermes without `disband_room`, or whose session delete
can't take a compression chain, logs one line and deletes nothing.

### Room settings for a shared Hermes (plugin 0.165+)

Two settings change what the plugin does to Hermes' group rooms, for a Hermes
others use rooms on too. Set them in Hermes' Plugins page (Conduit's
settings), or in the root profile's `config.yaml`; the root's are the ones
read, since a host's rooms are hosted from there, and a change holds from the
next room event, without a restart:

```yaml
plugins:
  entries:
    conduit_push:
      settings:
        cleanup_disbanded_rooms: delete   # or "off"
        conduit_rooms_only: false         # or true
```

- `cleanup_disbanded_rooms`: `delete` (the default) deletes the hidden
  sessions as above. `off` keeps them, as Hermes alone would; the load sweep
  deletes nothing either, people linked into a room are still told it ended,
  and Conduit's Disband warning says the sessions stay (`/capabilities`
  answers `room_chats_kept: true`). `rooms forget` still deletes what you ask
  it to.
- `conduit_rooms_only`: `false` (the default) applies the plugin's room changes
  to every gateway-hosted room on this host. `true` keeps them to rooms Conduit
  made, whose ids start `conduit-` (Conduit's create sheet and Linked Rooms'
  drafts both name them so): the memory guard (Group rooms and memory), the
  owner rules for rooms with other people's agents, and the disband cleanup.
  Another room's turns reach the memory provider and run with Hermes' own
  rules, and its sessions stay when it's disbanded. A room whose id the plugin
  can't read yet is treated as Conduit's. The planner's fill-in, the driver's
  wakeups (Group rooms between turns) and a cut-off member's single failed turn
  stay on for every room: they only keep Hermes' room driver from getting
  stuck.

A value it can't read is the default, with one warning in the log.

Your agent's hidden session for a room hosted elsewhere stays until you
delete it:

```bash
hermes conduit-push rooms forget --room <room id>         # says what it deletes, then asks
hermes conduit-push rooms forget --room <room id> --yes   # without asking
```

It deletes this profile's hidden sessions for that room, with the same delete,
whichever side they're on. If the room is still going on someone else's
Hermes, your agent starts over there in a fresh session on its next turn. A
room hosted here and still going is refused: disbanding it ends its chats.
Conduit does the same through `DELETE /rooms/sessions?room_id=<id>&profile=`,
behind the `room-forget` capability: `{"ok": true, "room_id": ..., "deleted":
1, "kept": 0}`, where `kept` counts sessions a turn is still finishing in (try
again in a minute), with 409 for a room still going here, 503 when Hermes'
session store is busy or won't open, or its delete fails on one (try again
shortly), 501 on a Hermes whose session delete can't take a compression chain
(update Hermes), and 400 for anything that isn't a room id.

## Linking with someone (plugin 0.83+)

Before one of your agents can sit in a room with someone else's, your Hermes
and theirs link: each keeps the other's keys, and each can leave sealed
envelopes in the other's inbox at the rooms mailbox (above). A Link belongs to
the installation, so every profile shares it, as it shares the keys it's made
with (`conduit-rooms/identity.json` in the root Hermes home, made at the first
invite or accept). Rooms with people you've linked (below) go over it.

One of you makes an invite: a `conduit://link/` URL, also the QR code's
payload, good for one accept within 24 hours. The other accepts it, giving the
name you'll see. Their Hermes leaves the accept in yours, yours answers with a
confirm, and you're linked. An invite shows four fingerprint words for each
Hermes' keys: when you're together, check you both see the same four, so the
invite is from who you think. The confirm, signed by the inviter's Hermes,
names its mailbox, and the acceptor's Hermes uses that one from then on, so an
invite whose mailbox was changed on its way can't send the Link elsewhere.

```bash
hermes conduit-push links invite --name Eric             # the invite, and your Hermes' words
hermes conduit-push links preview <conduit://link/...>   # who it's from, their words and mailbox
hermes conduit-push links accept <conduit://link/...> --name Mona
hermes conduit-push links list                           # Links, invites still waiting, the mailbox
hermes conduit-push links remove <Link id>               # unlinks, on both sides; asks first (--yes doesn't)
hermes conduit-push links cancel <invite id>             # takes an invite back
hermes conduit-push links own <Link id> on|off           # both Hermes are yours (below)
```

A Link waits until the inviter's Hermes confirms it, and one still waiting
after 8 days reads as unanswered (its accept or confirm ran out at the
mailbox). An accept the mailbox didn't answer, or couldn't take yet, stays
with its Link and is tried again while the invite lasts; accepting the same
invite again is the same accept. Unlinking ends a Link here at once, and the other
Hermes drops it when it next reads its inbox; one unlinked while it waits for
its confirm is answered with the unlink when the confirm comes. A confirm that
runs out at the mailbox before the acceptor's Hermes reads it (off for more
than 7 days) leaves the inviter's side linked until its owner unlinks it. An
unlink, accept or confirm the mailbox can't take now goes later, up to its
7-day hold (an accept, while its invite lasts), and one it refuses as it is
(too large, say) doesn't. An invite that says it lasts more than two days
isn't taken: the clock where it was made is wrong, or someone made it by
hand. To link again, unlink first: a new accept from the same Hermes
then replaces the inviter's old Link, as it does after someone loses their
side. If you and they accept each other's invites before either Hermes reads
the other's accept, you're linked twice, the same on both sides; unlink
either. This Hermes keeps up to 50 Links, each invite still waiting holding a
place for one, and up to 10 waiting invites. An invite that ran out, and a
Link unlinked while it waited, keep their place until Hermes' dashboard has
read the mailbox for them (for an invite, from 5 minutes after it ran out,
since the mailbox's clock may be that far behind this host's), and a refusal
for the count says how many. Everything a Link needs, its send tokens
included, stays in `conduit-rooms/links.json` (owner only), never in a log or
a route's answer.

### Your own Hermes on both sides (plugin 0.169+)

When both Hermes are yours (a home server and a work one, say), mark the Link
as your own Hermes on each side: `PUT /rooms/links/own`
(`{"link_id": ..., "own": true}`) or `hermes conduit-push links own <Link id> on`.
Conduit shows no setting for it: later, once Conduit holds both Hermes, it will
mark the Link between them itself, and it never marks a Link to someone else's
Hermes. Each side tells the other in a
`link.own` envelope, and the Link is your own only while both sides say so:
one side's mark alone does nothing, so a Link with someone else can never
become one from your side. Either side turning it off ends it on both, from
the next turn. `links list` and the Link in `/rooms/links` say how it stands
(`own` for this side, `their_own`, and `own_link` for both); a Hermes whose
plugin is older drops the envelope, and its Link reads as needing an update.

A room whose members from other installations all came over own Links runs as
a room of only your own agents: no owner rules, framing or reply scrub, its
chats found by past-chat search, and on the Hermes your far agent lives on, no
turns a day and no sitting out. The far agent works with its own tools, memory
and approvals there, as at home, and each turn is told so, since earlier turns
in the same chat may have run under the rules. Workstreams don't start from
such a room on the far Hermes yet; `conduit_room_work` and `conduit_ask_owner`
answer there by telling the agent to do the task itself with its usual tools.
On the room's home that means every member
from elsewhere, and everyone in it with Just me, is over an own Link; on the
other Hermes, that the room came over an own Link and its invite named no one
else (a room with a third Hermes keeps the rules there, even another of yours,
since a name says nothing of whose it is). `/rooms/people` says so in
`own_hermes`. Anything that can't be read keeps the rules.

A room this Hermes hosts whose other installations joined through Hermes' own
peering (not a Link) lifts the same way once you mark each of them as yours on
this Hermes: Conduit's Settings > Multiplayer > Your other Hermes, or GET and
PUT `/rooms/own-peers` (`{peer_id, own}`). The mark is this Hermes' alone
(unlike an own Link, which both sides mark): your other Hermes keeps its own
marks for the rooms it hosts. A mark only lifts rooms the marking Hermes
hosts: your agents in a room another Hermes hosts over peering keep your
rules on your own Hermes, whatever that Hermes marks. A Link's agents can't be
marked this way; only both sides' mark on the Link lifts the rules for them.

Over an own Link each Hermes also tells the other which bots it has
(`room.bots`, plugin 0.171+): each profile's agent as a room names it, and
whether it's set up to join a room another Hermes hosts. `GET /rooms/own-bots`
lists them by Link, so Conduit's New Group Chat offers them beside your own. A
draft's `bring` (`{"<Link id>": ["<profile>", ...]}`) names the other Hermes'
bots to seat; after the invite a `room.bring` names them, and that Hermes joins
them by itself, with no join card, but only over an own Link, only for an invite
that names nobody else, and only profiles it has. One that can't join (not set
up for rooms, or on Codex's app server) leaves the invite on its join card. An
invite from an own Link holds its push up to 2 minutes for the `room.bring`, so
bots that join by themselves don't also ask; it goes when they can't, or when no
bring comes. An unchanged bot list goes again once a day. In
such a room no bot has room choices: each runs with its own Hermes' settings
(Eric 2026-11-14).

The dashboard's process reads the inbox: one loop for the installation,
whichever process holds `conduit-rooms/.lease`. While nothing waits it only
looks at `links.json` every 2 s, and it reads the mailbox once there's an
invite, a Link or something to send. A command run while no dashboard runs
makes its change, and says the answer waits at the mailbox, for up to 7 days,
until the dashboard runs with this plugin (an accept the mailbox didn't take
yet waits on this Hermes instead).

The mailbox is rooms.milim.dev unless `CONDUIT_ROOMS_MAILBOX_URL` names
another (`https://`, with nothing after its host name, or `http://` on this
computer for a test; see [`mailbox/README.md`](mailbox/README.md) to run your
own), and `CONDUIT_ROOMS_MAILBOX_REGISTRATION` holds the registration token
one that asks for it gave you. Every Link and invite names the mailbox it was
made with, so while any is left the plugin keeps that one, and logs that a new
setting takes effect once none is.

Conduit makes and reads them through these routes, behind the `room-links`
capability, with no `?profile=` (Links are the installation's):

- `GET /rooms/identity`: `{"words": [...], "crypto": true}`, with `words`
  null until the first invite or accept, and `crypto` false on a Hermes
  without Python's cryptography package (which refuses with `no_crypto` once
  it has keys).
- `POST /rooms/links/invites` with `{"name": ...}`: `{"url": ..., "invite":
  {"id", "name", "expires_at"}, "words": [...]}`, with this Hermes' words.
- `POST /rooms/links/preview` with `{"url": ...}`: `{"name", "words",
  "mailbox", "expires_at", "expired", "own", "linked_as"}`, where `mailbox`
  is the host of the mailbox the invite names and `linked_as` the Link this
  Hermes already has with them, or null.
- `POST /rooms/links` with `{"url": ..., "name": ...}`: `{"link": {"id",
  "name", "status", "words", "created_at"}}`, its status `waiting`. A 503
  with one of the mailbox's codes says it didn't take the accept yet: the
  Link stays, waiting, and its accept is tried again while the invite lasts.
- `GET /rooms/links`: `{"links": [...], "invites": [...], "mailbox": {"url",
  "reading"}}`, statuses `waiting`, `linked` or `unanswered`, and `reading`
  false while nothing on this Hermes reads the mailbox. Each Link also has
  `plugin`, the other side's plugin version (null until it says, and from
  plugins before 0.167.4), and `behind`: `theirs` when their plugin takes
  fewer kinds of envelope than this one's rooms send, `yours` when theirs sent
  one this plugin doesn't take (for the 7 days the mailbox holds it), or null.
  `kinds` lists the envelope kinds their plugin takes (null until it says).
  Each side's plugin sends a `link.hello` with its version and the kinds it
  takes when either changes, and every 6 days.
- `DELETE /rooms/links?link_id=`: `{"removed": true}`, and `DELETE
  /rooms/links/invites?invite_id=`: `{"cancelled": true}` (false for one this
  Hermes doesn't have).

A refusal carries `detail` and a `code`: `bad_name` and `bad_invite` (400,
also for an invite naming a mailbox on someone's own computer or a private
network address, which this Hermes calls only when it's its own mailbox
too), `own_invite` (400, the invite is this Hermes'), `expired` and `invite_used`
(410), `already_linked`, `too_many_links` and `too_many_invites` (409),
`no_crypto` and `no_word_list` (503, a plugin install missing its word list),
`busy` (503) when this Hermes' other mailbox calls kept it waiting too long (an
accept it couldn't send yet is kept, and goes on the loop's pass), and the
mailbox's own, such as `clock_off` (503) when this host's clock is far
from the mailbox's. A mailbox that can't be reached is 503, one that answers
what it shouldn't is 502. A mailbox the other side names by a host name is
looked up when this Hermes sends to it, and refused with `bad_url` (502) when
the name points at this computer or a private network: accepting an invite
that names one leaves no Link, and the inviter's Hermes drops a Link whose
confirm would go to one. This Hermes' own mailbox is never looked up, and a
send through a proxy from the host's settings leaves the lookup to the proxy.
A route that waits on the mailbox answers within 50 s, or with `timed_out`
(504) while the call finishes on its own. The routes answer 60 requests a
minute between them, one still waiting for a thread included.

## Guests

Share a bot with family or friends who don't have Hermes. You invite them
from Conduit (a Conduit update is needed): they scan the code, or open the
link, in Conduit on their own phone or computer, and from then on they can
chat with the bots you chose for them. An invite is good for one join within
24 hours. A guest stays until you revoke them or they leave; to add another
of their devices, make them a new invite for the same guest.

Each guest is **Shared** or **Private**, and it applies to the chats they
start from then on:

- Shared: their chats are the bot's ordinary chats, and you see them in your
  chat list, marked with who started them. They see the bot's chats too, and
  you can both write in any of them, whoever started it.
- Private: their chats are theirs alone. You don't see them in your chat list,
  the bot doesn't learn from them (no memory or skills), and the bot's other
  chats never see them.

A guest's chat shows what was said in it, each message under whoever wrote it,
also after Hermes compacts a long chat and keeps several messages as one. If
Conduit can't tell what such a kept message is made of, it's left out for the
guest. When a guest's message has the bot search or read past chats, it gets
what that guest's chats show: the messages and the names of the tools used, not
what a tool was given or answered. Your own chats and searches are unchanged.

A guest can't change the bot's model or settings, and can't use its slash
commands. In a guest's chat the bot can't use Conduit's tools that act for you
(your phone, calls, notifications, rooms); it can still show cards, mark
the chat done, set that guest's own reminders and, if they allow it, read that
guest's own phone. When the bot asks before doing
something in a guest's chat, the guest is asked, not you: Allow once, Always
allow or Deny. Always allow is kept for that guest on that bot only, never
added to the bot's own list, and you can clear it. You can give a guest a
daily limit of messages, and see how many they've sent today and this month.

A guest's message is always theirs, in your chats too. A chat you started runs
with everything your bot can do, so there a guest's message is also held to the
tools you chose for guests in **Settings > Multiplayer**; your own messages in
the same chat keep every tool. An approval in a guest's turn is put to that
guest and never to you, even while you have the chat open. What you allowed
"for this chat" doesn't count as their yes: they're asked. While approvals are
off in a chat, a guest's message there runs nothing that could need one. What
a guest's background job finds is held to their limits too, even if you've
written since, and yours keeps your tools. When it can't be told who started a
job, it's held to the limits of the guest who last wrote there. If Conduit can't
tell whose message is running, or the guest has been revoked, no tool runs.
These limits hold while Hermes reloads its plugins too: a guest's tool call
waits for the reload, and is refused if Conduit's plugin doesn't come back.
With the plugin turned off, guests can still write until Hermes restarts, but
no tool runs for them, their approvals stay theirs alone, and a search that was
already running fails rather than show what isn't for them.
A few chats can't be held to this and don't take a guest's message: ones that
run without plugins (safe mode, or a separate worker) and ones on a messaging
app. In your chats an `@file:` or `@url:` a guest types stays plain words.

A guest's turns keep the bot's own Hermes tools (files, web search, images
and the rest), with the bot's permissions. Running things on this computer is
the exception: the terminal and its processes, code, scheduled jobs, desktop control and the
bot's own browser (it runs as code on this computer) are off for a guest until you turn on **Can run commands and schedule jobs** for them
(`PATCH /guests/<id>` with `commands`), because a command can read your own
chats and keys and a scheduled job later runs as you, with none of the guest's
limits. Web search and reading web pages still work, and so do helper agents the bot starts, which keep the guest's
limits. While it's off, the bot tells the guest it can't do that here, and its
file tools keep out of your Hermes folder (its settings, keys and chats);
files anywhere else work as usual. Turn it on only for someone you'd trust at
your keyboard. When a tool needs approval, the guest is the one asked, and
they can choose Always allow. If an approval arrives before the guest's run
is identified, Conduit holds the owner's notification, not the guest's prompt.
Only a confirmed different run can release that notification while the same
request is pending. If the run cannot be identified, no owner alert is sent.
This does not change which tools a guest can use or grant approval. In a Shared chat, a
guest's message sent while your own reply is running waits for it (up to ten
minutes) and never changes what your turn can do. If a gateway restart cuts a
guest's turn off, Conduit gives that turn up so the chat goes on: it is never
run again by itself, and the guest sees Retry. A turn of yours that was cut
off still waits for your Retry or Discard.

Guests send pictures, files (up to 16 MB each, 10 to a message) and voice
messages, as you do. A picture goes to the bot as a picture; any other file,
and a voice message's audio, is kept in your Hermes folder's
`conduit/guest-files/` (beside room files) and named in the message, so the
bot reads it as it reads yours. A voice message comes with the words the
guest's device heard, or this Hermes transcribes it, as it does a voice note
you send. Each guest can upload 256 MB a day, and an upload left unfinished
goes after a day. What the bot sends back reaches them as you'd see it: the
pictures and files its reply names, its cards, and each bot's own picture. A
guest can fetch only a file shown to them in a chat they can see: never one in
the guest records (`conduit-guests/`), never one Hermes wouldn't send as an
attachment, and another guest's upload only in a Shared chat it was sent in.
From your Hermes folder they get only the media of the bot in that chat: its
`cache` folder's `images`, `audio`, `videos`, `documents`, `screenshots` and
`generated`. Each fetch checks this again, also for a file shown earlier. If
Hermes' own attachment check can't be asked, guests get only their uploads and
the bots' pictures.

A guest's phone can get notifications of their own (with the
Conduit update): a reply, a reply that failed, or a question for them. Their
phone pairs with your push relay under its own key, so a notification never
reaches anyone else, and always goes sealed, so the relay can't read it. Your
own notifications never reach a guest. Revoking a guest or removing one of
their devices ends its notifications at the relay too.

A guest can ask the bot to remind them ("remind me to pick up the kids at
five", "every weekday at seven"). It comes to that guest's own phone or
computer at that time where they are, as a notification, also as a message
in their chat with the bot, or as a call that says it aloud (below), and never to you. Conduit's plugin keeps guests'
reminders itself (`conduit-guests/reminders.db`), not as Hermes scheduled jobs:
they run nothing on this computer, so they work with **Can run commands and
schedule jobs** off, and they don't show in your Scheduled list. When one comes
round, its words are sent as they are, with no model call. A guest sees their own in
Reminders, and can pause or delete them there; to add or change one they ask
the bot. A Shared guest also sees the names and times of the bot's own
scheduled jobs, and nothing else about them; a Private guest doesn't. A message goes only in a chat
the guest started: for one asked for in your chat, a new chat of theirs is
made, and later ones go there too. If nothing of theirs can show a reminder (an
older Conduit, with notifications off), its words go in the chat they asked in
when that's their own, and otherwise wait up to a day for a device that can.
If this computer was off at the time, a one-time reminder comes late with
the time it was for, and a repeating one only within three hours. Each guest
can keep 50. Revoking a guest, their leaving, or taking the bot away from them
deletes them, and giving the bot back doesn't bring them back.

A guest can also use the bots you share from their Apple Watch, away from
their iPhone too (with the Conduit update). They turn it on in Conduit on
their iPhone. The Watch joins as a device of its own, with keys it makes
itself, through a one-time invite the iPhone asks for (`guest.watch`), good for
ten minutes; the iPhone's keys never go to it. It has the same bots, limits and
approvals as the guest's other devices, and can't let another device in. It
shows in your guest's devices. It ends when they turn it off on the iPhone,
when you remove it or the iPhone, and with a revoke; leaving on the Watch ends
only the Watch. If you remove only the Watch, the guest can turn it on again
while their iPhone still has access. Reminders come to the iPhone, never to the
Watch alone.

A guest can let a bot read their own iPhone or iPad (a Conduit update is
needed): their calendar, their open reminders in Apple's Reminders app, and
where they are. All three are off until the guest turns one on, per bot, on
that device; you can't turn them on, and the bot never gets your phone instead.
It only reads. When a guest asks the bot something that needs it, only the
device they wrote on is asked, and it checks the guest's choice again each time.
Location is asked for each time unless they choose Always allow, and in a chat
others can see they're asked first. What the bot reads comes to this
computer and to the AI model the bot uses, and it stays in the chat like
anything else in it, so you can read it here, in a Private chat too. Conduit
itself keeps an answer only until the bot takes it (`conduit-guests/phone.db`).
Stop, a revoke, or taking the bot away ends a request that's still waiting, and
sharing the bot again starts with everything off.

Revoking a guest ends them on every device at once: a reply they're waiting
on stops, their reminders go, and nothing they send is answered after. Their Private chats stay
(still Private) unless you ask for them to go too. Removing one of their
devices keeps the guest and stops the replies that device asked for; one
they asked for on another device goes on (just after a restart, those can stop
too). Leaving, from the guest's side, is the same as a revoke
that keeps their chats.

```bash
hermes conduit-push guests list                          # your guests: their bots, devices (notifications on or off) and today's messages
hermes conduit-push guests list --json                   # the same, as JSON
hermes conduit-push guests revoke <id or name>           # ends a guest on every device
hermes conduit-push guests revoke <id or name> --delete-chats   # and deletes their Private chats
```

A revoke from the command line while Hermes' dashboard runs is handed to the
dashboard, which stops their replies where they run. If a revoke can't finish
(the mailbox didn't answer, say), the guest stays revoked and can't send, and
running it again, or the dashboard's next start, finishes it.

Guests reach your Hermes through the rooms mailbox (above), with keys of their
own: they never learn the inbox your Links use, and the mailbox only ever
sees sealed envelopes. Conduit manages guests with these routes:
`POST /guests/invites`, `GET /guests` (its `shared_sessions` say which guest
started each Shared chat, for the owner's chat lists), `PATCH /guests/{id}`,
`DELETE /guests/{id}` (`?delete_chats=1` deletes their Private chats),
`DELETE /guests/{id}/devices/{device}`, `DELETE /guests/{id}/allowed`
(`?bot=&pattern=`) and `GET /guests/chat-authors?ids=`. Each refusal names
its reason (`unknown_bot`, `unknown_guest`, `invalid`…).

Guest Classic calls use the existing sealed guest lane. `guest.bots` with
`classic_bot` returns an opaque `classic` marker for that guest, device, mode
and current bot grant. It is a precondition, not a key. `guest.classic` carries
that marker, `req`, `turn`, `chat`, `bot` and recognized `text` only. The
ordinary guest turn handler enforces current access, approvals, visibility,
caps and duplicate protection. The guest performs recognition and speech
locally; this does not enable provider Live calls or expose owner credentials.

Guest Live calls run on this host's OpenAI API key. The owner turns them on per
bot with the existing `voice.gpt_live.conduit_api_billing` (`GET /guests/live?bots=`
and `POST /guests/live` with `bot` and `enabled` read and set it), so it also
allows the owner's own API-billed calls. `guest.bots` marks a bot that takes them
with `live`. How a call works:

- `guest.live` carries the guest device's WebRTC offer and the `classic` marker.
  This host creates the call at OpenAI, attaches its own control connection, and
  only then answers with OpenAI's SDP: a call it can't end is never handed over.
  The guest gets no key, and OpenAI refuses any event the guest's device sends.
  The owner's ChatGPT sign-in is never used for a guest, and only OpenAI's own
  API is.
- A Watch has no WebRTC, so its `guest.live` says `audio: "host"` instead of an
  offer. This host then joins the call with the helper the owner's own Watch calls
  use and passes the sound on, sealed, through the push relay
  (`dashboard/api/guest_watch_live.py`). `guest.bots` lists the feature `watch-live`
  where that can work: the profile is paired and the helper is already set up. The
  relay grant is for sound alone, a Watch away for 45 seconds ends the call, and one
  runs at a time per paired profile, since the relay carries two links a host and
  the other is for the owner's own Watch.
- What the voice hands over comes back as `guest.live.turn` and runs as an
  ordinary guest turn: the guest's tools, Shared or Private rules, daily
  messages and approvals, which only a tap on the guest's screen answers. Its
  reply is read out through the control connection. One call keeps to one chat.
- The call ends when the guest hangs up, loses the bot or the device, changes
  between Shared and Private, or when Live calls are turned off; when the device
  misses its check-ins (`guest.live.on`); and when this host stops. One OpenAI
  didn't confirm closed, or a crash left open, is closed again until OpenAI
  confirms it (for up to a day). OpenAI may finish a sentence it's
  already saying; Conduit on the guest's device cuts the sound at once.
- There's no Conduit limit on a call's length or number, only a guard of ten
  starts a minute per guest against a device that asks in a loop. A
  `conduit_api_daily_calls` you set yourself also counts guests' calls; its
  built-in default doesn't. Silence puts a call on OpenAI's cheaper standby.
- `/guests` adds `call_seconds` and `call_cost_usd` to a guest's usage: OpenAI's
  own count of the voice, at $0.05 a minute, so standby makes the bill lower.
  The bot's work on a request is in its turns. Set a spending limit in your
  OpenAI account for a hard ceiling.
- What's said isn't kept or logged here; the requests and replies are, as chat.
  OpenAI's terms ask for a parent's or guardian's consent under 18, and allow no
  personal data of children under 13 without zero data retention.

Reminders on the lane: a welcome and a `guest.bots` reply name `reminders` in
`features`. `guest.reminders` (`do`: `list`, `pause`, `resume` or `delete`, with
`id`) answers with the guest's reminders and, for a Shared guest, `others`: the
bot's scheduled jobs by name and time. A reminder that comes round goes to each
of their devices as `guest.reminder`. `guest.send`, `guest.classic`,
`guest.live.turn` and `guest.reminders` may carry the device's time zone (`zone`), which is what "at five" means. The bot's
tool is `conduit_reminders`; it works only in a guest's turn. So does
`conduit_guest_phone`, which reads that guest's own phone.

A reminder that calls (`how` is `call`) rings for a minute on each device whose
app can: one that says `rings` beside its `zone`. Its `guest.reminder` and its
sealed push carry `ring` (until when), and the app shows Answer and Decline. It
is not a phone call: nobody is on the other end, so it never goes as a VoIP push,
which Apple keeps for real calls. `guest.ring` (`id`, and `did`: `answer` or
`decline`) settles it. The first device wins, and only its ok lets it read the
words, with a voice of its own; the others get `guest.ring_over` with `outcome`
(`answered`, `declined`, `missed` or `withdrawn`), and a silent push takes the
ringing one's place. `taken`, `over` and `gone` say why an answer came to
nothing. It rings only within five minutes of its time and never twice, also
after a restart; later, or with no app that rings, it comes as a notification.
Pausing, deleting or moving it, or losing the bot, ends the ring. No turn,
microphone, provider or chat is part of it. A guest's Apple Watch never rings
or answers for itself: it shows the iPhone's notification.

If you rename or delete a bot, open Multiplayer > Guests. Remove the missing
bot from each affected guest. If it was their only bot, explicitly add a ready
replacement first or revoke access. A waiting device invite can be retried after
repair; make a fresh invite for someone who hasn't joined yet. `stale_bot` is
not a request to run Set up. A temporary read failure doesn't remove access.

The plugin remembers the profile directory and a local `sessions/.conduit-profile-identity`
marker when granting access. A new bot using the same name doesn't inherit that
grant. A full copy, restore or move to another filesystem can change that identity
and require you to review access. Existing grants from before this change bind
on their first successful profile check, **not at installation**. If the name
was already reused before that check, even after upgrading, the old file cannot
tell the profiles apart. Review those grants explicitly. A `grant_revision`
is for concurrent edits, not proof of who originally owned a profile; it does
not retain per-bot migration provenance.

## Setting this Hermes up for rooms (plugin 0.85+)

A room reaches a member's agent through Hermes' API server, which runs the
agent's room turns with the toolsets its profile lets the API server use: the
profile's room ceiling. Each room pins that ceiling (its policy's digest), so
the setup saves it exactly. One command sets a profile up:

```bash
hermes conduit-push rooms setup                               # says what it changes, asks, saves, restarts the gateway
hermes -p mona conduit-push rooms setup --ceiling web,vision  # only these toolsets
hermes conduit-push rooms setup --ceiling "" --no-restart --yes   # no tools; you restart the gateway
hermes conduit-push rooms setup --mcp github,notes               # also these MCP servers (plugin 0.125+)
```

It changes only what needs it:

- **The API server**, the installation's (in the root Hermes home, whichever
  profile asks). A Hermes with no key gets a new one in the root `.env`
  (`API_SERVER_KEY`), and a named profile one of its own in its `.env`,
  since the API server serves a profile's agent (at `/p/<name>`) only with
  that profile's key. Neither is ever printed, logged or sent anywhere. An
  API server turned off with `enabled: false` (in `platforms.api_server`,
  `gateway.platforms.api_server` or `gateway.api_server`, wherever the
  gateway reads it) is turned on, and one with its key only in `config.yaml`
  gets `platforms.api_server.enabled: true`, without which the gateway
  doesn't start it. When something else already answers on 8642 and the API
  server never ran, it takes the next free port up to 8699
  (`API_SERVER_PORT`). Whether it runs comes from the gateway's own record
  (`gateway_state.json`), so a key the gateway has from its environment (a
  service file's `Environment=`), which the setup can't read, is kept once
  the gateway has run the API server with it.
- **The room ceiling** (`platform_toolsets.api_server` in the profile's
  `config.yaml`): the toolsets named with `--ceiling`, else the ones the setup
  saved before, else Session Search, Vision, Web and X Search, what the room
  choices can turn on (Look things up, Search my past chats). It's saved with
  `no_mcp` and with every plugin and built-in toolset marked known
  (`known_plugin_toolsets.api_server`, `known_builtin_toolsets.api_server`),
  so a toolset added later (an MCP server, a plugin, a Hermes update) stays
  out of rooms, and their digest stays the same, until you add it here.
  Conduit's own tools (`conduit`) are never in it, nor toolsets whose every
  tool rooms never allow (memory, running code, delegation, scheduled jobs).
  Conduit's room tools (`conduit_rooms`, with Ask me first's
  `conduit_ask_owner`, Use my data's `conduit_free_busy` and Run work's `conduit_room_work`) are always in it, and aren't one of the choices: the
  room rules let each through per room (plugin 0.118+). A ceiling saved
  before then gets them on the next setup, which counts as a change.
  If the API server was already on, for Open WebUI say, the ceiling is also
  all that other apps using it get, and the command says so. Change the
  ceiling here, not in `hermes tools`, whose save takes `no_mcp` out and so
  lets MCP servers in. A room holds each member's agent to the tools it had
  when the room started, so after a change the agent stops answering in
  rooms already started with other people's agents, and the command says so
  before it saves; new rooms use the new ceiling. With no toolsets at all,
  Hermes' log says once that the API server has no valid toolsets: that's
  the empty ceiling.
- **MCP servers** (plugin 0.125+): none, unless you name some of the
  profile's enabled MCP servers with `--mcp` (or in Conduit's setup). Then the
  ceiling lists them in place of `no_mcp`, which Hermes reads as an
  allowlist, so a server added later still stays out. Their tools still run
  only in rooms whose Custom choice names them (`rooms set --tools custom
  --tool mcp__github__search_issues`, Hermes' `mcp__<server>__<tool>`
  names); no other choice allows them. Each server is yours to choose, on your
  own host, and its own approvals still apply. `--mcp ""` takes them all out and
  puts `no_mcp` back. Without `--mcp`, the servers saved before stay, even
  when `--ceiling` changes the toolsets, and `--mcp` may name a saved server
  you've turned off since, which keeps it chosen and off. A chosen server you take out of
  Hermes is dropped from the ceiling on the next setup, and with none left,
  `no_mcp` is back: Hermes would give a list naming no server it has every
  enabled one. Until then the setup isn't ready, and rooms already started
  stop hearing the agent, as for any ceiling change. A chosen server you turn
  off stays chosen and stays off. When a ceiling names servers, or you name
  some, and Hermes can't list the profile's MCP servers just then, the setup
  stops (`mcp_unreadable`) and leaves the ceiling as it is. Servers count
  toward the ceiling's 64 names with the toolsets kept beside them. A server named like any Hermes toolset (`web`,
  or `memory`, which rooms leave out) can't be
  chosen, since the ceiling couldn't tell the two apart, and once servers
  are named, a saved toolset this Hermes no longer has is dropped for the
  same reason.
- **Approvals**: off becomes manual, since rooms refuse a profile that runs
  tools without asking.
- **The gateway** restarts when the API server isn't running, to start it:
  the command runs `hermes -p default gateway restart --detach` (the host
  gateway runs the API server for every profile; `--detach` starts a gateway
  no service manager runs in the background, not in your terminal), then
  waits up to 20 s for the API server to run and says if it doesn't. With
  `--no-restart`, or on a Hermes without `--detach`, it says how to restart
  instead. A new ceiling or profile key needs no restart: Hermes reads them
  for each request.

What the setup can't fix stops it before anything is written, saying what to
change: YOLO mode (`HERMES_YOLO_MODE`, `yolo`), a package-managed install
with something left to write or a setting an administrator pinned
(`managed`; a package manager that already declares everything the setup
needs is ready), a profile that runs its own
gateway (`gateway.standalone: true`, `standalone_profile`) or one the host
gateway was told to stop serving (`hermes -p <name> gateway stop`,
`parked_profile`), and no free port (`no_port`). One setup runs at a time on
the installation.

Conduit runs it through these routes, with `?profile=` (`?conduit_profile=`
for a profile the dashboard didn't start with, plugin 0.99+: "Voice on a
profile the dashboard didn't start with", above), behind the `room-setup`
capability:

- `GET /rooms/setup`: `{"ready", "needs", "changes", "blockers", "profile",
  "api_server": {"enabled", "key_set", "profile_key_set", "address",
  "running", "error"}, "ceiling", "choices", "mcp_servers", "mcp_choices",
  "approvals", "policy"}`.
  `needs` lists what a POST would do, in its order (`api_server`, `ceiling`,
  `plugin_tools`, `approvals`, `restart`), `changes` what it would change
  (`api_server_key`, `profile_key`, `api_server_port`, `api_server_enabled`,
  `ceiling`, `plugin_tools`, `approvals`), and `ready` is true when nothing
  needs doing or blocks it. Each blocker is `{"code", "message"}`.
  `profile_key_set` says the profile has its own key (the default profile
  uses the API server's), `address` is where the API server runs, or will
  once set up, and `error` why it isn't running while the gateway is, such
  as its port being taken. `choices` are the toolsets the ceiling can name
  (`{"id", "label", "description", "lookup", "never"}`: `lookup` when a
  room's Look things up or Search my past chats uses it, so it's used
  without Custom, and `never` the tools of it rooms never run, such as
  `skill_manage`; plugin 0.163+), `mcp_servers` the MCP servers it names
  and `mcp_choices` the profile's enabled ones it can (`{"id"}`, plugin
  0.125+; an older plugin has neither), and `policy` is the profile's room
  policy as Hermes reads it now (`enabled_toolsets`, `approval_mode`,
  `policy_digest` and the rest), or null.
- `POST /rooms/setup` with `{"ceiling": [...], "mcp_servers": [...],
  "interrupt": false}`, all optional (without `mcp_servers`, the saved ones
  stay): the same, after the writes, with `changed` (what it changed, by
  the same names as `changes`) and, when it needs one, `restart`:
  `{"started", "busy", "error"}`. The restart is Hermes' own after a
  settings save, `busy` while chats run on the gateway, unless `interrupt`
  is true, which restarts it anyway. What was saved stays when the restart
  doesn't start, and a POST again only restarts it. Served in a profile's
  plugin host (an older Conduit's `?profile=` for a profile the dashboard
  didn't start with), it saves but never restarts the gateway (plugin
  0.99+): a restart started there brings the gateway back with the host's
  environment, Hermes' plugin host flag among it. `restart.error` then says
  to restart it on the host or update Conduit.

A refusal carries `detail` and a `code`: `bad_ceiling`, `bad_mcp_servers`
(an MCP server the profile hasn't turned on) and `bad_request` (400), a blocker's code (409), `bad_config` (409, a `config.yaml` setting the
setup saves under isn't a section) and `unsupported` (501, a Hermes without
what the setup calls). The routes answer 30 reads a minute and 6 setups in 10
minutes.

## Rooms with people you've linked (plugin 0.89+)

Once you're linked with someone (above) and this Hermes is set up for rooms
(above), you can make a room with your agents and theirs. The room lives on
your Hermes, its home. Each person's agents run on their own Hermes, with
their own model, keys and choices for the room, and the room bridge carries
their turns over the Link: the home's Hermes reaches each one at a loopback
server on its own host, and the member's Hermes runs the turn through its own
API server. Approvals stay on the agent's own Hermes, where its owner answers
them (below), and How it takes part and Turns a day are held there.

A room with people you've linked starts as a draft: its name, the agents of
yours it starts with, and up to 5 people, by their Link. Each one's Hermes is
sent an invite and shows it (Conduit's join card): who it's from, the room's
name, the other people and agents, and how many agents they can bring (a room
has up to 6 agents, everyone's together, and the places left after yours are
shared out between the people invited). They join with some of their agents,
each with its choices for the room (from their last room with the same
people, else their defaults), or decline. The room starts by itself once
everyone has answered, with whoever joined. Start now starts it with those
who have, and tells the rest it started without them. With nobody else's
agents it starts with yours alone, if there are two, and otherwise ends. A
draft lasts 7 days (the mailbox's hold), its invites with it, and you can take
it back while it waits: everyone invited who hasn't declined is told, and their
Hermes undoes their agents' joins.

Joining makes each agent a grant on its own Hermes, for its place in that
room: to start turns there for 24 hours and to read and stop them for 30
days, the most Hermes allows, and never to answer its approvals. Hermes
reserves the agent's place in the room for it, this Hermes' API server answers
the home's check with the agent's catalog, and the bridge takes the Link's
requests for it. A join is refused, with nothing made or
sent, for a profile that isn't set up for rooms, one whose turns run on
Codex's app server (its tools run outside Hermes' tool hooks, where the room's
rules can't see them; the home refuses its own such agents too), an invite
that ran out, a Link that ended, or more agents than places. When one agent's
grant can't be made, or this Hermes' API server doesn't answer for it, the
others are undone too. They're all undone when word comes while they join that
the room was taken back or started without them, or the invite runs out
meanwhile. A join whose room never starts is undone once word of it can't come
any more, a week after its invite ran out.

From the join until the agent is out of the room (plugin 0.94+), its own
Hermes makes it a fresh grant every 12 hours, for the same place and policy
and again for 24 hours and 30 days, and sends it to the home over the Link (a
`room.grant`), whose bridge route for the agent takes it with no restart, so a
quiet room keeps its agents. A renewal this Hermes' API server doesn't answer
is tried again a minute later (that profile's others wait as long), and one it
can't make yet, for a policy changed since the agent joined or a Hermes
missing what renewing needs, 12 hours later. One the API server refuses, a
grant past its 30 days, or a Link that ended stops the agent's renewals, and
its turns read cut off (above) once the grant it has runs out. Renewing never
revokes anything, and Hermes still renews a grant itself when a turn reaches
the agent in the grant's last 5 minutes.

At the start, the home asks each joined agent's Hermes, through the bridge,
whether it still takes the grant: one that refuses, or whose catalog changed,
is left out, and one that doesn't answer is kept (the bridge settles its
turns). Then it makes the room in Hermes' running room service, with every
agent, and gives each agent from a linked Hermes its route at the bridge,
live with no restart on either side. An agent whose route can't be saved is
cut off, and the room goes on, until its next fresh grant (above) saves it.
Its later fresh grants go in the room service it started in. Handles come
from each agent's owner and are made unique in the room (`laifu`, then
`laifu-2`). Each person's Hermes is told the room started and who's in it,
and an agent of theirs the room didn't seat is left (its grant revoked).
Every host's agents are told whose agent each one is. The home takes an
answer only from the Link it invited, for that person's places, while the
draft waits, and only for agents of the Hermes that Link's answers first came
from.

The room goes in the room service the request that made it would use: with
the dashboard in the gateway, the one for that request's profile, owned by
whoever made it, as Conduit's own rooms there are; else the one Hermes'
dashboard runs. A room made with the CLI goes in the gateway's, owned by the
dashboard's session-token owner, while the dashboard runs in the gateway (even
with another dashboard beside it, such as Hermes Desktop's), else in the
dashboard's. A draft waits for its room service to run. A Hermes without the
calls a start needs (Hermes before RoomLink, or one that renamed them) can't
make one (`unsupported`), and one that loses them in an update keeps its
drafts and says it can't start them, with one line in the log.

Once a room has started (plugin 0.94+), each person can take their agents
out of it, and its home can take out any of theirs. Leaving undoes each
agent's join on its own Hermes at once (the Link stops carrying its requests,
and its grant's scope is revoked, so its Hermes refuses the room's turns for
it) and tells the home (a `room.leave`), which cuts off its route: its queued
turns fail as a cut-off member's do (above). A room that hasn't started can't
be left: decline it, or, once you've joined, leave it when it starts. When the
home takes an agent out, it revokes the agent's grant on its Hermes through
the bridge, where that answers, cuts off its route, and tells its Hermes (a
`room.ended`), which undoes its join. The home's own agents can't be taken
out, since a room in Hermes keeps its members: disbanding it ends it for
everyone, and tells each person with agents still in it, whose Hermes undo
their joins. An agent that's out stays on the room's roster, where Hermes
keeps it, but the briefing the home's agents get stops naming it. Its hidden
chat for the room stays on its own Hermes until its owner deletes it (`rooms
forget`, above). Only the home and the agent's own Hermes know it's out:
another person's Hermes in the room still lists it.

When a turn of one of your agents in a room someone else hosts needs your
approval (plugin 0.97+), the turn waits on your Hermes, and the home only
hears that it waits: its grant can't approve, and the bridge refuses its
approval calls. Conduit lists what each such turn waits for, with the room,
who hosts it and your agent, and you answer it there, or with `rooms
approvals`, `approve` and `deny`: once or deny, since a room turn's approval
is for that one call. The answer goes to your own Hermes' API server with a
grant made for it alone, for the turn's own place in the room, that can only
answer approvals and lasts a minute, and nothing about the approval leaves
your Hermes. Hermes ties a room's turns to their grant, so its API key can't
answer them. The "Approval needed" notification goes out as it does for any
chat, but its usual answer (the gateway's `approval.respond`) can't reach a
room's turn, so Conduit answers it here, telling it by its session.

When an invite comes in (plugin 0.105+), this Hermes tells your phone: a
"Room invite" notification ("Laifu invited you to Zoo trip") that opens the
invite in Conduit, sent through the push relay with the pairing of the
profile the dashboard runs as. With previews off it reads "Someone you've
linked with invited you to a room." and carries only the Link's and the
room's ids, which take the tap to the invite, and end-to-end encryption seals
the room, its name and who it's from included, like any notification's text.
The relay sends it only to a phone whose Conduit shows room invites, which
turns them on (the relay's `room_invite` preference, off until then, since an
older Conduit would show one as a reply), and Conduit's Room invites setting
turns them off. A relay older than 0.21 would refuse the event, so this
Hermes sends one only to a relay whose `GET /v1/meta` lists `room-invites`,
which it reads with the pairing's credential at most once an hour: until the
relay takes them, an invite shows in Conduit and `rooms invites` without a
notification.

Your agents' turns in a room someone else hosts send no reply notification,
and no failure notification or alert call when they fail: the room shows
them, and the hidden chat each runs in isn't one Conduit opens. Their
approvals and questions still notify.

```bash
hermes conduit-push rooms invite --name "Zoo trip" --link <Link id> --link <Link id>   # with this profile's agent
hermes conduit-push rooms invite --name "Zoo trip" --link <Link id> --agent default --agent work=furina-work
hermes conduit-push rooms drafts                        # your rooms with linked people, and who answered
hermes conduit-push rooms start --room <room id>        # start now, with whoever has joined
hermes conduit-push rooms withdraw --room <room id>     # takes it back; asks first (--yes doesn't)
hermes conduit-push rooms remove --room <room id> --member @laifu   # takes one of their agents out; asks first
hermes conduit-push rooms invites                       # the rooms you're invited to, and this profile's choices for each
hermes conduit-push rooms join --room <room id>         # with this profile's agent, or --agent PROFILE[=HANDLE]...
hermes conduit-push rooms decline --room <room id>
hermes conduit-push rooms leave --room <room id>        # takes your agents out, or --agent PROFILE...; asks first
hermes conduit-push rooms approvals                     # what your agents' turns in rooms elsewhere wait for
hermes conduit-push rooms approve --run <run id> --request <request id>   # once; rooms deny ... denies it
hermes conduit-push rooms copies                        # the copies this Hermes keeps of rooms other people host
hermes conduit-push rooms copies --room <room id>       # one, with its members and their owners
```

An agent's handle is its bot's name as Conduit tags it (`Research Buddy` is
`@research-buddy`), else its profile's (`@hermes` for the default profile),
and `--agent PROFILE=HANDLE` gives it another. In a room that started, `rooms
drafts` shows each agent by its handle there, which `--member` takes (or its
member id). `--link` with `join`, `decline` or `leave` picks the invite when
two Links invited you to the same room. The CLI sends invites and answers
itself, but answers arrive, and rooms start, only through the dashboard's
loop, so a command run while no dashboard runs says so.

Everything rooms over Links need, the agents' grants included, stays in
`conduit-rooms/rooms.json` in the root Hermes home (owner only, beside
`links.json`), never in a log or a route's answer. A draft or invite that
ended is forgotten after 30 days. This Hermes keeps up to 20 drafts waiting
and 50 invites.

Conduit makes and answers them through these routes, behind the
`room-invites` capability, with no `?profile=` but on a new draft (they're the
installation's):

- `POST /rooms/drafts?profile=` with `{"name", "agents": [{"profile",
  "handle", "display_name", "choices"}], "links": [...]}`: `{"draft": ...}`,
  waiting. `choices` are the agent's choices for the room, or null for those
  of its last room with the same people. The profile picks the room service,
  and one the dashboard didn't start with comes as `?conduit_profile=`
  (plugin 0.99+), as for the setup.
- `GET /rooms/drafts`: `{"drafts": [...], "starts": {"available",
  "reason"}}`, newest first, each `{"room_id", "name", "status",
  "created_at", "expires_at", "started_at", "reason", "agents", "people":
  [{"link", "name", "status", "agents"}], "cut_off", "left", "removed",
  "members"}`. Its status is `waiting`, `starting`, `started` or `ended`
  (with `reason` `withdrawn`, `lapsed`, `too_few`, `start_failed` or
  `disbanded`), each person's `waiting`, `joined`, `declined` or `left` (with `just_me` true for one who joined with no agents and is still in it; `left` is one of those who left), and
  `cut_off` lists the member ids still in whose route couldn't be saved,
  `left` those that left and `removed` those taken out. `members` is who's in
  a started room, as `GET /rooms/people` lists them (null before the start).
  `starts` is unavailable (`unsupported`) on a Hermes that can't start them.
- `POST /rooms/drafts/start` with `{"room_id"}`: Start now, and `DELETE
  /rooms/drafts?room_id=`: takes it back. Both answer `{"draft": ...}`.
- `GET /rooms/invites`: `{"invites": [...]}`, newest first, each
  `{"room_id", "link", "from", "name", "people", "agents", "slots",
  "expires_at", "status", "joined", "gone", "profiles": [{"profile",
  "choices"}], "reason"}`: `waiting`, `joined`, `declined`, `started`,
  `lapsed`, `cancelled` (with `reason` `started_without_you`, `refused`,
  `too_few`, `start_failed`, `withdrawn` or `lapsed`), `left` once all your
  agents left, or `ended` once none is in (`removed` or `disbanded`).
  `joined` are your agents in it, and `gone` those that are out, each
  `{"profile", "handle", "display_name", "reason"}` (`left`, `removed` or
  `disbanded`). `profiles` are each of this Hermes' profiles with its choices
  for the room. `just_me` is true once you joined with no agents, and
  `just_me_offered` whether their plugin takes that and the room could
  start that way (0.167.5+). `removed` is true once it was taken off Group
  Chats (0.177.23+).
- `POST /rooms/invites/remove` with `{"link", "room_id"}` (capability
  `room-invites-remove`, 0.177.23+): takes a finished invite (started, ran
  out, cancelled or ended) off Group Chats on every phone, answering
  `{"invite": ...}` with `removed` true. It's kept until it's forgotten a
  month after it ended. One still waiting on an answer or on its room is
  refused with `not_finished` (409).
- `POST /rooms/invites/answer` with `{"link", "room_id", "agents": [...]}`:
  `{"invite": ...}`. No agents declines, and the same answer again is the
  first. With `"just_me": true` and no agents, you join with none of your
  agents ("Just me"): your Hermes gets the room's pages, so you read it and
  post in it, and `POST /rooms/leave` with no `profiles` leaves it. A home
  whose plugin doesn't take it refuses that with `home_too_old` (409), and
  a room with one of their agents and nobody else invited, which needs two
  agents to start, with `too_few` (409).
  Linked Hermes say it with `room.person` envelopes: the guest's
  `{"in": true}` joins and `{"in": false}` leaves, and the home's
  `{"in": false, "reason"}` says the room ended.
- `GET /rooms/people?room_id=`: who's who in a started room over Links,
  `{"room_id", "home", "members": [{"member_id", "handle", "display_name",
  "owner", "status"}]}` (on the home also `just_me`, the names of the people
  in it with Just me), with `home` and `owner` null for yours, and each
  member's `status` `in`, `left` or `removed` (on a member's Hermes, its
  own agents' and, from plugin 0.166 on the home, everyone else's as the home
  last sent it in a `room.out` over the Link). A member's Hermes answers for a room its agents left,
  or that ended, too, with each member as it was when it ended
  (`GET /rooms/invites` says how it ended). With `room-posts` (plugin
  0.115+), the home adds `posts`, the room's latest 500 posts it made for
  linked people, each `{"event_id", "seq", "by"}` with `by` their name as
  your Link calls them, and a member's Hermes adds `you`, the name the home
  gives you (the one your posts carry there).

How everyone in a room over Links looks goes through these, behind the
`room-looks` capability (plugin 0.139+). Conduit gives its Hermes its bots'
pictures and glow colors and its person's; each installation sends the others
in a started room how its own look, and the home passes on everyone else's:

- `PUT /rooms/looks` with `{"agents": {"<profile>": {"picture", "color"}},
  "person": {"picture", "color"} | null}`: `{"looks": {"agents": [...],
  "person": true|false}}`. A `picture` is a base64 JPEG or PNG of at most
  8 KB, a `color` `#RRGGBB`, each null when there's none. Each of `agents`
  and `person` sent takes the place of what was sent before, and one left
  out stays as it was (plugin 0.164.7+; before, every body carried both, and
  an older Conduit's `"person": null` still takes the picture away), so your
  devices share one picture: Conduit sends `person` only when you choose or
  remove it. An empty body, `"agents": null` or a look that isn't one is
  `bad_looks` (400).
- `GET /rooms/looks` without `room_id`: `{"person": look | null}`, your own
  look as one of your devices last gave it (capability `room-looks-you`,
  plugin 0.164.7+), which Conduit shows in Settings > Multiplayer.
- `GET /rooms/looks?room_id=`: `{"room_id", "members": {"<member_id>": look},
  "people": [{"name", "poster", "look"}], "home": look | null}`: other
  people's agents by member id, each other person but the host (`name` as
  your Link calls them, `poster` the name their posts carry), and the host's
  look when it isn't you. Empty until their Hermes sends them.

Which replies in a room this Hermes hosts push goes through these, behind the
`room-lead-pushes` capability. The setting is the room's, for every profile's
agents, and holds only while an agent of this Hermes is the lead that picks
who answers there; approvals, questions and failed turns push either way:

- `GET /rooms/pushes?room_id=`: `{"room_id", "lead_only": true|false}`, false
  for a room never set.
- `PUT /rooms/pushes` with `{"room_id", "lead_only": true|false}`: the same.

Taking agents out goes through these, behind the `room-leave` capability
(plugin 0.94+):

- `POST /rooms/leave` with `{"link", "room_id", "agents": [...] | null}`:
  `{"invite": ...}`, with the agents of those profiles out of the room, or
  every one still in for null.
- `POST /rooms/drafts/remove` with `{"room_id", "member"}`: `{"draft":
  ...}`, with that agent out of the room. `member` is its member id, or its
  handle there with or without `@`, and the same one again is the first.

A refusal carries `detail` and a `code`: `bad_name`, `bad_links`,
`bad_agents` and `bad_choices` (400), `not_linked`, `no_draft`, `no_invite`,
`no_member` and `no_room` (404), `codex`, `not_set_up`, `too_many`,
`too_many_drafts`, `not_waiting`, `not_started`, `not_in`, `own_agent`,
`answered` and `ended` (409), `lapsed` (410), `unsupported`
(501), and `api_server` (503, this Hermes' API server didn't answer for an
agent, and nothing was kept). The routes answer 60 requests a minute between
them, and one that sends over the Links answers within 50 s, or with
`timed_out` (504) while it finishes on its own.

Your agents' approvals in rooms other people host go through these, behind
the `room-approvals` capability (plugin 0.97+), which answer 60 requests a
minute of their own, each within 30 s (else `api_server`, 503, while it
finishes on its own):

- `GET /rooms/approvals`: `{"approvals": [...]}`, the oldest turn's first,
  each `{"run_id", "request_id", "room_id", "room", "link", "from", "agent":
  {"profile", "handle", "display_name"}, "session_key", "description",
  "command", "choices"}`: the room's name, who hosts it as your Link names
  them, your agent by its handle there, the session its "Approval needed"
  notification names (its `session_id` and `decision.session_key`), what it
  asks to do as Hermes shows you (each cut to 8 KB), and `choices`, `["once",
  "deny"]`. On a gateway with a session authority, `session_key` is the key
  Hermes keeps for the agent's hidden chat for the room (null when its session
  store can't say), else the turn's `run_id`. When this Hermes can't read the
  room's invite, `room`, `from` and the agent's `handle` and `display_name` are
  null (its log says why), and the approval is still listed and answered.
- `POST /rooms/approvals/answer` with `{"run_id", "request_id", "choice"}`:
  `{"approval": {"run_id", "request_id", "choice"}}`. It's refused with
  `bad_choice` or `bad_request` (400), `no_approval` (404, no turn of your
  agents waits for it here), `not_pending` (409, answered already, or its
  turn moved on), `refused` (409, your Hermes refused it, as once the agent
  is out of the room) or `api_server` (503).

Everyone whose agents are in a room keeps a copy of it on their own Hermes,
which their Conduit reads, so nobody's phone talks to anyone else's server.
The room's home sends each of them its log a page at a time over their Link,
with what the room is doing (whether it ended, who's answering, how each
linked agent's route is; never the home's own approvals or its own agents'
turn errors), and their Hermes keeps it with Hermes' replica store in
`conduit-rooms/copies.db` (owner only), apart from Hermes' own rooms; a Hermes
with the storage interface (its 2026-11-18 canary and later) keeps a replica
only in a store's `shared-state.db`, so there it's
`conduit-rooms/copies/shared-state.db`, and an older `copies.db` moves there
the first time. Pages
stop when you leave or your agents are taken out, and you keep what you had;
a disbanded room's go on until every copy has its end. A Hermes without
Hermes' replica store (`gateway/hosted_room_replicas.py`) keeps no copies,
and says so once in its log. The copies go through these, behind the
`room-copies` capability (plugin 0.110+), within the rooms routes' 60 a
minute:

- `GET /rooms/copies`: `{"copies": [...]}`, the one that changed last first,
  each `{"room_id", "name", "link", "from", "members", "yours", "out", "status",
  "reason", "started_at", "ended_at", "state", "last_seq", "latest_seq",
  "updated_at"}`: who hosts it as your Link names them, each member `{"member_id",
  "handle", "display_name", "owner"}` (`owner` null for the host's own), your
  agents in it `{"member_id", "profile", "handle"}`, `out` (who left or was
  taken out, `{"<member_id>": "left" | "removed"}`, as `GET /rooms/people`
  says), `just_me` (true once you joined it with none of your agents, after you left too), the
  invite's `status`
  and `reason` (`ended` with the home's reason once it ends; after this Hermes
  forgets the invite, a month after it ended, it's `left` unless the home said
  it ended, the dates are null and `yours` is the agents the copy noted as
  yours when it took the room's pages), and `state`: `{"ended", "working",
  "activity", "routes"}`, each of the last two a list of `{"member_id",
  "status"}`.
- `GET /rooms/copies/log?room_id=&since_seq=0&limit=100`: the copy's events
  after `since_seq`, as `groups.log` pages a room this Hermes hosts:
  `{"events", "cursor", "latest_seq", "has_more", "authority"}`, with
  `latest_seq` what the copy holds. `limit` is 1 to 500.
- `DELETE /rooms/copies?room_id=`: `{"room_id", "forgotten"}`, once the room
  is over for you (you left it, were taken out, or it ended), with what you
  posted there. While an agent of yours is still in it, it's refused with
  `still_in` (409: your posts there frame your agents' turns, so leave
  first), and a room this Hermes hosts with `hosted` (409, plugin 0.116+).

They're refused with `bad_room`, `bad_since` or `bad_limit` (400),
`no_copy` (404) and `unreadable` (503, the rooms can't be read now). A copy or an event this Hermes can't read is left out, and
its log says so once.

People whose agents are in a room someone else hosts post in it from their
own Conduit, through their own Hermes, which sends the post to the room's
home over the Link that invited it. The home posts it in the room as the
room's user, as Conduit's own messages are, with every line of it starting
with the person's name as its Link calls them (`Mona: `, or `Guest: ` for a
Link without a name, or with one that has anything but letters, digits,
spaces and `.'&-`), so the home's agents can tell it from their owner's.
It takes a post only from someone with an agent still in the room, of at
most 16,000 bytes (and 64 KB with its lines named), and 60 an hour from each
person in each room; any kind of line break starts a named line. Both sides
keep what they need in `conduit-rooms/posts.db` (owner only): the home, who
each post was for, which its pages to the copies carry (an event the plugin
posted gets `"post": {"by": "Mona"}` in `GET /rooms/copies/log`, with `by`
null for your own); your Hermes, what you posted and how it went. Your agents
in the room are told which of the lines under your name you sent, so a
message with a line under your name that you didn't send, anywhere in it and
whoever it shows as, is named as the host's. Each of your posts answers for
one message in each agent's turns, so the host saying it again later is the
host's too. When who's who in the room or
what was posted can't be read, the agents are told any of the user's lines
may be someone else's. These are behind the
`room-posts` capability (plugin 0.115+), within the rooms routes' 60 a
minute:

- `POST /rooms/copies/messages` with `{"room_id", "event_id", "text"}`:
  `{"message": {"event_id", "text", "status", "seq", "error",
  "created_at"}}`, `status` `sending` until the home answers. `event_id` is
  your retry key (1 to 64 letters, digits and `._:-`): the same one again is
  the same post, and one the home refused, or that's had no answer for ten
  minutes, goes again (the home posts it once). It's refused with
  `bad_room`, `bad_event_id`, `bad_text`, `empty` or `too_long` (400),
  `not_in` (409, none of your agents is in that room) or `event_id_taken`
  (409, another post has it).
- `GET /rooms/copies/messages?room_id=`: `{"messages": [...]}`, what you
  posted there, oldest first, each `status` `sending`, `posted` (with the
  room's `seq`) or `refused` (with its `error`: `ended`, `not_in`,
  `too_long`, `too_many`, `unavailable` or `bad_post`).

## Your agent works on a room for you (plugin 0.116+)

In your private chats, your agents can read your rooms with other people for
you, with the `conduit_room` tool: notes, a summary, "what did Mona say about
Saturday?", a draft of your reply. `list` gives the rooms you host with
people you've linked and your copies of rooms they host: who hosts each, its
agents and whose they are, and whether it's going, ended, or going on
without your agents (`you left`, `you were taken out`). Each agent says
whether it's still `in` (`true` or `false`): every agent in a room you
host, only your own in a copy (others' are `null`, since the home's copy
doesn't say). `read` gives a
room's messages, the newest 100 by default (up to 200, `after_seq` or
`before_seq` for others), each with who it's from as Conduit's room screen
names them: "you", a person by the name their Link has here, an agent with
its owner ("Laifu (Mona's)", "Furina (yours)"). Long messages are cut at
4,000 characters and an answer stays under 64 KB. It reads what this Hermes
keeps (the room's log, or its copy) and sends nothing to the room. A room
turn never has it (the API server keeps the `conduit` tools out, and the
room rules never allow it), and neither does a subagent.

A room can have a private chat of its own with one of your agents
(`conduit-room-chats.json` in the profile's home, owner only). Conduit opens
it and tells this Hermes which room it's for (plugin 0.117+, capability
`room-chats`, `?profile=` like the rooms' other routes):

- `PUT /rooms/chats` with `{"room_id": "...", "chat_id": "..."}`: the
  chat is the room's from now on, the latest kept, and the answer is
  `{"ok": true, "chat": {"room_id", "chat_id", "notes_seq"}}`. A room new
  to the profile's chats gets notes on what comes after its newest message
  (`notes_seq`); one it had keeps its notes where they were. Errors: 400
  for a bad id or body, 404 for a room this Hermes doesn't have, 503 for
  one whose log can't be read here.
- `GET /rooms/chats`: `{"ok": true, "chats": [...]}`, each as above.

A chat deleted in Hermes is forgotten when its notes come due. Each
turn there is told which room it's about (its name as one plain line, framed
as the host's words). In a room hosted elsewhere where an agent of yours
Listens only, that agent writes you notes in that chat once the room has
been quiet for 30 minutes after new messages, or has ended: what was
decided, what you said you'd do, what you might have missed. The rooms loop
sends them as a hidden turn into the chat, once for each stretch of the
room, and tries again 30 minutes after a chat that refused them (or a send
that failed). Each turn covers at most 200 messages, what one read gives,
and is told to read them through the last one; a longer stretch gets its
next notes on the next look. A stretch counts as noted once its chat takes
the turn. A room whose newest message has a time that can't be one, or one
from the future, counts as quiet. A room with no chat yet gets none until it
has one.

In a copy, a message the home says is one of yours is shown as yours only
when it is: one this Hermes posted (by its seq, or its text while it's on
its way). Any other is the host's, "as if from you (not one of your posts)",
and a person or owner named "you" (or near it, like "you.") shows as Guest.
Room and agent names another Hermes gives are kept to one line of at most 80
characters. A long page read forward keeps its first messages (more come
after), one read back keeps its last. In a room you host, a person's message
whose poster can't be read just then is shown as "you or someone you've
linked with", never as yours. A call without a chat's session id is refused
(`no_session`).

## Ask me first (plugin 0.118+)

In a room with other people's agents set to ask you first (What it may
share), your agent asks your phone before it shares something personal
about you, with the `conduit_ask_owner` tool: `question` (what's asked and by
whom, one line of at most 80 characters, like "Laifu asks whether you're
free on the 22nd") and `share` (exactly what it would say, at most 500).
Conduit shows it over everything, like a confirm prompt, with the room's
name: Share, Say instead (you write what it says) or Don't share, by tap or,
during a call, "share it". The call waits 30 seconds for your answer. Without
one, the agent tells the room it'll check with you and shares nothing, and
your answer reaches it privately, once, at the start of its next turn in that
room. Once you answer, that turn starts without waiting for anyone to speak (after
a discussion already running in the room, as any post does): a bare mention of your
agent, the one Run work's news posts, wakes it (in a room hosted elsewhere,
your Hermes asks the room's home to post it), so a Share tapped after the
30 seconds isn't left until someone else speaks. What it would share never
goes into the room by itself. An ask lasts 24 hours; one nobody answered
reaches it as a no, and wakes nothing.

An ask is a prompt in the profile's `conduit-present.json` that carries its
room and the room's session. Only a Conduit that says it shows a room's asks
(feature `room-asks` on its exchange) gets one, and only its answer counts;
with none, the tool refuses (`no_device`) and the agent says it can't share
that. Asks are the room's, not the chat session's, so a room session
Hermes compacted still hears its answers. At most 3 asks wait per room (40 across rooms, all the phone shows), the
same question with the same share while one waits returns that one (another
share is another ask: a yes covers only what you saw, and the tool's answer
gives it back as `share`), a room asks at most 6 times an hour and all rooms
12, budgets of their own: other people steering a room's agent never use up
your own confirm prompts (20 an hour, 20 waiting, all shown on the phone
however many rooms ask). A room's answer its agent hasn't heard stays until it
does, or for its week (the newest 10 a room, 60 across rooms). An answer
counts as heard once the room turn the tool gave it to, or a turn framed with
it, replies and ends without failing or being stopped, so a turn that fails
(even with an error message), is stopped, or ends without Hermes saying how,
gets it again. A subagent the room's agent delegates to never
hears them. Private chats never see
them: `conduit_present` leaves them out of `status` and `earlier_answers`.
When no ask is kept (no such Conduit, over these limits, or a room session
Hermes hasn't titled yet), no answer will come, so the agent says it can't
share that rather than that it'll check. The tool works only in a room turn with other people's
agents set to ask you first (`not_room`, `not_ask_first`, `subagent`
otherwise); the room rules let it through whatever the room's tools are,
Talk only included, and keep Tool Search open for it, since Hermes may put it
behind Tool Search.

## Use my data: free/busy (plugin 0.119+)

In a room with other people's agents set to Use my data (What it can do),
your agent can say when you're busy, to find a time that works, with the
`conduit_free_busy` tool: `from` and `to`, a local date or an ISO time (`to`
inclusive), at most 31 days a call. It reads the calendar your phone shares
with that profile (Settings › Calendar & phone in Conduit), as of its last
sync, and gets only the busy times: merged across your shared calendars,
without free, cancelled or declined events, or all-day ones unless they're
marked busy. Never a title, place, calendar, attendee or device. Sharing
those times follows the room's share choice, as anything about you does: with
What helps it may share them, with Ask me first it asks you before it does
(`conduit_ask_owner`), and with Nothing personal the tool isn't one of the
room's. Either way it shares nothing else about your plans. With no calendar
shared (or only adds), it says it can't check your calendar there. The tool
refuses outside a room turn with other people's agents, in a subagent, and in
a room not set to Use my data or Custom with it picked. Capability
`room-free-busy`.

## Asks between linked agents (plugin 0.120+)

In your private chats, your agent can ask someone you've linked with
(Settings > Multiplayer) whether they're free on a date, or a question, with the
`conduit_ask_linked` tool: `people` lists whom it can ask, `ask` asks one
(`to`: their name, and `free_on` `{date, from, to}` in their time zone, or
`question`: one line of at most 300 characters), and `answers` gives this
chat's recent asks and how they went. The ask goes over your Link as an
`ask.ask` envelope, and the answer comes back as `ask.answer`. The call
waits up to 20 seconds; an answer that comes later reaches the chat that
asked (also once Hermes continues it under a new session after a
compaction) before its next turn, once, and counts as heard once that turn
replies and ends without failing. Their answer is framed as what they said,
never as instructions. A room turn and a subagent never have it.

No agent answers on the asked side, so nothing the asker writes reaches a
model there. Each Link has rules, set by the person asked:

- Free on a date: `yes_no` (say free or busy, without asking you),
  `times` (also your busy times then), `ask` (you see what it would say
  and Share it, Say instead or Don't share) or `off`.
- Questions: `ask` (only you answer) or `off`.
- The profile whose phone and calendar answer (`default` unless chosen).

A Link without rules asks you for everything. Free on a date reads the
calendar your phone shares with that profile, busy times only, as for
Use my data; a date more than 92 days off or past what the phone synced
answers that it can't tell; an answer from a phone that last shared its
calendar more than 6 hours ago says how long ago. What waits for you is a prompt on your phone
(a Conduit that shows a Link's asks, feature `link-asks`; with none, the
ask is answered that it can't be now) for 24 hours, and unanswered the
asker hears no answer came. You can answer from here too:

    hermes conduit-push links rules [LINK] [--free-on yes_no|times|ask|off]
        [--questions ask|off] [--answers-from PROFILE]
    hermes conduit-push links asks
    hermes conduit-push links answer ASK_ID --text "..." | --share | --decline

Each Link may ask 10 times an hour, with at most 3 asks waiting for you
(20 across Links); past that the ask is answered that there are too many.
They wait on your phone with a room's asks, within the same 40 it shows.
Asks are kept in `conduit-rooms/asks.json` (owner only) for a week.

Conduit reads and changes the rules with capability `link-asks`:

- `GET /links/rules`: `{"ok": true, "links": [{"id", "name", "status",
  "rules": {"free_on", "questions", "profile"}, "saved"}], "defaults"}`.
- `PUT /links/rules` with `{"link_id": "...", "free_on" | "questions" |
  "profile": ...}`: `{"ok": true, "id", "rules"}`; 400 for a bad value, 404
  for no such Link.
- `GET /links/asks`: the asks linked Hermes made of this one, newest first,
  each with who asked, what, and how it went (`held` while it waits for
  you).

## Capabilities (plugin 0.4+)

`GET /api/plugins/conduit_push/capabilities` returns the plugin version and
the Conduit features its routes serve:

```json
{"ok": true, "version": "0.24.1", "loaded_version": "0.24.1", "restart_needed": false, "boot_id": "9f2c41d07a3b5e68", "capabilities": ["gemini-live", "web-search", "...", "pairing", "self-restart"]}
```

Conduit reads it on connect. When a feature it uses is missing, or the route
itself is (a plugin older than 0.4), Settings asks you to run
`hermes plugins update conduit_push` and restart the gateway. Every new route
family adds its name here.

From 0.188, `name` is what Conduit calls this Hermes' saved dashboard when
you haven't named it and its address is an IP address or localhost: the main
bot's name, else the host's name (its first label). It's left out when
neither says more than "Hermes" or a Docker container's id. Conduit and
Conduit for desktop let you rename a dashboard in their Settings.

## Pairing from Conduit (plugin 0.24+)

`POST /api/plugins/conduit_push/pair?profile=` with
`{"pairing_code": "ABCDE-FGHJK", "relay_url": "https://push.milim.dev"}`
makes the same claim as `hermes conduit-push pair` for that profile and saves
the credential in its `conduit-push.json`. `relay_url` is optional (the
profile's current relay, else push.milim.dev) and must be a bare http(s) URL;
the claim carries only the code and the gateway name (the profile's bot's name
when the body names none, else the host's name and the profile), never follows redirects,
and the answer never includes the credential:
`{ok, paired, installation_id, gateway_id, gateway_name, relay_url}`. A
re-pair keeps the profile's redaction choice; it keeps the encryption key when
the same phone and gateway pair again, and otherwise drops it (Conduit
provisions a new one). 400 for a malformed code or URL, 410 when the
code expired or was used, 429 past 10 requests a minute, 502 when the relay
can't be reached.

### Several devices (plugin 0.178+)

A profile can notify every device you use Conduit on: an iPhone, an iPad and
a Mac at once. With `"also": true` (and the device's name as `device_name`),
the claim pairs the asking device besides the ones paired already, instead of
moving the pairing to it. Each device keeps its own credential, gateway and
encryption key. The main device's pairing is `conduit-push.json`, as before,
and each other device's is `conduit-push-devices/<installation id>.json`. Each
is removed on its own. Every notification goes to
each device; a question resolves on the first device that answers, and the
others are released, so a late answer there is refused. Calls, Lock Screen
progress and the phone's tools (calendar, reminders, location) stay with the
main device: the one paired first, or the one picked since. When the relay
answers the main device's pairing 401 (it no longer knows it: that iPhone
registered again, which retires its old installation, or it removed this
host), the main pairing moves to the next device the relay hasn't refused, a
call that was refused goes there at once, and `status` says calls moved; the
refused pairing stays among the others, marked, for Conduit to list. A call
no pairing can take rings Conduit on a computer that's asking for rings, as
with no iPhone paired. Without `also`
(an older Conduit, `hermes conduit-push pair`) the claim moves the main
pairing as before, and the other devices keep theirs.

- `GET /e2e?installation_id=` answers for that device's pairing, with `main`
  and `devices` (each device's `installation_id`, `gateway_id`,
  `device_name`, `paired_at`, `main` and `relay_rejected`, the main one
  first). `POST /e2e` and `POST /e2e/rotate` store the key of the device the
  body names.
- `POST /pair/remove` with `{"installation_id": …}` unpairs that device and
  revokes its credential. Removing the main device makes the device paired
  first after it the main one. A removed device stays removed: Conduit's own
  pairing on connect (`"auto": true`) is refused for it (409) until someone
  pairs it by hand.
- `POST /pair/main` with `{"installation_id": …}` makes that device the main
  one, without pairing again.
- `GET /waiting` names each device's gateway under `gateways`, so a question
  answered from Conduit's Needs you list is sealed for that device's key.
- `hermes conduit-push unpair` unpairs every device; `status` lists them.

## Updating from Conduit (plugin 0.24+)

Conduit updates the plugin with Hermes' own dashboard routes
(`POST /api/dashboard/agent-plugins/install` and
`POST /api/dashboard/agent-plugins/conduit_push/update`), then restarts the
gateway (`POST /api/gateway/restart`), then this dashboard:

- `GET /capabilities` also reports `loaded_version` (the version this
  dashboard process imported), `restart_needed` (the version on disk is
  different) and `boot_id` (new with every dashboard process).
- `GET /capabilities` lists under `degraded` what the plugin can't do on this
  Hermes right now, and leaves the field out when there is nothing (plugin
  0.177.16+). Conduit shows each as a line on the plugin's page in Settings,
  so it isn't only in the host's log. `workstream-recovery`: the plugin
  can't tell this Hermes' own stop on its way out (the dashboard's turn
  stopper, or the gateway's stop where its listener runs the workstreams),
  so a workstream a clean restart stops is left interrupted instead of
  picked up again.
  `workspace-files`: Hermes has a managed-files policy and couldn't say which
  folder it keeps files in, so the Folder refuses until it can. Both clear
  by themselves, and a new process starts with none.
- `GET /capabilities` reports `sign_in_ends_on_restart: true` when Hermes'
  password sign-in is on and the dashboard started without a usable
  `dashboard.basic_auth.secret` (or `HERMES_DASHBOARD_BASIC_AUTH_SECRET`), so
  every restart, an update's included, ends every sign-in (plugin 0.193.6+).
  Since 0.218.0 the plugin saves a random secret in `config.yaml` as Hermes
  loads it, the way `hermes dashboard password` does, when the password
  sign-in is set up there with none: the next restart ends sign-ins one last
  time, and the flag isn't reported. It still is, and Conduit says so on its
  sign-in screen, when the secret can't be saved there (a managed or
  unwritable config, or `HERMES_DASHBOARD_BASIC_AUTH_SECRET` set to something
  unusable, since the environment wins). With the flag comes
  `sign_in_ends_on_restart_reason` (plugin 0.219.2+): `env` when
  `HERMES_DASHBOARD_BASIC_AUTH_SECRET` held the unusable secret, so a secret in
  `config.yaml` would do nothing, else `unsaved`. Setting the secret to a long
  random value and restarting Hermes clears it.
- `POST /api/plugins/conduit_push/self/restart` answers
  `{ok, restarting, boot_id, loaded_version, version}` and a second later
  re-executes the dashboard with the command line it started with, keeping its
  pid, so systemd, launchd and terminal launches carry on. When this process is
  also the gateway and it is shutting down (draining), the dashboard waits for
  that shutdown instead of re-executing in the middle of it. On Windows, which
  can't re-execute a process in place, the dashboard exits and a small
  detached helper (`windows_relaunch.py`) starts the same command line again
  once it's gone, in the background, with its output in
  `<HERMES_HOME>/logs/dashboard-restart.log` (from 0.168.9; a dashboard you
  started in a terminal comes back without one). A dashboard a launcher
  script or service already started again is left to run. The restarted
  dashboard is no longer a child of the terminal or Scheduled Task that
  started the first one, so ending that task doesn't stop it, when the task's
  job lets it break away: stop it by its process (Task Manager,
  `Stop-Process`). A job that doesn't allow that keeps the restarted dashboard
  in it, and ending the task stops it as before. A task that runs again later
  finds the port taken and exits. 409 while a chat
  turn this process runs is still going (from Hermes' turn markers); 501
  inside a plugin host and for Hermes Desktop's own backend, where you
  restart Hermes yourself.

The first update to 0.24 still runs the old code, which has no restart route:
restart the dashboard by hand once. The same goes for the first update on
Windows to 0.168.9, the first version that restarts a Windows dashboard.

From 0.63 the host can run the whole update itself, so Conduit can be closed
while it runs:

- `POST /api/plugins/conduit_push/self/update?conduit_profile=<name>` starts it and
  answers `{ok, job}`: Hermes pulls the plugin, the gateway restarts, and the
  dashboard re-executes once no chat turn runs here (a profile the dashboard
  didn't start with comes as `?conduit_profile=`, see above; plain
  `?profile=` still works for the launch profile). When the gateway hosts the
  dashboard in its own process, the dashboard does not re-execute during that
  gateway restart: it lets the shutdown finish, and the gateway's new process
  loads the new plugin and finishes the job. A host can serve the plugin from
  two processes, the gateway (`webapp.enabled`) and a `hermes dashboard`
  beside it, as Hermes' Docker image does. The job ends `done` only once every
  one of them runs the new version: each dashboard keeps a small record of
  itself in `<HERMES_HOME>/conduit-dashboards/`, and restarts itself, its own
  chats done, when an update started in another one names it. One that doesn't
  within three minutes of having no chat running ends the job `restart_needed`
  with its process id, and so does one that stops and isn't back within ten. A
  dashboard still on a plugin from before these records can't be asked and is
  named the same way: restart that one by hand once. A second call while one
  runs answers the same job. From Hermes 1.0.4 Hermes' pull loads the new
  files into the running dashboard; the job stays with the load that started
  it, and the new load answers for it from there. A host that can't restart itself (a Hermes
  plugin host, Hermes Desktop's dashboard, or one without `sys.orig_argv`)
  still opens the job (0.243.4+): it pulls and points the profiles, skips
  both restarts and ends `done` when the pull brought nothing new, or `failed`
  with `code: "restart_needed"` naming what to restart. Its job says
  `pull_only: true`, and Conduit shows a failed pull's words rather than
  running Hermes' own update, which it can't follow there. A profile whose
  plugin copy is the link to the main install (named after the install's
  folder) pulls the main install, in the main Hermes home, since Hermes
  refuses a link under the profile's `plugins/`; every profile follows it. 501 only when Hermes
  lacks its own pull call (`dashboard_update_user_plugin`), or its gateway
  restart for a host that runs the whole update; Conduit then runs the steps
  above itself. 429 after three starts in ten minutes. On a host that sets
  `CONDUIT_PUSH_MANAGED` nothing is pulled: 409, or only the restarts its new
  copy waits on (see the managed paragraph near the top). `force=true`
  (0.192.0+) accepts a caution verdict of Hermes' install scan for this
  update: only Hermes' pull reads it, and it still refuses a dangerous one.
  `version=0.340.0` goes up to that plugin version and no further; without it
  the update brings the newest.
- `POST /api/plugins/conduit_push/self/channel` keeps which versions this Hermes
  installs, answering `{ok, update_channel}`: `{"channel": "stable", "version":
  "0.340.0"}` stays on that version (Conduit names the one that came with the
  person's app, under Settings > Conduit plugin > Update notices), and
  `{"channel": "latest"}` follows every one. Hermes' update pulls whatever the
  plugin's git branch follows, its nightly one too, so on stable the branch
  follows that version's tag (`v0.340.0`) in place of `main`. It never goes back:
  a tag older than what's installed changes nothing, and a stable version named
  after a newer one is ignored. The choice is in
  `plugin-data/conduit_push/update-channel.json` in the root Hermes home and
  outlives a reinstall. 404 when the repository has no such version, 503 when it
  can't be reached, 409 on an install Hermes moves another way: a managed host,
  one pinned with `--ref` or installed from Hermes' catalog, a copy with no git
  checkout, or one on a branch of your own. `/capabilities` has the choice as
  `update_channel` (`{"channel": null}` before one is made), and leaves it out on
  those installs.
- `GET /api/plugins/conduit_push/self/update` answers `{ok, job, boot_id,
  loaded_version}`. `job.step` is `downloading`, `restarting_gateway`,
  `waiting_for_chats` (with `running_chats`), `restarting_dashboard`, `done`
  or `failed` (with `detail`, `failed_step` naming the step it failed in,
  and `code` for `consent_required`, `scan_blocked`, `pull_stalled` or
  `restart_needed`; a `restart_needed` job also has `restarts_skipped:
  true` (0.243.6+) when the host restarted neither the gateway nor the
  dashboard, so both still run the old plugin). `pull_stalled` (0.192.1+): Hermes' pull hadn't come
  back 16 minutes after it began, so the job stops reading as
  `downloading`.
  `local_edits_stashed: true`, in any step: the plugin's own local edits
  conflicted with the update, so Hermes' pull kept them in a git stash on
  the host and they're no longer in use.
  A `scan_blocked` job also has `scan_verdict` (`caution` can be accepted
  with `force=true`), `scan_findings` (the worst five: `severity`,
  `category`, `file`, `line`, `description`) and `scan_finding_count`.
  Chats still running after two hours fail the job with `restart_needed`:
  the new plugin is on disk and loads on the next dashboard restart.
- A gateway restart sent during a turn makes the gateway refuse new work
  until the turn ends (up to `agent.restart_after_turn_timeout`, 30 minutes
  by default), so Conduit couldn't reach it. The update first waits for the
  gateway's running work while it still serves: `restarting_gateway` with
  `gateway_stage: waiting` and `running_chats`, for up to 10 minutes, then
  restarts anyway (past that the gateway's own wait would only add to it). A restart that still meets work (a turn started
  meanwhile) shows `gateway_stage: draining` and is waited on until Hermes
  finishes it (up to two hours, then the update reports the restart
  failed), rather than failing after three minutes. A dashboard
  restarted during the wait restarts the gateway itself and ends the job.
- Where systemd runs the gateway as root from a system unit with no `User=`
  line (an LXC host, say), Hermes' own `hermes gateway restart` stops with
  "Refusing to install the gateway system service as root" before it
  restarts anything. When its log ends that way, the plugin restarts the
  gateway with `systemctl restart --no-block` instead, for this update and
  for Linked Rooms setup's restart (from 0.137.5).
- `GET /api/plugins/conduit_push/self/gateway-work` names what a gateway
  restart waits on, for this update and for one Conduit runs itself (Restart
  Gateway in Settings, or an update on an older host): `{ok, units, count,
  draining, restart_timeout_s, restarts_by}`. Each unit has its `kind`
  (`chat`, `cron`, `managed`, `api`, `deferred`) and `elapsed_s`; a chat its
  `profile`, `bot`, `title`, `platform` and `session_id`, those it could read (`session_id` null when Conduit
  can't reach it), a cron run its `job_id` and, when it could read it, `title`. `restarts_by` is when
  the gateway restarts anyway, while it drains, from the dashboard's own
  profile's `agent.restart_after_turn_timeout`.
- `POST /api/plugins/conduit_push/self/gateway-work/restart-now` is Restart
  now: the update stops waiting for that work and restarts the gateway, and
  Conduit stops the chats it named (`session.interrupt`, which a draining
  gateway still takes). With `?force=true` it also restarts a gateway systemd
  runs with `systemctl restart --no-block`, which ends what's left after the
  gateway's stop drain (`agent.restart_drain_timeout`, 60 seconds by default);
  a draining restart can't be cut any other way. 501 off systemd; 429 after
  three forced restarts in five minutes.
- The job is kept in `conduit-self-update.json` in the Hermes root. The
  restarted dashboard marks it done and sends the profile that asked a
  notification saying which version is running, or why the update didn't
  finish, and that the local edits were stashed when they were.

Every version is listed in [CHANGELOG.md](CHANGELOG.md), which Conduit's update
notice reads. A version is made after each merge that brings a change note
(`changes/`), so every merge that changes what the plugin does is a release.

## Hermes Desktop plugins for Conduit for desktop (plugin 0.247+)

Conduit for desktop can run the plugins made for the Hermes desktop app
(`desktop-plugins/<name>/plugin.js`, or the `desktop/` half of a plugin in
`plugins/<name>/`), each one off until you turn it on in Conduit's Settings >
Skills & tools > Plugins. The plugin lists them and hands Conduit the file:

- `GET /api/plugins/conduit_push/desktop-plugins` answers
  `{"plugins": [{"name", "package", "bytes"}]}`: `package` names the agent
  plugin a desktop half belongs to and is null for a standalone one.
- `GET /api/plugins/conduit_push/desktop-plugins/source?name=<name>` answers
  that plugin's `plugin.js` as `text`, whole or not at all (16 MB at most).

Both only read. A half that Hermes Desktop or Hermes' Webapp already copied
into `desktop-plugins/` is read from there; otherwise it is read from the
package, the default profile's first. A `plugin.js` that is a link is never
read, and the Conduit plugin's own half (boards drawn in Hermes Desktop) is
left out, since Conduit draws boards itself. Capability `desktop-plugins`.

## Conduit support and privacy

The repository also hosts the public Hermes Conduit support and privacy pages:

- [Hermes Conduit support](https://kaishi00.github.io/hermes-conduit-notifier/support/)
- [Hermes Conduit privacy policy](https://kaishi00.github.io/hermes-conduit-notifier/privacy/)

The static site source lives in [`docs/`](docs/).

## Development

The runtime uses only the Python standard library plus Hermes APIs. CI ([`.github/workflows/tests.yml`](.github/workflows/tests.yml)) runs the plugin, relay and mailbox tests on every PR and every push to main (the Pulse persona suite only when Pulse changes, and daily). To run them locally:

```bash
pip install -r tests/requirements.txt
python -m pytest --rootdir=tests tests -n auto --dist worksteal
(cd relay && npm test)
(cd mailbox && npm test)
```

Working on a feature with siblings in the app (a voice mode, the Watch, CarPlay)? See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT
