# Conduit plugin changelog

What each plugin version brings, newest first. Conduit shows the entries
between the version on your host and the one an update installs, security
fixes first, so you can tell whether an update matters to you.

PRs don't write here: each adds a note in `changes/`, and
`.github/workflows/release.yml` turns the notes into the next version's entry
after the merge (tests/test_changelog.py checks the result). The format is
fixed, because Conduit reads it:

- `## <version> (<YYYY-MM-DD>)`: the version and the day it reached main.
- Then any of these sections, in this order: `### Security`, `### Fixes`,
  `### New and improved`. Leave out a section with nothing in it.
- One line per change, starting with `- `. Fixes say what goes wrong without
  the update. Plain words: these show on a phone.

## 0.367.0 (2027-01-01)

### New and improved

- Get a phone alert when an automatic update is blocked and choose how many updates your bot can send each workstream per hour. The default stays at eight.

## 0.366.5 (2027-01-01)

### Security

- Local Live now checks the call’s video setting before passing camera frames and photos to the model, even when the setting changes during a call. Update Conduit too so the camera stops on your device.

## 0.366.4 (2026-12-31)

### Security

- An error from Local Live's fast model no longer leaves part of a key or
  token in Hermes' log when the value holds a comma, a brace or a quote.

### Fixes

- A guest's message that quotes a workstream note no longer disappears from the
  chat when Hermes joins it to a real note while shortening the chat.

## 0.366.3 (2026-12-31)

### Fixes

- Two notes a bot passed on no longer show up together as a message from you
  after Hermes shortens a long chat.

## 0.366.2 (2026-12-31)

### Fixes

- Local Live fast-model requests now retry once after 300 ms on transient HTTP `502` responses, log redacted `400` error snippets when falling back from reasoning/multimodal/tools, and canonicalize JSON key order when deduplicating repeated tool calls within a turn.

## 0.366.1 (2026-12-31)

### Fixes

- Pulse: a card you put away after Do it no longer comes back beside the newer report of the same feed.

## 0.366.0 (2026-12-31)

### New and improved

- Live > Local calls now work with MiniCPM-o 5.5 full-duplex realtime servers (`map.realtime`, including Hyperflare and OpenBMB `minicpmo-serve`), with tool calls to Hermes and 1 fps live video or still photos.
- Local Live's fast model can now listen to your voice directly as audio, see live camera or screen video and still photos, and speak through a local HTTP speech server without a separate WebSocket speech server.

## 0.365.2 (2026-12-31)

### Fixes

- Pulse keeps following a Do it tap even when another report from the same feed arrives just as the check is booked.
- A shared terminal could stay as wide as a window you had closed. It now returns to the last size reported by a viewer still connected.

## 0.365.1 (2026-12-31)

### Fixes

- Pulse brought back work already finished in another chat when the chats weren't in English. It counted common words such as "yang" or "und" as the subject, which crowded out the message saying the work was done, and in Chinese, Japanese, Korean, Arabic, Russian and other scripts it found nothing at all.

## 0.365.0 (2026-12-31)

### Fixes

- Send all from the iPhone, for a Studio film kept on this host, goes to an agent Studio can wake instead of waiting unsent, and on to the next when one can't be reached.

### New and improved

- Each Working Cut of a Studio film kept on this host has a number, so you and your agents mean the same version.

## 0.364.7 (2026-12-31)

### Fixes

- When Pulse sets its older messages in its chat aside, a summary that an earlier Hermes release wrote there stays, so
  Pulse's chat keeps what you told it before.

## 0.364.6 (2026-12-31)

### Fixes

- Seating a group chat's member from another machine, or deleting that group
  chat, no longer fails because one connection to the machine stalled: it's
  tried again. If the machine still can't be reached, the error says what
  stopped (the sign-in, the address, the live connection or the request) and
  after how long, instead of only "unreachable". Needs Hermes v1.1.2 or later.

## 0.364.5 (2026-12-31)

### Fixes

- Pulse's reports, briefs and reminders keep coming when Hermes can't compact Pulse's chat. The chat used to grow with
  every report until no turn got through. Pulse now sets its older messages there aside by itself, and a chat that is
  already too long recovers at its next turn.

## 0.364.4 (2026-12-30)

### Fixes

- Pulse sees failing scheduled jobs on a Hermes with many of them. It read only
  the 25 due next, so a failing one further off never reached a report.
- When Pulse brings up another report from the same Inbox feed, it gets a card
  of its own in the earlier one's place, without the earlier report's buttons,
  run history and Why?.
- Qwen Live takes a Bailian (百炼) Token Plan team key (`sk-spd-`) too. The
  iPhone and Watch need the next Conduit update for it.

## 0.364.3 (2026-12-30)

### Fixes

- When you picked someone in People, an anniversary of their relative or friend on the same day ("my wife's
  sister's anniversary") was taken for theirs and never brought up.
- An anniversary shared from another calendar no longer comes up twice in a year when it falls on the day you
  also mentioned in a chat.
- A guest's Live call from their Watch now says it's unavailable, not that it failed, when the host is missing a
  package it needs.
- "The anniversary of my wife's sister", "my wife's sister-in-law's anniversary" and names with accents ("Sofía's
  sister's anniversary") were taken for the picked person's own date too.
- A birthday in another calendar didn't come up on a day someone else you picked has their birthday, if you had
  mentioned it in a chat.

## 0.364.2 (2026-12-30)

### Fixes

- With eight or more other profiles in scope, Pulse reports left out even
  short notes from all of them. Whole notes that fit their share now use
  space left after the chats.
- When a background job finished quietly and the Bot Chat had refused both
  the saved report's update and the follow-up notice, Work said the bot
  would check. It now says the delivery is unconfirmed.

## 0.364.1 (2026-12-29)

### Security

- After Hermes compacts a long chat, a guest sees each message under the right
  name, and only what belongs in the chat.
- When a guest's message has the bot look through past chats, it gets only
  what that guest's chats show, without tool details. Your own searches
  haven't changed.

## 0.364.0 (2026-12-29)

### Fixes

- In a film that lives on your Hermes host, a sound under the Cut could start a
  fraction of a frame early. It now starts exactly where it was placed.
- In such a film, a sound changed while the Cut was being made is always the one
  you hear, and a bot looking at a trimmed scene is told the length it really has.

### New and improved

- Films that live on your Hermes host prepare each clip once, however many scenes
  show it, so a Cut made of several stretches of the same footage is ready much
  sooner.

## 0.363.3 (2026-12-29)

### Fixes

- An update no longer says it's done while a second Hermes dashboard on the host still runs the old plugin (a
  gateway with the Webapp on and a `hermes dashboard` beside it, as in Hermes' Docker image). It restarts that
  dashboard too and waits until both run the new version. The update that brings this fix can't do it yet: if a
  second dashboard is left, it says so, and you restart that one by hand once.

## 0.363.2 (2026-12-29)

### Fixes

- A bot's planned next step is no longer lost when Hermes turns its wake down
  or restarts much later, and no longer runs for work you stopped or resolved.

## 0.363.1 (2026-12-29)

### Fixes

- With the new way of working on, work no longer stalls once a review or
  another workstream finishes: a bot that planned a next step is woken to take
  it, instead of the result waiting in its Bot Chat until something else woke
  it.

## 0.363.0 (2026-12-29)

### New and improved

- A call from the Apple Watch can start in a fresh chat instead of the bot's Bot Chat, so a quick check-in doesn't
  carry a long conversation with it. Pick it on the Watch, with the Conduit update that adds it.

## 0.362.1 (2026-12-29)

### Fixes

- A bot's note or work update that Hermes joined to your next message could
  show as your own words in the chat, for good. Only your words show now, and
  messages already stored that way are put right when Hermes starts.
- When a guest stops a message that asked for their calendar, reminders or
  location, the bot hears that it was stopped, not that their device can't
  share.

## 0.362.0 (2026-12-29)

### New and improved

- Pulse can bring up the birthday someone keeps in another calendar, such as the Chinese or Hebrew one, and their
  anniversary: two weeks ahead, the day before and on the day. Each is off until you turn it on for that person in
  Conduit, under Settings > Calendar & phone > People. The next iPhone app version adds the switches.

## 0.361.0 (2026-12-28)

### New and improved

- When a bot's Bot Chat refused a workstream's report because access was denied, its card can now send just that
  notice again once access is back. The work isn't run again. The button comes with the next Conduit app updates.

## 0.360.2 (2026-12-28)

### Fixes

- When two profiles have a chat with the same ID, words sent into a running reply (a voice message, an update to a workstream or a Watch follow-up) no longer arrive more than once, or stay unsent, because of the other profile's agent.

## 0.360.1 (2026-12-28)

### Security

- A guest can fetch only the media of the bot they're chatting with, and only files Hermes itself would send as an
  attachment. Files shown to them earlier are checked again before they're sent.

## 0.360.0 (2026-12-28)

### New and improved

- A guest can ask your bot to call them with a reminder. It rings on their phone or computer with Answer and Decline, and says the reminder aloud once they answer. The first device to answer gets it and the others stop. Nobody answering leaves it there to read. On an iPhone it's a ringing notification, not a phone call: Silent mode silences it, and Answer needs the phone unlocked. It needs a newer Conduit on the guest's device; an older one shows the usual notification.

## 0.359.1 (2026-12-28)

### Fixes

- A confirmation showing a command or code with angle brackets in it, like
  `sort <input >output`, can be approved from its notification too.

## 0.359.0 (2026-12-28)

### New and improved

- A confirmation Hermes asks for can be approved or rejected from its notification, on the iPhone or the Apple Watch. Approve needs end-to-end encryption and Full previews, so the notification shows everything it covers (needs the next Conduit app).

## 0.358.0 (2026-12-28)

### New and improved

- Opening a Bot Chat or group chat on one device clears its unread dot on your
  other devices too, once their Conduit is updated.

## 0.357.6 (2026-12-28)

### Fixes

- A workstream kept saying "Bot will check" when its report was saved but may never have reached the Bot Chat. The
  plugin now tells that from a busy chat, which still gets its usual retry. The next Conduit app updates show it as
  "Delivery unconfirmed".

## 0.357.5 (2026-12-28)

### Fixes

- If Hermes refused to start a workstream before it got a chat, asking again could send the bot back to a chat that never existed. The bot can now start the same task again.

## 0.357.4 (2026-12-28)

### Fixes

- When Hermes stayed off for more than six hours just after one bot closed another bot's request, the bot that asked was
  never told. It's now told when Hermes is back.

## 0.357.3 (2026-12-28)

### Fixes

- When Hermes stopped just as one bot answered another, the request could show as done while the work waiting on it never
  got the answer. The answer now arrives after the restart, once. The same goes for a request that was closed or refused.

## 0.357.2 (2026-12-28)

### Fixes

- A voice message sent just as a reply finishes is no longer lost: it goes into the reply if that
  still can take it, and starts the next turn if not. What bots pass on to running work and what you
  add to a job from the Watch no longer stop there either.

## 0.357.1 (2026-12-28)

### Fixes

- A bot that asked another for work never heard it had gone quiet while the
  other bot's work couldn't be read. It's now woken after four hours.

## 0.357.0 (2026-12-28)

### New and improved

- A Live Page can open a file: tap a document it lists and Conduit opens it, ready to save. Only files already in that profile's Artifacts open, and the page never sees what's in them.

## 0.356.2 (2026-12-28)

### Fixes

- Work a bot asked another bot for could stop there, and the bot that asked
  waited for good, until you asked about it. Now, after half an hour with nothing working on it (four hours when that can't be
  told, as for a bot on your other Hermes), it's woken to find out where the
  work stands, without sending the work again. If that changes nothing, you
  get one notification.
- An answer from another bot was lost when Hermes stopped just before it
  reached the bot that asked. It's now brought over.

## 0.356.1 (2026-12-28)

### Fixes

- Asking again for a call at a time that just rang could ring your phone twice.
- Turning a paused call watch into a call at a time could start it again without
  saying so, if Hermes couldn't pause it.
- A call at a time given with seconds is set to the minute, the time it's said
  back as.
- A call in a few hours, asked for just before the clocks change, is said at the
  time your clock will show.

## 0.356.0 (2026-12-28)

### New and improved

- Conduit's app icon badge can count only what's urgent: chats waiting on
  you, and what Pulse brought up that's urgent, due today or overdue. Pick
  Urgent and due only under the Badge setting, once your Conduit app has it.

## 0.355.0 (2026-12-28)

### New and improved

- Ask your bot to call you at a time ("call me at 16:54", "call me in 20
  minutes") and it rings usually within two minutes of it, on your phone's
  clock. Before, it rang at the watch's next check, up to 10 minutes late.

## 0.354.1 (2026-12-28)

### Fixes

- In a Local Live call on a speech server that reads replies aloud (or with
  Hermes answers on), a cough or background noise no longer ends the reply. It
  pauses, and goes on from the sentence you were hearing unless you said
  something.

## 0.354.0 (2026-12-28)

### New and improved

- A guest can let a bot you share read their own iPhone or iPad calendar, Apple
  Reminders and location, to answer what they ask it. Everything is off until the
  guest turns it on for that bot, it only reads, and it needs a Conduit update on
  their device.

## 0.353.3 (2026-12-28)

### Fixes

- A call watch's allowed hours follow your phone's time zone instead of your
  Hermes host's, so a watch still calls at the right hours when you travel.
  Watches that wait for a time are told your phone's time too.
- New call watches and place rules on Hermes 1.x get the tools their runs need.
  Before, a run could have no way to check or to call, so it stayed quiet. If a
  watch or rule never called, ask your bot to set it again.
- Setting up a call watch or place rule no longer fails on a host whose guard
  plugin refuses tool calls that belong to no turn.
- Removing a guest's Apple Watch, or setting up a new one, no longer stops a reply that's running on their iPhone.
- A guest's Apple Watch switch request that arrived twice could end the Watch they had just let in.
- Starting the same task twice in Chinese, Japanese, Russian or another script that isn't Latin made two workstreams. The bot is now pointed to the first one, as in English.

## 0.353.2 (2026-12-28)

### Fixes

- A Pulse reminder with a time of its own ("@pulse remind me in 2 minutes")
  comes at that time. It could come up to five minutes late, or later while
  Pulse was still reading chats.

## 0.353.1 (2026-12-27)

### Fixes

- A bot that handed out the same task twice at the same moment no longer runs it in two workstreams: the second
  start is told which workstream already has it.

## 0.353.0 (2026-12-27)

### New and improved

- A guest's Apple Watch can take a Live call with a bot shared with them, once Conduit's Watch app offers it: your Hermes carries the sound through the push relay. It uses the same switch, checks and OpenAI key as guests' Live calls on their phone, needs the Watch sound helper you already set up for your own Watch calls, and carries one guest's Watch call at a time so yours still has room.

## 0.352.0 (2026-12-27)

### Fixes

- Removing a guest along with their Private chats no longer forgets that a guest
  started their Shared ones, which stay in Hermes.

### New and improved

- Your own chat lists can say which guest started a Shared chat, once the
  Conduit app is updated too. Private chats are never named.

## 0.351.3 (2026-12-27)

### Fixes

- Folder search on an SSH machine no longer loses what it found when one
  file there doesn't answer: that name is left out, and the search says it is
  cut.
- Recently Changed on an SSH machine keeps the files it had read when one of
  them doesn't answer.
- Hundreds of links to keys or passwords no longer end a search by name on an
  SSH machine early.

## 0.351.2 (2026-12-27)

### Fixes

- Tapping an approval's notification opens the chat that asked, on its approval, instead of an empty chat that
  says it couldn't be restored. A call about an approval and its row in Needs you open that chat too.

## 0.351.1 (2026-12-27)

### Fixes

- A message sent to a workstream while it runs a command no longer leaves its finished work marked blocked with no result
  card.

## 0.351.0 (2026-12-27)

### New and improved

- A guest can use the bots you share with them from their Apple Watch, also away from their iPhone (a Conduit update is needed). They turn it on in Conduit on their iPhone, and it can do no more than their iPhone can.

## 0.350.24 (2026-12-27)

### Fixes

- Do it on a Pulse card that a scheduled job added opens a new chat (or the
  Bot Chat picked in Settings > Pulse). Before, it went to the job's own chat,
  where Hermes refuses messages.

## 0.350.23 (2026-12-27)

### Fixes

- A bot whose name is its profile's with capitals ("Homie" for homie) now
  pairs under that name, not the computer's. Pair it again to rename one
  that's already paired.

## 0.350.22 (2026-12-27)

### Fixes

- A plugin that gets stuck when you type /new can't hold up a Hermes restart.

## 0.350.21 (2026-12-27)

### Fixes

- Testing the model that decides who hears about a finding now says it timed out when it was too slow. Before, it said
  the model couldn't be reached.
- An iPhone no longer stops ringing for Hermes' calls after a few missed ones, while the Apple Watch still rings. Each missed call told the iPhone to stop ringing after it already had, iOS closed Conduit for it, and after a few it held back Conduit's calls. An iPhone that has already gone quiet rings again once Conduit is reinstalled.

## 0.350.20 (2026-12-27)

### Fixes

- Typing /new in Conduit now tells Hermes' other plugins that a new chat took over (Hermes' session reset hook), so
  one that carries a hand-off note into the new chat can. Needs the next Conduit app or desktop version.

## 0.350.19 (2026-12-27)

### Fixes

- A model picked under Edit Bot > Work to decide who hears about a finding now works on a ChatGPT plan, Anthropic or
  Bedrock. Before, Test said it couldn't reach the model and nothing was passed between workstreams; only Automatic
  and other providers worked.

## 0.350.18 (2026-12-27)

### Fixes

- A guest's Live call that Hermes couldn't hold on to is closed with the key it was made with, also when the bot's key was changed right after.
- On a Live call, a bot's reply is no longer left unread when it's worded like the "couldn't start" notice, and a request that got through is no longer corrected when nothing had said it failed.
- A Watch call on Nous credits that reconnects just as its time limit runs out no longer counts as another of the day's calls.
- A Watch call's second try to connect is no longer refused at the day's limit because the first try was still being closed.

## 0.350.17 (2026-12-27)

### Fixes

- On an SSH profile, a folder with an unusual control character in its name
  could show the files of a folder named almost the same in search and Recently
  Changed, or be left out of them.
- On an SSH machine that is slow to answer, search and Recently Changed in the
  Folder tab could end in an error. They now show what they found in time.
- On an SSH profile, files that hold keys or passwords no longer use up the
  results of a search by name, which could hide the files you were looking for.

## 0.350.16 (2026-12-27)

### Fixes

- A plugin update no longer reports that it finished when git's settings on the host couldn't be written and the old version stayed. It fails with the reason, and works once the cause is gone.
- On Stable versions only, a `plugin.yaml` edited by hand no longer makes the plugin's update fail or skip a stable version it needs: the version now comes from the installed commit, not from the edited file.

## 0.350.15 (2026-12-27)

### Fixes

- Undo works after removing many artifacts with very long paths at once. Before, Hermes could refuse the Undo as too large.
- When a file can't be edited because its name ends in a tab or a line break, the message says so. It named only a space.

## 0.350.14 (2026-12-27)

### Security

- Turning Conduit's plugin off while a guest's reply is running no longer shows you their approval to answer, and a past-chat search that was running then no longer gives the guest's bot text from another guest's Private chat.
- Another plugin that answers for search results no longer undoes what Conduit takes out of a past-chat search. When that plugin loaded first, a guest's bot could get text from another guest's Private chat.

### Fixes

- With the plugin turned off, a guest can answer an approval in their own chat. Their answer was refused and the reply hung until it timed out.

## 0.350.13 (2026-12-27)

### Fixes

- On an SSH profile, Recently Changed in the Folder tab stayed empty for a
  folder with many thousands of files. It now works there, and like search it
  looks at the files nearest the top first.
- On an SSH profile, a search of a very large folder could end in an error, or
  leave things out without saying so. It now shows what it found, and says when
  it stopped early.
- On an SSH machine with BusyBox tools, such as Alpine Linux, search in the
  Folder tab never found anything inside files.

## 0.350.12 (2026-12-27)

### Fixes

- Typing just as a shell ended could disconnect the terminal before it showed the last lines and the exit status.

## 0.350.11 (2026-12-27)

### Fixes

- On the newest Hermes test builds, a long chat whose helper model is only paused for a few minutes no longer says that
  none is set up and to run `hermes setup`. It names the paused model and when it's back, as on the released Hermes.

## 0.350.10 (2026-12-27)

### Fixes

- A guest who changed a reminder's words just as it went out could get the old words in the chat and the new ones in the notification. Now both say the same, and the bot says when it's too late to change one.

## 0.350.9 (2026-12-27)

### Fixes

- With a context engine such as LCM-X, `/compress` and Compress Now no longer store another copy of everything they kept, which made a long chat open slower each time.

## 0.350.8 (2026-12-26)

### Fixes

- With LCM-X, a bot tidying its memory before a reply no longer looks stuck: Conduit shows "Compressing…" while it does.

## 0.350.7 (2026-12-26)

### Fixes

- Undo on a Pulse suggestion no longer sits on "Removing…" for a week when the phone doesn't pick it up. After 15 minutes
  the card says so, and Undo asks the same phone again.
- A Pulse suggestion whose time has passed is no longer offered to a phone that comes back later, and a tap on Add or Not
  now that a restart cut short no longer leaves its card stuck.

## 0.350.6 (2026-12-26)

### Fixes

- A Watch call on Nous credits that has to connect a second way counts as one of the day's calls, not two, and so does a call whose start timed out.
- A Watch call on Nous credits can no longer open again for a moment when its time limit runs out while it reconnects.
- A guest's Live call left open by a crash is closed at OpenAI even when the bot's voice has moved to another service since.
- A guest's Live call that OpenAI made but that couldn't start is closed at once, not left to run out.
- When a guest's request reaches a Live call late, the voice says it is running after all, before it reads the answer.

## 0.350.5 (2026-12-26)

### Fixes

- In Conduit's Folder, deleting, moving, duplicating or saving a file whose name ends in a space no longer acts on the file of the same name without the space. Before, deleting `plan.txt ` could delete `plan.txt` for good. A file with such a name can't be edited in Conduit, because Hermes reads the other one.
- In Source Control, staging, unstaging or discarding changes in a file whose name ends in a space no longer acts on the file without the space, and a repository whose folder's name ends in one is no longer taken for the one beside it.
- On an SSH profile, a folder whose name ends in a line break is no longer taken for the folder beside it, so changes and Delete from Host stay in the folder you opened.
- Moving or duplicating a link that sits outside the open folder is refused, as deleting one already was.
- Delete from Host on a slow SSH machine says how each file went instead of running out of time.
- An artifact removed twice, once with a slash after its path, comes back with one Put Back.

## 0.350.4 (2026-12-26)

### Fixes

- After a Hermes restart, workstreams that were cut off or waiting on a background job carry on by themselves again.
  Conduit asked Hermes to continue them a few seconds before it could take messages, so each stayed interrupted and
  the Bot Chat wasn't told either.
- A workstream started by a background job's late notice is no longer told at the same time that none will come.

## 0.350.3 (2026-12-26)

### Fixes

- On Stable versions only, a Hermes whose Conduit plugin is already newer than the stable version no longer reports its plugin update as failed. It says the plugin is current, keeps the version it has, and installs the next stable version as before.

## 0.350.2 (2026-12-26)

### Fixes

- Asking Hermes about an Inbox feed no longer misses reports when two feeds have the same name. It read only the first one, so it could say nothing was there while the other held a critical report. Now it reads both and can tell them apart.

## 0.350.1 (2026-12-26)

### Fixes

- With a context engine such as LCM-X, each compaction stored another copy of every message it kept, so a busy Bot Chat could take 20 seconds to open. A kept message now gets one stored copy, not one per compaction. Copies already stored stay, so a chat that is already slow doesn't get faster by itself.

## 0.350.0 (2026-12-26)

### Fixes

- A workstream whose background job finished without its notice arriving no longer sits there marked blocked. It's told
  once and goes on, also when a Hermes restart ended the job while its card said the bot still had to check it.
- A workstream that says how things stand while its background job still runs shows as waiting, not as something the bot
  has to check. The bot still hears what it said.
- Giving a workstream a new title no longer gets its next waits refused.
- A bot no longer starts more workstreams than its limit because some that wait on their own jobs weren't counted.

### New and improved

- Conduit can show how much more a bot can take on: how many workstreams are working, how many wait and go on by
  themselves, and how many more it could start now, by the same count that lets one start. Conduit apps that show it say
  so in the Work panel; bots see it too.

## 0.349.2 (2026-12-26)

### Fixes

- A workstream that has just started waiting on a job no longer shows "The model returned only a silence marker for a
  message that needed a reply" because another bot's message arrived, or its chat was condensed, during that turn.
  Something you wrote that got no answer still shows it, also when a bot's message came after yours.
- A workstream you write to now ends with a line to you when it goes on to wait, instead of nothing.
- A condensed workstream's own brief is no longer read as something you wrote, which could leave work that was only
  waiting marked "Bot will check", and two messages a compaction joined no longer show there twice.

## 0.349.1 (2026-12-26)

### Fixes

- When one workstream reports to several others, all of them now hear what
  matters to them. Without this, three or four reports could use up the hour,
  and a later warning, even an urgent one, was dropped.
- A workstream's note to one other workstream now goes out together with the
  rest of its report, and says why if it can't. Without this it was refused, and
  often sent to all of them instead.
- A bot's updates about its workstreams list each finding once. Without this,
  a finding passed to five workstreams appeared six times and pushed others out.
- A busy workstream sees every note waiting for it, not only the newest eight.

## 0.349.0 (2026-12-26)

### New and improved

- GPT-Live can run on your Nous credits: a third billing choice in Conduit, next to the ChatGPT plan and the API key, that says so on every call, has a daily limit of its own and stops billing when you hang up. It needs a paid Nous login on your Hermes server, and either `voice.gpt_live.auth: nous` or `voice.gpt_live.conduit_nous_billing: true` in the profile's config.

## 0.348.2 (2026-12-26)

### Security

- When the plugin's check of a past-chat search takes too long, the search now fails instead of reaching the bot
  unchecked, where a guest's private chats or a shared room could show up in it.

### Fixes

- One slow moment in the plugin no longer slows every step a bot takes for the next minute, or notes steps and
  questions that Hermes had already turned away. A check at the start of a turn can no longer hold it for good.

## 0.348.1 (2026-12-26)

### Fixes

- A Pulse suggestion no longer sits on "Adding…" for a week when the phone it was sent to never picks it up, as after a
  restore or a reinstall. After 15 minutes its card says so and has Add and Not now again. If another phone is in use by
  then, the card names it and Add sends it there instead, without adding it twice.

## 0.348.0 (2026-12-26)

### Fixes

- Deleting, moving or duplicating a link in Conduit's Folder acts on the link itself. Before, it deleted, moved or copied the file the link points to and left the link behind.

### New and improved

- Remove from Artifacts takes files, pages and links out of Conduit's Artifacts lists, one or several at once, and leaves the files, their saved copies and their chats alone. Show Removed lists them again, to put back.
- Delete from Host deletes artifacts' files from your Hermes host, one or several at once, after showing you every file that goes. A file that changed since you looked stays, and so do copies kept in Saved.

## 0.347.0 (2026-12-26)

### New and improved

- Ask Hermes to set up an Inbox feed for you: it can make one with a folder and push setting, or rename, move, mute or unmute one. Each change waits for your yes in the chat.
- Hermes can file its own reports in an Inbox feed you let it use, from a chat or a scheduled job, so each kind of report has its own unread count, folder and notifications. Every feed starts with this off. You allow it once per feed and can take it back at any time, and its reports are marked as Hermes' own.

## 0.346.1 (2026-12-26)

### Fixes

- A terminal that finishes while Code reconnects now shows its last output before the exit.

## 0.346.0 (2026-12-26)

### New and improved

- Choose, for each Inbox feed, which unread reports light the Inbox dot: all of them, warning and critical, critical only, or never. Every device follows the same choice, and the feed's own count, notifications and All unread stay as they are. The setting shows in Conduit apps that offer it; until you change it, nothing is different.

## 0.345.2 (2026-12-26)

### Fixes

- Updating the plugin from Conduit on a Hermes whose gateway hosts the dashboard no longer interrupts the gateway's shutdown, so its shutdown messages are delivered and its cleanup finishes.

## 0.345.1 (2026-12-26)

### Fixes

- In the Folder tab, a search of a very large folder could stop inside one big
  subfolder and miss a file close to the top. Search and Recently Changed now
  look at the files nearest the top first (not for SSH profiles yet).

## 0.345.0 (2026-12-26)

### New and improved

- Guests can make Live calls with a bot you share, once you turn them on for it. Calls run on your own OpenAI API key, which
  never leaves your Hermes, and end when you take back access. Each guest's call time and highest voice cost show in Guests.

## 0.344.0 (2026-12-26)

### New and improved

- A guest can ask your bot to remind them of something, once or on repeat. It comes to their own phone or computer at that time where they are, never to you, and it runs nothing on your computer. They can see, pause and delete their reminders in Conduit (a Conduit update is needed for that list). Revoking a guest or taking the bot away deletes them.

## 0.343.20 (2026-12-25)

### Fixes

- A workstream's result or a scheduled job's report no longer shows as your own message after a long chat is condensed, joined
  to a work update or to what you wrote next. Your words show on their own, a result alone keeps its card, and chats that
  already have such messages are put right once, when Hermes starts.

## 0.343.19 (2026-12-25)

### Fixes

- The chat list's preview, Pulse, and the quote of you that goes to another bot no longer take a bot's note for your words
  when Hermes stored the two as one message.

## 0.343.18 (2026-12-25)

### Fixes

- With the new way of working on, a bot's tool list no longer cuts off what asking and telling another bot do, so it can tell
  from the list that it can.

## 0.343.17 (2026-12-25)

### Fixes

- A finished workstream's card no longer says its bot still has to check it because several background jobs ended close
  together, or because Hermes restarted while one of its steps ran. A card already stuck on such a step is put right when
  Hermes starts.
- A workstream from before the new way of working no longer keeps saying its bot still has to check it after its report. It's
  reminded to say when it's done, and its bot to put finished work away.

## 0.343.16 (2026-12-25)

### Security

- In a very long shared chat, the result of a guest's background job that can't be traced to them no longer comes back with your bot's full tools.

## 0.343.15 (2026-12-25)

### Security

- A guest's limits now hold while Hermes reloads its plugins. For about a second after a start, or when a plugin was added, updated or turned on, nothing checked a guest's tool calls, so one could run a command you hadn't allowed them.
- Only the guest can answer an approval in their reply. Before, anyone with the chat open could.

### Fixes

- A Shared guest can reply in a chat you started: on Hermes 1.0 and later they could read it, but every reply failed. Their messages keep their own limits there, never yours: only the tools you chose for guests, and approvals go to them alone.

## 0.343.14 (2026-12-25)

### Fixes

- Opening a chat, its older messages and the app's lists no longer take
  seconds while Hermes is busy with other work: what the app waits on gets its
  turn five times sooner.
- The Pulse page no longer takes seconds to open while Hermes is busy: it
  opens with a fifth of the work it took.

## 0.343.13 (2026-12-25)

### Fixes

- A guest's Allow or Deny reaches the bot again: on current Hermes every answer was refused, and the guest's reply hung until it timed out.
- In a Shared chat, a guest's message waiting behind your turn no longer blocks your bot's tools or hides your own approval alert, and the bot no longer carries out your message again in the guest's reply.
- A gateway restart during a guest's reply no longer blocks that chat until you discard the lost turn: the guest can retry, and the next message goes through.

## 0.343.12 (2026-12-25)

### Fixes

- Opening a chat or a workstream no longer waits seconds behind the Work list
  while Hermes is busy: the list is read in a fraction of the time, and a
  workstream's chat is read again only once it changed.

## 0.343.11 (2026-12-25)

### Security

- A guest whose Can run commands and schedule jobs switch is off can no longer have the bot run code through its own
  browser tool or the Codemode plugin. Web search, reading web pages and the bot's helper agents work as before; turn
  the switch on for a guest who should have the bot's browser.
- Guests, Linked Rooms, the dictation list, group rooms' boards, kept reviews and restarting the dashboard now answer
  the dashboard's owner only, not a Hermes Desktop sign-in for a single profile.
- A Hermes Desktop sign-in for one profile is held to that profile by the plugin too, not only by Hermes.
- On a Hermes whose files are kept to one folder, a voice message is read only from there or from the chat's own
  attachments.

## 0.343.10 (2026-12-25)

### Fixes

- Memory plugins no longer save a workstream's brief, or what your bot passes on to it, as things you said. They're saved as Conduit's, and your own messages there stay yours. Facts already saved aren't changed.

## 0.343.9 (2026-12-25)

### Fixes

- When two bot notes reached a workstream at the same moment, they showed as one message that looked like yours. With the next Conduit update each shows as its own card, and anything you added beside them stays yours.
- In a very long chat, a bot's message could still look like yours after the chat was condensed. It keeps its card.

## 0.343.8 (2026-12-25)

### Fixes

- When the connection dropped just as a bot asked to work on your computer, the ask could stay on your phone for up to nine minutes after you answered it on the computer. With the next Conduit for desktop, it now leaves the phone.

## 0.343.7 (2026-12-25)

### Fixes

- In a workstream's chat, another bot's answer or note could turn into a message that looked like yours once the chat had been condensed. They show as cards again, in chats you already have too.
- A message you added while a bot was working could later show with Hermes' own markers around it. It shows as you wrote it again.

## 0.343.6 (2026-12-24)

### Fixes

- An older workstream you used again could say Done while it was still working, if its Bot Chat had been condensed since it was made. It now keeps saying it's working or waiting until it's really finished.

## 0.343.5 (2026-12-24)

### Fixes

- After Hermes restarted, a workstream that was waiting for a background job could wait forever, because the job had ended with the old Hermes and nobody told it. It now goes on by itself, checks where things stand and starts again only what's still needed.
- Restart Now in Conduit no longer leaves running workstreams stopped as if you had stopped them. They continue after the restart, or ask first when a step may have been cut off halfway.
- Jobs that Hermes ends while it shuts down are no longer reported as failed, and an update caught by the shutdown is sent afterwards.

## 0.343.4 (2026-12-24)

### Fixes

- A chat's unread dot no longer comes back after each progress note while its turn is still running; with a Conduit update it lights once, when the reply is ready.

## 0.343.3 (2026-12-24)

### Fixes

- With the new way of working on, a workstream that was only waiting for its own job could be marked blocked and wake the Bot Chat over nothing: once it had run for four hours, after 32 jobs, when its reply ended in `[SILENT]`, when a job ended as its turn did, or after a failed job it already knew about. Marked that way, it also missed the retry that recovers a job's lost notice.
- A finished workstream could keep saying Waiting: when it did one more thing after saying it was done, or when a job it had started ended while it wrote its report. It now says Done, and cards left that way by the first cause are corrected when Hermes starts.

## 0.343.2 (2026-12-24)

### Fixes

- Work a restart cut off while the bot was updating its task list now carries on by itself on a newer Hermes, instead of stopping to ask you.
- The Lock Screen names the step again when the bot updates its task list, a schedule or a background command on a newer Hermes, instead of saying "Using a tool".
- On an older Hermes, such as 0.21.0, a guest whose commands are off can no longer reach background commands or scheduled jobs.

## 0.343.1 (2026-12-24)

### Fixes

- With `ring_near_expiry` on, Hermes could call about an approval it had already stopped waiting on (#1883).

## 0.343.0 (2026-12-24)

### New and improved

- A new call setting, `ring_near_expiry` (off by default): an approval's call rings five minutes before the approval
  times out instead of a minute after it's raised (#1883).

## 0.342.2 (2026-12-24)

### Fixes

- A question Hermes asks now shows in Needs you when no phone is paired for push, such as over Direct Connection or with only Conduit for desktop. Before, it was missing from the list.
- With no phone paired for push, a question that runs out unanswered, or is asked while no app is open, stays in Needs you, as it does with one paired. Before, it was gone.

## 0.342.1 (2026-12-24)

### Fixes

- A bot's work updates and other bots' requests no longer show as your own messages after a long chat is condensed, and ones that already did are put right the next time Hermes starts.
- With the new way of working on, a workstream that writes a line beside [SILENT] while its job runs is waiting, not reported as finished.

## 0.342.0 (2026-12-24)

### New and improved

- Conduit for desktop's Run on this computer ask can be answered on your phone too, with the same Allow Once,
  Allow in This Chat and Don't Allow, and the first answer counts wherever it's given.

## 0.341.2 (2026-12-24)

### Fixes

- With the new way of working on, a question a workstream asked you stays open when a newer message never reached that workstream, a finished job is announced again after its chat was condensed, and a job started inside a code step is always waited for.
- A decision model's address is shown without any part that could be a key.

## 0.341.1 (2026-12-24)

### Fixes

- Conduit for Android on Direct Connection no longer loses replies and
  scheduled reports when the phone is offline for more than about ten
  minutes: when it's back, within a day, it hears of the newest one in each
  chat.
- Memory plugins could mistake a workstream report or another bot's note for your own words. Plugins that read the author when saving a completed turn can now tell them apart.

## 0.341.0 (2026-12-24)

### New and improved

- A new way for bots to work, in beta and off unless you or a TestFlight Conduit turn it on: you talk to each workstream directly, workstreams tell each other what matters, and results come to the Bot Chat without being retold. Each bot has its own switch in Edit Bot > Work, in a Conduit that has it.
- With it on, you choose the model that decides which workstreams should hear about a finding, and can test it. When that model fails, work carries on without it.

## 0.340.1 (2026-12-23)

### Fixes

- A plugin checkout on a branch of your own keeps following what it followed when Conduit asks its Hermes to stay on stable versions.

## 0.340.0 (2026-12-23)

### Fixes

- A chart in a card no longer stops updating over an empty slot among the labels
  its code works out.
- Text a card's code works out is no longer cut early, or through an emoji, when
  it holds many emoji.
- A Conduit too old for interactive cards no longer shows a table's bare headings
  where the card's code would have brought its rows.

### New and improved

- A voice message Hermes writes out can go as one upload: Conduit hands Hermes the recording and is done, and Hermes writes out the words and sends the message, even with the phone locked. Needs a Conduit that asks for it.
- Stable versions only now decides what your Hermes installs, not just what Conduit tells you about: with a Conduit that supports it, the plugin stays on the version that came with your app until the app updates, and Hermes' nightly update leaves it there. Every new version keeps updating as before.

## 0.339.3 (2026-12-23)

### Fixes

- A chart in a card no longer stands still when its code works out only the
  first of several series, such as actuals beside a fixed target.
- A chart no longer shows new labels over old values when only its labels
  could be worked out.
- A table in a card no longer stops updating over an empty cell or a long
  one, and one whose rows nothing can bring no longer shows as bare headings.

## 0.339.2 (2026-12-23)

### Fixes

- A chart in a card keeps following its controls when Hermes writes it a line that doesn't fit.

## 0.339.1 (2026-12-23)

### Fixes

- Over Direct Connection, a failed scheduled job with a long name read as an ordinary report in Conduit for Android: the word "failed" was cut off with the name.

## 0.339.0 (2026-12-23)

### Fixes

- Hermes hears it when a chart's line is left out, a table's columns can't be read, or Hermes Desktop drew a simpler chart.

### New and improved

- A card in a reply can be saved as a picture, copied as text, and its tables and charts saved as CSV files, with the
  values you set on it. Conduit needs an update to offer it.

## 0.338.0 (2026-12-23)

### Fixes

- With the terminal's replies turned off in Settings > Notifications, a reply in Hermes' terminal app still notified on Hermes v1.0.7 and later.

### New and improved

- An approval asked in a chat from a source you turned off waits 45 seconds for your answer there, and notifies only if it's still unanswered.
- Hermes knows when a message came from Conduit for Android, so cards, forms and spoken replies work there as in the other apps.
- A scheduled report that just shows in a Bot Chat now reaches Conduit for Android over Direct Connection too.
- GPT-Live takes a custom voice made in your OpenAI account, by its ID (`voice_…`).

## 0.337.0 (2026-12-23)

### New and improved

- Local Live's fast model can be told how much to think before it answers: `reasoning_effort` in its settings, `none` for no thinking. The next Conduit apps have it as Thinking, in Local settings. Thanks to Zerosignal84.
- Local Live's fast model can be sent extra request `headers` from the config file, so a hosted provider that asks for one can be the fast model.
- The fast model's requests now name the plugin in their User-Agent, so providers that refuse Python's default one accept them.

## 0.336.0 (2026-12-23)

### New and improved

- Interactive cards can hold charts and tables that follow what you change on them, like a loan's balance as you move
  the rate. Charts also gain eight kinds: stacked, donut, scatter, range, waterfall, histogram, combo and heatmap.
  Conduit needs an update to draw them.

## 0.335.0 (2026-12-23)

### New and improved

- A card in a chat can be kept as a Live Page: it stays interactive, keeps its versions, and its live values are looked
  up again when you open it. Hermes can publish one too. Conduit needs an update to show Keep.

## 0.334.0 (2026-12-23)

### New and improved

- A card Hermes writes into its reply can be filled from a tool that only reads, like your calendar, Maps or a weather
  service: the card shows right away and the numbers come in as the reply ends.

## 0.333.1 (2026-12-23)

### Fixes

- Pulse no longer gives a commitment a time you never said, such as four
  o'clock from "at the office for four hours", or another thing's date from
  earlier in the chat.

## 0.333.0 (2026-12-23)

### New and improved

- A card Hermes writes into its reply can ask for a picture by what it shows, like "sesame bagel": this computer finds
  one on the web and the card fills it in.

## 0.332.1 (2026-12-23)

### Fixes

- A card written in a reply shows a line worked out from its values with those
  values from the start, instead of "…", and keeps a tap button that was
  written with a target.

## 0.332.0 (2026-12-23)

### New and improved

- Hermes can write an interactive card straight into its reply, and Conduit draws it while the reply is still being written. Needs a Conduit that draws them.

## 0.331.2 (2026-12-23)

### Fixes

- A bot's work update that arrives while you're on a call follows Proactive boards again, as it does outside a call.

## 0.331.1 (2026-12-23)

### Fixes

- Proactive boards no longer asks for diagrams in a reply that is read aloud on a call or to a spoken message.

## 0.331.0 (2026-12-23)

### New and improved

- Proactive boards, a switch in Conduit's Settings > Chat for each profile, off by default (`display.conduit_proactive_boards`). On, Hermes draws a board or a diagram without being asked when a picture makes the answer clearly easier to understand, such as how a system fits together or the stages of a process, and keeps the explanation in its reply. Off, it draws as before.

## 0.330.3 (2026-12-23)

### Fixes

- An interactive card's saved text keeps its line breaks and the spaces at its
  ends, instead of coming back as one trimmed line when the chat is reopened.

## 0.330.2 (2026-12-23)

### Fixes

- In an interactive card, a cleared text field also stays empty when the card gave it a first value.

## 0.330.1 (2026-12-23)

### Fixes

- In an interactive card, a text field you clear stays empty instead of filling back in with its first value.

## 0.330.0 (2026-12-23)

### Fixes

- Pulse no longer takes "a bit" in Chinese written 一点儿, 一点一点 or 吃一点 for
  one o'clock when it checks a date said a few messages earlier.
- Conduit for desktop shows its notification for a failed turn the phone is
  told of, even when that turn's reply would have stayed quiet.

### New and improved

- A group room where a lead picks who answers can push only the lead's
  replies: the other members' replies stay in the room, and their approvals,
  questions and failed turns still push. Turn it on in Group Settings, in a
  Conduit that shows it.

## 0.329.10 (2026-12-23)

### Fixes

- Pulse no longer takes "a bit" in Chinese (早一点, 有一点) for one o'clock when
  it checks a date said a few messages earlier.

## 0.329.9 (2026-12-23)

### Fixes

- Pulse no longer takes a day for said in Chinese or Japanese when only its
  characters were, scattered over other words, and it keeps a date whose
  numbers are written in characters (下午四点) when it was said a few messages
  earlier.

## 0.329.8 (2026-12-23)

### Fixes

- Pulse keeps the day and time of an appointment when they're said apart ("Tomorrow we have the dentist at four") or a few messages before, so its reminder comes. They were dropped without a word.
- Pulse reads a chat two minutes after it goes quiet, instead of twenty, when you name a day in any language Conduit speaks, or in Bosnian, Croatian or Serbian. It only knew English, Chinese and Japanese.
- Hermes shows when to use each of Conduit's five skills. It listed bare names, so bots didn't know when to load them.

## 0.329.7 (2026-12-23)

### Fixes

- An approval asked by an agent that a workstream's helper agent started, after that helper's chat was compacted, now
  shows on the workstream's card too. Before, the workstream still read as working.

## 0.329.6 (2026-12-23)

### Fixes

- An approval a workstream's helper agent asks for now shows on the workstream's card, and its notification names the
  workstream. Before, the workstream still read as working.
- The approval and question notifications of a workstream started from a group chat are titled with its number and name
  ("W1 · Fix the export"), as every other workstream's are.

## 0.329.5 (2026-12-23)

### Fixes

- A card a bot writes out as text in its reply is shown even when its words hold raw line breaks or tabs.

## 0.329.4 (2026-12-22)

### Security

- In a shared room, another person's agent can no longer get past the tools you allow by leaving a raw line break in
  the text of a bundled tool call.

### Fixes

- A bot's card or other call no longer comes back as unreadable JSON when its text holds raw line breaks or tabs.

## 0.329.3 (2026-12-22)

### Fixes

- When a workstream carries out a decision again and reports it in the same words as before, its Bot Chat can now
  mark the decision as handled. Before, the repeated words counted as old evidence, so the full question kept coming
  back in the Bot Chat's notes.

## 0.329.2 (2026-12-22)

### Fixes

- A message typed in Hermes Desktop, the web dashboard or the terminal app on a
  recent Hermes gets its board as text there instead of cards only Conduit can
  draw, and its alert call waits as it does for any turn you're following at a
  screen.

## 0.329.1 (2026-12-22)

### Fixes

- A workstream asked for news while a background job runs, and that started a second job it can't be sure of, now
  tells its Bot Chat which one is in doubt instead of only "Still working."
- A decision whose choices were shortened is always shown to the Bot Chat in full.
- Where Pulse can't run because plugins are isolated, the plugin checks its settings every ten minutes instead of
  every tick.

## 0.329.0 (2026-12-22)

### Fixes

- A chat sent from Conduit that Hermes labels `cli` counted as the terminal's,
  so it got no boards, followed the terminal's notification switch instead of
  Conduit's, and held back alert calls as if you were at that terminal.

### New and improved

- The health skill knows the food names and entry ids that detailed nutrition
  readings carry from a newer Conduit on the phone.

## 0.328.2 (2026-12-22)

### Fixes

- A workstream waiting on a background job no longer reports itself finished when it's asked something meanwhile
  and answers that it's still working. Its Bot Chat hears once, when the job is done.
- An interactive card that fails with an enormous error no longer copies all of it out of the card, which could stop
  the other cards in the app too.

## 0.328.1 (2026-12-22)

### Fixes

- A chat with no title yet no longer makes the plugin search the session list
  before each tool call. Where that search is slow, tools could be refused.

## 0.328.0 (2026-12-22)

### New and improved

- Claude Code, opencode and other agents on your Hermes host can work in Conduit Studio: add `hermes conduit-push studio-mcp` as an MCP server and they get the same tool your bots have.

## 0.327.2 (2026-12-22)

### Fixes

- Answering one approval in a chat no longer clears the notification and alert call of another one still waiting there.
- On a call from the Watch, a memory note that ends in "…" is no longer left out.
- A bot's "still working" to a bot on another Hermes now says it's queued there, not that it was told.
- When a workstream waiting on a background job starts another one, its Bot Chat hears that the first job still
  runs, and that any agents it started will still report.

## 0.327.1 (2026-12-21)

### Fixes

- A follow-up to a workstream waiting on a build can return to the same verified running job instead of reporting that its completion notification could not be verified.

## 0.327.0 (2026-12-21)

### New and improved

- Family guests can use Classic calls with a compatible Conduit app. Speech stays on their device. The bot receives text with the same permissions and approvals as in guest chat.

## 0.326.1 (2026-12-21)

### Fixes

- A Bot Chat worker that explicitly reports only “Still working.” while a verified notified job runs can now wait without sending a premature finished update. Ordinary replies still come through.

## 0.326.0 (2026-12-21)

### New and improved

- A workstream waiting on a notified build or test can stay open without telling Bot Chat it finished or asking repeatedly whether the job is done.

## 0.325.0 (2026-12-21)

### New and improved

- A bot that's simply still working on another bot's request can save that update for the next chat instead of starting a turn. Answers and messages still get through as before. Bots can also ask for a shorter work status when they don't need the whole step log.

## 0.324.1 (2026-12-21)

### Fixes

- Guest approvals no longer send a second alert to the owner when the bot asks before the guest stream has identified its run. In a Shared chat the owner still gets the alert for their own run once it can be distinguished.

## 0.324.0 (2026-12-21)

### New and improved

- On a compatible Apple Watch call, use memory over cellular or Wi-Fi after setup without keeping the iPhone in reach. Turn memory off for the call without stopping audio or jobs. The other device learns of the change when it can reach the server.

## 0.323.1 (2026-12-21)

### Fixes

- When a shared bot is deleted or renamed, Conduit now tells the owner to remove it from the guest’s access rather than set it up again. Reusing its name does not grant the replacement to that guest. After repair, another device can join the same guest without changing the privacy of existing chats.

## 0.323.0 (2026-12-21)

### New and improved

- Usage Details now also shows the last reply’s speed, time to first chunk, cache usage and reasoning tokens when available, beside the chat's totals.

## 0.322.1 (2026-12-21)

### Fixes

- A Watch job start whose reply was lost can be checked on the same call before retrying, so the same work isn't started twice.

## 0.322.0 (2026-12-21)

### Fixes

- Pulse explains why it can't run with `plugins.isolation: host` instead of pointing only to a dashboard restart.

### New and improved

- Bot Chat repeats less when work reports or another bot’s pending asks are already in view. It can also refer back to a decision after the worker and coordinator verify the action, without removing anything from the conversation.

## 0.321.0 (2026-12-21)

### New and improved

- Bot Chat repeats less about unchanged work when the earlier details are still in context. Bots can also ask for a shorter work list with the same links.

## 0.320.0 (2026-12-21)

### New and improved

- Choose how often the work watch can read reports and wake up each bot in Edit Bot > Work > Coordination. The default stays at 30 reads and 12 wakeups per rolling hour. Lower limits can save tokens but skip checks or delay alerts. Higher limits can cost more. Each read attempt now uses a slot, even if it times out.

## 0.319.0 (2026-12-20)

### Fixes

- A waiting approval cleared from another device now reaches the room its alert showed even after
  the plugin restarts or evicts its saved routing.
- When recording what a call's work request did fails, the request now says it hit an error instead
  of claiming it was refused before it ran.

### New and improved

- Conduit can now remove or rewrite individual dictation words and corrections without replacing the
  whole list, so changes from one device reach every other device.

## 0.318.1 (2026-12-20)

### Fixes

- Renaming a device now updates the device name shown on the drafts and starred chats it already synced.
- Sharing a bot or adding one to a guest now names the first blocker when Hermes can't set it up yet (for example YOLO mode, an administrator policy, or unreadable MCP settings), instead of only pointing to Set up.

## 0.318.0 (2026-12-20)

### New and improved

- Memory providers that support saved call receipts can now recognize a retried turn and avoid recording it twice.

## 0.317.5 (2026-12-20)

### Fixes

- A Watch call no longer sends a change to a running job again when Hermes may already have received it.

## 0.317.4 (2026-12-20)

### Fixes

- Guest invites and new bot grants now check that room setup is complete and the API server is running. If a bot stops being ready before a guest joins, the invite stays usable until it expires.

## 0.317.3 (2026-12-20)

### Fixes

- An older push relay no longer causes a delivery error on every turn. Conduit tells you when the relay needs an update for cross-device notification clearing and checks again automatically.

## 0.317.2 (2026-12-20)

### Fixes

- A new device's invite for a guest who was removed now says the guest is gone, instead of asking you to set up their bots.

## 0.317.1 (2026-12-20)

### Fixes

- Sharing a bot with a guest now checks that the bot is set up for rooms first. Before, the guest could join, but every chat then failed with "Couldn't reach". A guest's refused requests now log their reason too.

## 0.317.0 (2026-12-20)

### New and improved

- A bot can now run up to 12 workstreams at once (raised from 6; default stays 4), set in Edit Bot > Work or with `--max-running`.

## 0.316.3 (2026-12-20)

### Fixes

- A guest fetching a file no longer waits for its timeout and resends when the host can't read its guest records: it is refused as unavailable instead.

## 0.316.2 (2026-12-20)

### Fixes

- A guest's file upload that fails its digest check now says so when the guest app asks about it, instead of "no upload", and a file swapped for another with the same size and date is no longer sent.
- A guest's file request no longer holds up other guests' requests while its chunks are sent, and a notification request no longer holds them up while the push relay answers.
- A guest's approval notification no longer arrives before the approval prompt itself.
- A guest's files shown from one of the owner's chats stop being offered once that chat is archived or deleted in Hermes.
- A late push refusal for an old pairing no longer clears a newer pairing on the same device, and a device that left while its pairing was being claimed is not paired.
- Guest upload refusals that can pass (an unfinished upload, a full disk or budget, an unknown upload) are no longer remembered for the same request, and the daily upload budget now resets at local midnight like the daily turn cap.
- Guest uploads still waiting are swept by the guest loop's regular housekeeping, and guest offers are pruned after their keep window.
- A Private guest chat shows the owner's own messages as the owner's, not the guest's.
- A locked guest ledger no longer holds the owner's tools for several seconds before answering.

## 0.316.1 (2026-12-20)

### Fixes

- A draft at the host's chat-sync size limit is now refused instead of being
  accepted and then dropped, and a sync that changes nothing clears expired
  cleared-draft markers from the file.
- The chat-sync snapshot now names the device that sent each draft and star
  (`by_name`) instead of discarding the device name.
- A handoff that the recipient's bot acknowledged is no longer marked
  uncertain when the sender's wake call times out afterwards.

## 0.316.0 (2026-12-20)

### Fixes

- In Conduit Studio, approving reference stills or a finished master no longer counts them as footage to insert into the Cut; shelf slots take an editorial role (reference, source, overlay, audio, review, master) and bots can classify an existing slot without changing its approval.
- Start here names a shelf slot and its version instead of a hash filename, and the Shelf's Waiting count no longer treats technical inputs (sources, overlays, sounds) as review requests.

### New and improved

- In Conduit Studio, a bot can link Board beats to source-range scenes in one transaction with a dry-run difference, read the Stage's selected scene with `stage_state`, and look at scene-local frames with `frames scene=… frame=…`.
- In Conduit Studio, when footage exists and no Cut is made yet, bots are told to offer "Build editable draft" or "Shelf comparison only" instead of deriving a timeline from every approved file.

## 0.315.0 (2026-12-20)

### New and improved

- A bot can hand the user's selected words or one file from a normal or Studio chat to another bot's Bot Chat, with a durable receipt and a link to the entry.

## 0.314.0 (2026-12-20)

### New and improved

- A guest invite also comes as a tappable https link (hermesconduit.app/join), so it opens from Messages, mail
  or the Camera; the invite rides after the `#`, which the site never sees.

## 0.313.0 (2026-12-20)

### New and improved

- Reading a chat, or answering an approval or a question, on one device now clears that notification from your other devices. On a relay before 0.35 the clear is ignored and everything works as before.
- Declining a call on the computer now stops the iPhone and Apple Watch ringing for it, without counting the call as answered.

## 0.312.0 (2026-12-20)

### New and improved

- A long Bot Chat call's side chat can now ask to start or close work or to ask or tell another bot: the request goes to the Bot Chat's coordinator, which owns it, with a receipt (accepted, queued, rejected or needing the user's words) that survives hanging up and a restart, and the coordinator's own work tool records what became of it.

## 0.311.1 (2026-12-20)

### Fixes

- GPT-Live voice memory recalls no longer miss their 750 ms deadline by default with a remote Hindsight reranker: the deadline is now configurable up to 2,000 ms (`voice_recall_timeout_ms`), late results are kept for the next turn of the same call, and a concurrent Hermes turn recall waits briefly so both no longer contend for the reranker.

## 0.311.0 (2026-12-20)

### New and improved

- Composer drafts and starred chats now sync across every Conduit signed in to your Hermes profile.

## 0.310.1 (2026-12-19)

### Security

- Guests could make a line look like another person's message or a retry notice that the bot saw but chat readers didn't. Those lines now appear as guest text.

## 0.310.0 (2026-12-19)

### Security

- A guest can fetch only the files shown to them in chats they can see, never files under the guest records or
  ones Hermes won't deliver.

### New and improved

- Guests can send and receive pictures, files and voice messages, see cards and bot pictures, and get
  notifications.

## 0.309.2 (2026-12-19)

### Fixes

- An answer in your own words now stays within 2,000 characters together
  with the note the bot adds to it. Before, the two together could reach
  about 2,300 characters.
- When the bot records your own words together with one of the question's
  choices, it now keeps your words. Before, it kept the choice and dropped
  your words.

## 0.309.1 (2026-12-19)

### Fixes

- The first reply after the update no longer loses its speed and provider when two Hermes processes
  share a profile.

## 0.309.0 (2026-12-19)

### New and improved

- Conduit can show which provider served each reply when OpenRouter or another
  aggregator picks one, beside the reply's speed (Settings > Chat > Show provider).

## 0.308.3 (2026-12-19)

### Fixes

- A bot that said "the deploy is running, I'll confirm" to another bot's ask
  used to close it, so the result reached only its own chat. It now says
  where an ask stands with `work_reply` `open`, which keeps the ask open, and
  a workstream's report for an ask says whose ask it answers.

## 0.308.2 (2026-12-19)

### Fixes

- A tap button whose label an interactive card changes is checked as a message, like a send button, so its label can't start a command or mention anyone.

## 0.308.1 (2026-12-19)

### Fixes

- An interactive card's bound text is cleaned the way the host reads it, and an empty value keeps the card's starting text, so a button never drops out from under the card. Reading saved card state answers "try again" instead of an error when the file can't be read.

## 0.308.0 (2026-12-19)

### New and improved

- Interactive cards keep what the user leaves on them: Conduit saves a card's state on the host once they stop changing it, so every one of their devices draws it the same, and Hermes hears the new values at the chat's next turn (`/boards/card-state`, capability `card-state`).

## 0.307.1 (2026-12-19)

### Security

- A guest's background helpers keep the guest's limits however many are running at once.

## 0.307.0 (2026-12-19)

### New and improved

- Hermes can build interactive cards: a card keeps its own values and runs a little code on your device, so
  a recipe scaler, unit converter or planner answers as you move its sliders, with no wait for a reply. They
  draw in a Conduit update; until then the card shows its starting values.

## 0.306.1 (2026-12-19)

### Fixes

- In Conduit Studio, a bot gives the prompt a generator made a picture, clip or sound from every
  time it publishes one, so you see it beside that version.

## 0.306.0 (2026-12-19)

### New and improved

- A question that waits on you can be answered in your own words, not only with its choices or a yes or no:
  Conduit's Other… on its card sends what you write, and the bot is told you picked none of what it offered.
  An answer you give in the chat or on a call is kept the same way.

## 0.305.0 (2026-12-19)

### New and improved

- When a bot asks to use your computer through Hermes' Execution on this computer (Hermes Desktop, or Run on
  this computer in Conduit for desktop) and nobody answers there, your phone now gets an Input needed
  notification saying which computer is waiting for your Allow and what the bot wants to do.

## 0.304.1 (2026-12-19)

### Security

- A guest's turns no longer run the terminal and its processes, code, scheduled jobs or desktop control on your computer,
  and their file tools keep out of your Hermes folder, unless you turn on Can run commands and schedule
  jobs for that guest.

## 0.304.0 (2026-12-19)

### New and improved

- Share a bot with family or friends who don't have Hermes. They join by scanning a code in Conduit, and you can revoke them at any time (Conduit app update needed).

## 0.303.6 (2026-12-19)

### Fixes

- When you allowed a bot's first action but your computer didn't answer in time, the bot was told you hadn't
  answered and to ask you again. It's now told the computer didn't answer.

## 0.303.5 (2026-12-19)

### Fixes

- When nobody answered the allow ask before a bot's first click it was told to confirm, the bot was told it
  wasn't known whether the click ran, and captured to check, which asked again. It's now told to have you
  allow it, as for any first action, and an allow ask turned down on the phone is a no, not another ask.

## 0.303.4 (2026-12-19)

### Fixes

- A true or false where an element number or [x, y] goes is refused with a note, instead of being sent to
  your computer.
- A bot's first click it was told to confirm now waits for the whole allow ask, and then the whole Click ask.

## 0.303.3 (2026-12-19)

### Fixes

- A pin whose save fails no longer leaves its file behind, so pinning the same file again keeps its name.

## 0.303.2 (2026-12-19)

### Fixes

- A bot's first click it was told to confirm on your computer now waits for both of your answers (allow
  the chat, then Click), instead of giving up partway.

## 0.303.1 (2026-12-19)

### Fixes

- When the pinboard's key can't be read, every pinboard action now says the key is the problem
  (naming the key file in use) instead of showing an empty board or saying an item is gone, and a
  pin that fails for it leaves no stray file behind.

## 0.303.0 (2026-12-19)

### New and improved

- A bot driving your computer through Control from Hermes can show you where something is: it outlines
  the control on the screen without pressing it, so you can do the clicking yourself.
- Before a click that sends, deletes or buys something, a bot can outline the target and ask you on the
  computer before it clicks.

## 0.302.1 (2026-12-19)

### Fixes

- A project pinboard with a damaged index.json reads as empty instead of failing,
  and a pinboard key that can't be read says so.

## 0.302.0 (2026-12-19)

### New and improved

- Projects have a pinboard: notes, files and links pinned on a project's page in Conduit are kept in a hidden
  folder inside the project (out of git), and every new chat there starts with the notes and a list of the rest.
  A chat already open hears in one line when something is pinned or changed.

## 0.301.6 (2026-12-19)

### Fixes

- A Grok Live or Local Live call on the speaker no longer hangs up when an
  answer runs past a minute: the host now waits for the answer to finish
  playing before it counts the call as idle.

## 0.301.5 (2026-12-19)

### Fixes

- A Conduit Studio note steered into a workstream's chat no longer shows on the board as something you said.
- When a Studio note lands right after your message in a Bot Chat, a work send still carries your words, and a
  steered message that opens with indented code keeps its indent.

## 0.301.4 (2026-12-19)

### Fixes

- When a switch of a workstream's model went through but its answer was lost, the next new work now also sets the Workstream Model's reasoning level in the same send, instead of one send later.

## 0.301.3 (2026-12-19)

### Fixes

- Linked Rooms and Links make far fewer connections and DNS lookups to the rooms mailbox.
- A send with no Idempotency-Key that finds its kept connection closed is no longer sent again, so a mailbox can't store it twice.

## 0.301.2 (2026-12-19)

### Fixes

- The Work panel's reads no longer send the id of every workstream chat the
  bot ever started each time: once Conduit holds the list, it comes again
  only when it changed, so a busy bot's reads stay small.
- New work a bot sends to an older workstream now runs on the Workstream Model
  as it's set in Edit Bot > Work, instead of the model that workstream started
  on. A model you picked in that workstream's own chat stays.

## 0.301.1 (2026-12-19)

### Fixes

- A Conduit Studio note steered into a chat's running turn is no longer passed to a workstream as the user's words.
- On a host serving several profiles, a profile's Telegram, Slack or email chat is recognised as one, so it can't
  send to or stop that bot's workstreams either.

## 0.301.0 (2026-12-19)

### New and improved

- A bot's picture changed on the Hermes host (by a script, say) now shows in Conduit within seconds, without
  a restart.

## 0.300.0 (2026-12-18)

### New and improved

- On a call, in a long Bot Chat's call's side chat or in another of the bot's chats, you can tell the bot
  to change or stop one of its workstreams ("use the revised numbers for the estimate", "stop working on
  the estimate"): it passes your words to that workstream as its Bot Chat would, says whether it went
  through, and asks which one first when two could be it. Chats on a messaging platform such as
  Telegram or Slack, where other people may write, can only look, and don't answer a question another chat asked.

## 0.299.4 (2026-12-18)

### Fixes

- A calendar entry's prep, Pulse's look ahead and what it holds for a place no longer ask you to approve a command
  or answer a question that Hermes asked about in a chat; Conduit shows the ones still waiting.

## 0.299.3 (2026-12-18)

### Fixes

- Pulse's morning brief, reports and follow-ups no longer ask you to approve a command or answer a question
  that Hermes asked about in a chat, which was often answered long before; Conduit shows the ones still waiting.

## 0.299.2 (2026-12-18)

### Fixes

- A decline sent to another Hermes' ask no longer goes missing when an answer to that ask was being written at the same moment, so that ask no longer waits forever.

## 0.299.1 (2026-12-18)

### Fixes

- An answer to another Hermes' ask, sent again after the first one couldn't get through, no longer loses to the note that said the first was lost: that note is taken back, so the ask isn't failed.

## 0.299.0 (2026-12-18)

### New and improved

- Conduit can check a sample against an unsaved event rule without sending an event, saving the rule, or starting a turn.

## 0.298.3 (2026-12-18)

### Fixes

- An answer or close from your other Hermes no longer gets lost when this Hermes can't read its Links file for a
  few seconds: it waits for the next pass instead of being dropped after three tries.
- A bot's answer to your other Hermes, sent again while the old one was being reported as undelivered, now goes
  out instead of being removed with the old one, and the other Hermes no longer hears that the old one was lost.

## 0.298.2 (2026-12-18)

### Fixes

- Turning the plugin off for one profile, or reloading it, leaves Hermes' live transcription as the other profiles
  need it, and a reload never adds your dictation words twice.
- A dictation word list with a broken timestamp loads again instead of failing every read and save.

## 0.298.1 (2026-12-18)

### Fixes

- A call from a long Bot Chat that asks another bot for help no longer goes nowhere: its side chat was told
  its coordinator would ask for it, but no coordinator hears from it. It now does the work itself, asks you
  when it needs to, and reaches other bots with message_agent, as the bot's other chats do (issue 1701).

## 0.298.0 (2026-12-18)

### Fixes

- An ask to a bot on your other Hermes no longer waits forever when its answer can't come back: if the Link
  ends or stops being marked as your own, or the answer couldn't be sent in time, the ask fails, the asking
  Bot Chat hears why, and you can resolve it in Conduit.

### New and improved

- Your dictation words and corrections from Conduit now reach Hermes' own speech to text: every
  recording and live transcription on this Hermes expects those names and terms.

## 0.297.1 (2026-12-18)

### Fixes

- On a GPT-Live call on a ChatGPT plan, the voice now follows the instructions
  set in the profile's `voice.gpt_live.instructions`; before, they were dropped.

## 0.297.0 (2026-12-18)

### New and improved

- The plugin tells Conduit which Hermes install it runs on, the same for every profile and every address, so a
  Hermes saved twice in Conduit is known as one from the start.

## 0.296.1 (2026-12-18)

### Fixes

- A bot whose Bot Chat gets cron reports that just show no longer looks days
  stale in the Bots list: each report moves the chat's date, and the line under
  the bot's name shows the report, by its job's name, rather than an old reply
  or "You: …".

## 0.296.0 (2026-12-17)

### New and improved

- A Bot Chat no longer notifies your phone when it answers another of your bots: its ask, its note, or a
  report from work done for that bot's ask. The bot that asked tells you once. A notification the bot writes
  with conduit_notify still goes.

## 0.295.4 (2026-12-17)

### Fixes

- A call's speech-server warm-up now gives up when looking the server up hangs, instead of leaving a stuck warm-up thread behind each call.

## 0.295.3 (2026-12-17)

### Fixes

- A maps lookup before location is shared no longer logs a read or makes an empty location store, and the note when no Conduit can open Apple Maps also covers one that hasn't been in touch lately.

## 0.295.2 (2026-12-17)

### Fixes

- A call's speech-server warm-up through a proxy now refuses a name this host resolves to a cloud metadata address, as the live voice does, and the log says when the server answered with a redirect it didn't follow.

## 0.295.1 (2026-12-17)

### Fixes

- Asking for directions before location is shared no longer leaves an empty location store behind, so a later question about place rules still says where to turn location on. Directions with no Conduit that opens Apple Maps now say it may not be paired yet, not only that it needs updating.

## 0.295.0 (2026-12-17)

### New and improved

- A call from Hermes now starts warming the profile's speech server before it rings, so a sleeping realtime-model host wakes and starts while the phone rings. It dials the same URL, model and key (inline or from the key file) the live voice does, and nothing the live voice would refuse.

## 0.294.0 (2026-12-17)

### New and improved

- Hermes can now offer Conduit's phone, calendar, contacts, photos, health, location, maps, Inbox feed, computer, Studio and room tools before you have shared what they read, and tells you how to turn each one on. Before, they were hidden until then, so asking for them got "there's no such tool", and a chat already open never saw them appear.

## 0.293.1 (2026-12-17)

### Fixes

- Pulse's prep for a calendar entry keeps every line in the card's words for an app that can't draw it, and
  `pulse status` says when it waits on memory, when the follow-ups' budget was spent, or what failed.

## 0.293.0 (2026-12-17)

### New and improved

- Pulse gets you ready for what's on your calendar: before a meeting or appointment it gathers what you already
  have about it (what you said in your chats, what Pulse remembers, the entry's notes) into a few lines on that
  entry's card, each naming where it came from, with Do it to work on it with Hermes. It comes with the morning
  brief, or the evening before for an entry before 10 AM, and only when there's something real to say.
- The Pulse screen says when Pulse lost sight of something you share with it: your phone's calendar and reminders,
  or where you are, not synced for two days.

## 0.292.0 (2026-12-17)

### Fixes

- **Windows home-relative backslash paths in card `media-uri`**: `MEDIA:~\screenshots\shot.png` and `~\screenshots\shot.png` now normalize to `MEDIA:~/screenshots/shot.png` (while still rejecting `..` traversal).
- **Length-specific note for overlong local `media-uri`**: local image paths exceeding the schema URL length limit now report `over <limit> characters` instead of a generic format-mismatch note.

### New and improved

- **Live card frame history ring (`live-card-frames`)**: `conduit_show` now keeps a bounded host-side ring (up to 12 frames per live card, 200 live cards, 7-day retention) under `<hermes_home>/cache/conduit-live-frames/` for `live` `media` and `composed` cards with gateway-local screenshots, surviving in-place file overwrites and served through the existing authenticated `/api/media` endpoint. Attached as `frames` once two or more frames exist for Conduits advertising `live-card-frames`.

## 0.291.0 (2026-12-17)

### New and improved

- Connector event rules can bring webhook deliveries into a Bot Chat too: a signed Linear or GitHub
  webhook, or an MCP event subscription, picked by route and event type, shown with its title and link.

## 0.290.4 (2026-12-17)

### Fixes

- A Studio answer that itself held `". Call ` and a line break no longer
  counted as your own message toward the film chat's Plan reminder.

## 0.290.3 (2026-12-17)

### Fixes

- Settings > Multiplayer's own-peers list says Room Links couldn't be read when
  links.json is unreadable, instead of listing a Link's agents as Hermes peers
  to mark.

## 0.290.2 (2026-12-17)

### Fixes

- An answer sent again after the plugin stopped mid-reply gets a fresh week to arrive, instead of the first try's.

## 0.290.1 (2026-12-17)

### Fixes

- An event rule's turn that Hermes refuses after queueing it now shows in the Bot Chat as a notice, tried again while the Bot Chat is busy, and an event a Bot Chat only rule took past the hour's limit counts as handed over.

## 0.290.0 (2026-12-17)

### New and improved

- Mark your other Hermes among a room's Hermes peers: Settings > Multiplayer in Conduit lists each Hermes that joined the rooms this Hermes hosts through Hermes' own peering, with a switch to mark it as yours. A room whose peers are all marked runs here without your room rules, as a room over your own Links does. The mark is this Hermes' alone; your other Hermes keeps its own (GET/PUT `/rooms/own-peers`).

## 0.289.1 (2026-12-17)

### Fixes

- Closing an ask from your other Hermes without an answer no longer lets a half-sent answer through.

## 0.289.0 (2026-12-17)

### New and improved

- An email, a Slack message or a message on any other platform Hermes serves can also show up in a bot's
  Bot Chat, as a notice or a turn, by rules you set in Conduit's Edit Bot > Events or ask the bot for.

## 0.288.2 (2026-12-17)

### Fixes

- An answer to an ask from your other Hermes is no longer lost if the plugin stops just as the bot answers.

## 0.288.1 (2026-12-17)

### Fixes

- A scheduled run whose job is muted now reads as muted in its Run history even with no chat to open, and a call's fallback push that
  never reached the relay shows its own failure instead of "may not have notified".

## 0.288.0 (2026-12-17)

### New and improved

- Each scheduled run now records what became of its notification: delivered, held back on purpose
  (the job's notifications off, nothing to report, a muted chat, your device's settings), failed
  and why, or uncertain when it may have arrived. Conduit shows it in the job's Run history, and
  a tool on the host can read it from the dashboard. No message text or device names are kept.

## 0.287.0 (2026-12-17)

### New and improved

- A Bot Chat can now ask or tell a bot on your other Hermes, over a Link you marked as your own: name it as
  "Nahida on Linux". That bot's Bot Chat does the work under its own settings and approvals, and the answer
  comes back as it does from a bot on the same Hermes.

## 0.286.5 (2026-12-17)

### Fixes

- In a group room with agents from other Hermes installations joined through Hermes' own peering, Run work,
  Ask me first and free/busy now work: their tools were hidden unless a Conduit Link room had been set up.
- After an update goes live without a restart, the plugin now says the dashboard still needs one while some
  of its older code (Pulse's included) is still serving, instead of reporting the new version as running.

## 0.286.4 (2026-12-17)

### Fixes

- A computer ringing for a call asks the relay how it settled once, and only
  while the call can still be answered: a relay that refuses or limits the
  read isn't asked again on every check for rings.

## 0.286.3 (2026-12-17)

### Fixes

- A computer still stops ringing for a call answered on the phone or the Watch
  when the process that sent the call has ended, or when the computer started
  listening after the call went out.

## 0.286.2 (2026-12-17)

### Fixes

- A computer ringing for a call stops when the call is answered or declined on
  the phone or the Watch, even if the stop push never arrives (relay 0.34+).

## 0.286.1 (2026-12-17)

### Fixes

- In a film's chat in Conduit Studio, the reminder to write the Plan no longer counts Studio's own note as your
  message when the note quotes an answer with an odd quote mark or a list of changes over several lines.

## 0.286.0 (2026-12-16)

### New and improved

- Media and composed cards in `conduit_show` can now show gateway-local images (such as agent screenshots inside the gateway's `images`, `screenshots` or `cache` folders), validated with `/api/media`'s rules and stamped with their modification time so live cards update frames in place.

## 0.285.3 (2026-12-16)

### Fixes

- When your own edits to the plugin conflict with an update, Hermes keeps them in a git stash: the update's notification now says so, instead of reading as a plain success.

## 0.285.2 (2026-12-16)

### Fixes

- A question Hermes asks now shows the same "(Recommended)" choice on your phone's card as it does in the chat. The card used to drop the mark.
- A question you answer in the chat or on the desktop comes off your Needs you list right away, so the phone no longer shows it a second time.

## 0.285.1 (2026-12-16)

### Fixes

- On a Bailian Token Plan whose Qwen Live settings are refused, the status names the plan's qwen-audio model instead of the pay-as-you-go one.

## 0.285.0 (2026-12-16)

### New and improved

- Qwen Live works on a Bailian (百炼) Token Plan: with the plan's sk-sp- key in DASHSCOPE_API_KEY,
  calls use the plan's qwen-audio realtime model and its longan voices, with no workspace to set.

## 0.284.0 (2026-12-16)

### New and improved

- In Conduit Studio, a bot in a film's chat is told when the Cut is behind what you approved (a shot
  playing an older version, approved footage or sound nothing plays), so it puts them in the plan.

## 0.283.1 (2026-12-16)

### Fixes

- In Conduit Studio, the Plan reminder counts your words in the film's chat more exactly: a note of
  Studio's that went in with your words no longer hides them, and finished background tasks aren't counted
  as you.

## 0.283.0 (2026-12-16)

### New and improved

- In Conduit Studio, a bot keeps the film's Plan written down as you talk in the film's chat: it's told what goes
  on each page, and nudged every few messages when nothing has been written since.

## 0.282.3 (2026-12-15)

### Fixes

- When you answer a call from Hermes on your computer, your iPhone and Apple Watch stop ringing too.

## 0.282.2 (2026-12-15)

### Fixes

- Moving a film of more than about 600 files between your computer and your Hermes host no longer stops partway with "Too many Studio requests". A move's files have a limit of their own, so a big move also leaves your bots' Studio work alone.

## 0.282.1 (2026-12-15)

### Fixes

- A bot's pet line with a huge number in it is refused or ignored instead of failing, a subagent
  without a session can't speak through the pet, and a plugin install missing its pet file asks for an update.

## 0.282.0 (2026-12-15)

### New and improved

- A bot with a pet can say a short line through it in Conduit (the new
  `conduit_pet_say` tool, offered only while the bot has a pet). The line
  shows in the pet's bubble on the desktop and beside its pet on the phone
  for a few seconds.

## 0.281.10 (2026-12-15)

### Fixes

- A Bot Chat's quick steps start counting their time again when Hermes turns down an approval nobody answered,
  instead of staying paused until the last step ends.

## 0.281.9 (2026-12-15)

### Fixes

- A background process's later reply keeps all of its words when the report before it is short, and a later turn with nothing new no longer tells the Bot Chat the workstream finished without a report.

## 0.281.8 (2026-12-15)

### Fixes

- An update that Hermes 1.0.4 loaded into the running dashboard while it waited
  for chats to finish no longer reads as failed after an hour of waiting.
- An update can be started again after a stalled download that came back ended
  without finishing, without restarting the dashboard first.

## 0.281.7 (2026-12-15)

### Fixes

- An answer from another bot reaches a busy workstream in the turn it's in, instead of sitting unread until that turn ends; while the workstream waits on you, it queues and the asking bot hears so.
- Answering an ask with a workstream's report no longer sends what it said to a later background-process notice in place of the report.

## 0.281.6 (2026-12-15)

### Fixes

- In Quick Things Here, steps that run together and each ask for your approval wait until you've answered them all, so the time between your answers doesn't count against the turn either.

## 0.281.5 (2026-12-15)

### Fixes

- When Hermes 1.0.4 loads this update into the running dashboard, the update
  no longer reads as failed halfway through, even though the version running
  it is older. Plugin 0.281.2 still did that on the update that brought it.
- An update whose download stalled can no longer come back to life and restart
  Hermes beside a newer update started after Hermes loaded the plugin in place.

## 0.281.4 (2026-12-15)

### Fixes

- Something you asked Pulse to bring up on a day comes at 09:00 on the days the clocks change, not 08:00 or 10:00, including ones you asked for before this update, and still on that day after you move to a zone to the west.

## 0.281.3 (2026-12-15)

### Fixes

- With Quick Things Here, the time you take to answer an approval no longer counts against the Bot Chat's quick steps, so a lookup that asked twice isn't handed to a workstream before its last step.

## 0.281.2 (2026-12-15)

### Fixes

- Finish Update asked from a bot other than the one the dashboard started
  with now restarts the dashboard and tells that bot how it went. Before, the
  update ran in that bot's plugin host, which restarts nothing, so after
  Hermes 1.0.4's nightly plugin update the dashboard kept running the old
  plugin until it was restarted by hand.
- On Hermes 1.0.4, Finish Update no longer reads as failed halfway through
  (with a push saying so) when Hermes loads the new plugin into the running
  dashboard; the update carries on to the end.
- After Hermes 1.0.4 loads an updated plugin into the running dashboard,
  Studio's video engine and the Desktop chats watch move to the new version
  instead of the old one running on beside it.

## 0.281.1 (2026-12-15)

### Fixes

- Bringing a film back from the host no longer stops on a file Studio was still writing, or one a stopped write left behind.

## 0.281.0 (2026-12-15)

### Fixes

- Conduit for desktop on a Hermes no phone is paired with now says it's there when it checks for confirmations, so that Hermes offers it cards and the tools only Conduit acts on; before, the check was turned away until a phone paired.

### New and improved

- On a Hermes no Conduit uses yet, your bot isn't offered the tools only Conduit can act on (pages, reactions, Done chats, workstreams), so its requests are smaller; Pulse's add tool is offered only while Pulse is on.

## 0.280.1 (2026-12-15)

### Fixes

- A film's send to your Hermes host that you stopped, but whose folder couldn't all be removed, now reads as stopped instead of still sending, and a file sent to it again says it was stopped.
- Bringing a film from your Hermes host back to your computer no longer fails with "No such file" when Studio there is still making its small copies for playback: those copies, its exports and the host's own session files stay on the host, as they do when a film goes the other way.
- A send whose answer was lost no longer fails when your Hermes host had already taken the film, and a send cut short while the host was putting the film in place is finished on the next try instead of being made twice.

## 0.280.0 (2026-12-15)

### New and improved

- Long chats with your bot use fewer tokens: the standing guidance the plugin gives each turn is told once while the chat still holds it, not again every turn.

## 0.279.1 (2026-12-15)

### Fixes

- Stopping a film's send to Studio on the Hermes host while the host was taking it no longer reports the send stopped while the film arrives anyway. The stop is refused once the host took the film, and the computer waits for its answer.

## 0.279.0 (2026-12-15)

### New and improved

- Pulse now reads your Bot Chats too, in its reports, what it remembers and its
  checks for things already done, so it no longer misses what you tell your
  bots there. Work updates and bot-to-bot asks stay out.

## 0.278.0 (2026-12-15)

### New and improved

- Your bot's requests are smaller: the instructions for drawing cards no longer carry every card's full layout, and the bot reads a card's layout the first time it fills one in a chat.

## 0.277.10 (2026-12-15)

### Fixes

- A scheduled job that reports back into the chat it was set up in could push twice when Hermes
  reported its run twice.
- A job you asked to be called about could call to say it stopped when Hermes closed its run's chat
  right after it finished.
- A Bot Chat's work update could carry the same line twice when another bot's plugins reloaded as
  that bot handed the line on.

## 0.277.9 (2026-12-15)

### Fixes

- When Hermes reloaded one bot's plugins (a plugin installed or turned on), a reply that bot had
  just sent to another bot's ask could wait for the next restart before reaching that Bot Chat.

## 0.277.8 (2026-12-15)

### Fixes

- Studio on the Hermes host no longer adopts a second send of a film it already holds; the computer keeps its own copy and is told why.
- A film whose folder was removed on the host, even while Studio was stopped, is let go, with its copy for the phone, instead of blocking a new send of it or crashing Studio's engine on its next save.
- A film's records are written whole when it moves, and a record that can't be read fails the move in words the computer shows in its own language.

## 0.277.7 (2026-12-15)

### Fixes

- A continuable scheduled job's push that opens its origin chat threads with that chat's own pushes after a
  compression, and waits for the report on a Hermes that names no turn too.

## 0.277.6 (2026-12-15)

### Fixes

- A Studio file whose sender went away partway through is refused instead of kept short.

## 0.277.5 (2026-12-15)

### Fixes

- A large upload to Conduit Studio no longer holds up the dashboard while it is written to disk.

## 0.277.4 (2026-12-15)

### Fixes

- Pulse: Undo on a card marked Done after Do it puts its follow-up check back, so the card no longer
  sits In progress with nothing checking on it.

## 0.277.3 (2026-12-15)

### Fixes

- A continuable cron notification now opens the job's captured origin chat, so Reply continues that conversation instead of opening the read-only cron run.

## 0.277.2 (2026-12-15)

### Fixes

- conduit_phone's status says a Focus that's been on a while may have ended,
  and to ask the phone with fresh: true when it matters.

## 0.277.1 (2026-12-15)

### Fixes

- The bot is told that another page of a site it has open in Conduit for desktop's browser loads
  in that site's tab, so the page before it is a back away.

## 0.277.0 (2026-12-15)

### New and improved

- In Conduit for desktop's shared browser, your bot can upload a file it has into a page: it puts the file
  in the page's file field, or in the picker a button opens, with no file picker for you to answer.

## 0.276.0 (2026-12-15)

### New and improved

- Conduit Studio's engine can run on your Hermes host: a film a bot starts there lives there, so it gets new
  cuts and you can direct it from your phone with your computer off. It needs Node 20 or newer and FFmpeg on the
  host, starts only while it has a film or a bot asks for one, and opens no port.
- Conduit Studio can move a film between your computer and your Hermes host, when you ask from the film's menu:
  files the host already has (a bot's own clips) aren't sent again, and you see the space it takes first.

## 0.275.2 (2026-12-14)

### Fixes

- In Conduit Studio, a computer back after a month away under a new id (a
  reinstall) is still found by its name for the bots that worked with it,
  now that computers unseen for a month leave the list.

## 0.275.1 (2026-12-14)

### Fixes

- In Conduit Studio, a computer that died or was retired without turning
  Studio off no longer keeps its films forever: after a week unseen, another
  computer can take a film over or forget its copy.

## 0.275.0 (2026-12-14)

### New and improved

- Conduit for desktop opens the films Studio's engine keeps on your Hermes host, at full quality, and you direct
  them there as you do on your phone.

## 0.274.0 (2026-12-14)

### New and improved

- Conduit Studio's engine can run on your Hermes host: a film a bot starts there lives there, so it gets new
  cuts and you can direct it from your phone with your computer off. It needs Node 20 or newer and FFmpeg on the
  host, starts only while it has a film or a bot asks for one, and opens no port.

## 0.273.0 (2026-12-14)

### New and improved

- Pulse's Not now can put a card off for 30 minutes, even across midnight. The card can return after that delay without a push.

## 0.272.3 (2026-12-14)

### Fixes

- Conduit Studio's copy of a film on your Hermes host can no longer be left
  half removed when your computer writes to it while it's being removed, and
  a forgotten copy waiting to be cleared out no longer pushes another film's
  previews off the host.

## 0.272.2 (2026-12-14)

### Fixes

- Conduit Studio removes a film's copy on your Hermes host whole or not at
  all, and clears out files a restart cut short even when nothing new is sent.

## 0.272.1 (2026-12-14)

### Fixes

- Conduit Studio's copy of a film on your Hermes host no longer keeps an
  upload cut short by a restart, no longer takes a phone change for a film
  your computer just removed, and refuses a number that would break the film.

## 0.272.0 (2026-12-14)

### New and improved

- Conduit Studio keeps a copy of each film on your Hermes host: its plan,
  small previews and what you did on your phone, so Conduit on the phone can
  follow a film while your computer is off. Your computer applies what you
  did there the next time Studio is open. A hosted Hermes keeps none.

## 0.271.1 (2026-12-14)

### Fixes

- Updating the plugin from Conduit while a bot other than the default one was
  open no longer fails with "Plugin 'conduit_push' was not found": the update
  reaches the main install every bot shares.

## 0.271.0 (2026-12-14)

### New and improved

- Conduit can list what a self-improvement review (an automatic one or /refine) added, changed or removed in
  memory, the user profile and skills, and open the file each change landed in.

## 0.270.1 (2026-12-14)

### Fixes

- A Pulse card whose Do it is being followed stays tied to its remembered item when a report's plain line and then a pick both update it, so Done on it closes the item right away.

## 0.270.0 (2026-12-13)

### New and improved

- In Conduit Studio, your bot plans each shot with how it's shot and how long
  it runs (`conduit_studio` action `board`: `camera`, `seconds`), ties a
  prompt it asks you to generate to its shot and generator (`need`: `beat`,
  `tool`), and says which prompt a version it publishes was made from
  (`publish`: `prompt`, `tool`). Studio shows them in the Plan's shot list and
  under For you to generate.

## 0.269.0 (2026-12-13)

### New and improved

- In Conduit Studio, your bot reads and writes the film's Plan (`conduit_studio`
  action `page`): pages such as Start here, Script, Characters and look and
  Decisions, which hold the film written down. Joining a film now hands your
  bot its Start here page and where the film stands, so it knows what's going
  on without asking.

## 0.268.2 (2026-12-13)

### Fixes

- A `computer_use` call sent to the user's computer (`device="user"`, Run on
  this computer in Conduit for desktop) no longer waits for, or holds, the
  bot's own screen while another chat is using it.

## 0.268.1 (2026-12-13)

### Fixes

- With Run on this computer on in Conduit for desktop, a bot is no longer told
  not to use `computer_use` on the user's computer: `computer_use` with
  `device="user"` reaches the same computer as `conduit_user_computer`.

## 0.268.0 (2026-12-13)

### New and improved

- In Conduit Studio, a note on a shelf asset can carry several numbered marks,
  each on its own frame, and your bot reads them by number.

## 0.267.1 (2026-12-13)

### Fixes

- Conduit Studio: a Bot Chat note from Studio could hold the request for as long as a running turn took, and a Hermes that can't look up its Bot Chat answered with an error page. It now waits at most 10 seconds, and any failure answers briefly so Studio tries again later.

## 0.267.0 (2026-12-13)

### Fixes

- Conduit Studio: bots could name a clip's frames at the Cut's rate or counted from 1, so the frame they meant wasn't the one the user saw in Studio's Shelf. The `conduit_studio` tool now says a clip's frames count from 0 at its own rate, and that `find` gives that rate.

### New and improved

- Conduit Studio can leave a note in a bot's Bot Chat, with no turn, so the Bot Chat says where a film stands: when
  film work moves to the bot's chat for the film, and when a cut is approved.

## 0.266.5 (2026-12-13)

### Fixes

- GPT-Live's fallback to Codex's GA endpoint no longer sends the `OpenAI-Alpha` header, which GA rejects with a 400. An account that GA serves is no longer told that ChatGPT doesn't offer GPT-Live.

## 0.266.4 (2026-12-13)

### Fixes

- A GPT-Live call whose briefing is too long for ChatGPT's session no longer gets all of it in dozens
  of pieces after the call starts, which the voice could answer one by one. The session takes as much
  as fits, the chat's earlier turns giving way first, and only the rest follows.
- A ChatGPT account that has used up its GPT-Live allowance is told so, with when it resets, instead
  of being asked to check its Codex sign-in.

## 0.266.3 (2026-12-13)

### Fixes

- Done on a Pulse card that was just updated about a task now closes the task too, and an update due today is no
  longer held back by a newer card about the same task.

## 0.266.2 (2026-12-13)

### Fixes

- Pulse no longer folds away fresh news about a task whose Do it it is still following: the news goes on that card.
- Pulse no longer joins two tasks due the same day when the second only adds another task to the first one's words.

## 0.266.1 (2026-12-13)

### Fixes

- One commitment no longer shows as several Pulse cards: a report line about something Pulse remembers keeps to
  its open card, a follow-up folds that thing's other cards into the one it updates, and cards left over from
  older versions fold away.
- A recurring scheduled job that reads the same thing twice (the same task, due the same day, in nearly the same
  words) no longer makes Pulse remember it twice.

## 0.266.0 (2026-12-13)

### New and improved

- In Conduit Studio, a bot gets a chat of its own for each film, titled "<film> · Studio". Studio sends its notes there, and you talk to the bot there from Studio. The chat isn't a workstream and never counts toward the bot's limit, and conduit_studio now tells the bot to say anything about the whole film there.

## 0.265.0 (2026-12-12)

### New and improved

- In Conduit Studio, a bot can ask you for something it can't make, like a shot you generate elsewhere: it shows on the shelf with the prompt to copy, and the file you drop there goes straight to the bot.

## 0.264.0 (2026-12-12)

### New and improved

- In Conduit Studio, a bot can suggest a change right on the picture, in blue, pointing at what it means; you try it in the working cut, compare before and after, then keep it or dismiss it, without leaving Studio.

## 0.263.0 (2026-12-12)

### New and improved

- In Conduit Studio, a bot puts every image, clip and sound it makes on the shelf as soon as it exists, so you review, compare and approve them in Studio; one you approved in its chat shows there as approved in chat until you confirm it, and the bot hears what you approved or turned down.

## 0.262.0 (2026-12-12)

### New and improved

- In Conduit Studio, a bot can ask you about a change, or answer what you wrote, right on that change in Studio, and start a conversation about the whole film there, so you never have to switch to its chat while you work on the video.

## 0.261.1 (2026-12-12)

### New and improved

- In Conduit Studio, a bot can write the film's idea in a sentence or two at the top of the Board, and it hears which sounds you meant when you select part of the sound lane.

## 0.261.0 (2026-12-12)

### New and improved

- In Conduit Studio, a bot working on your video can show its plan step by step, with progress on the step it's on, so you can watch it work in the Room and on the Stage.
- A bot reading your Studio changes now also gets the shape you drew on a held frame, a change to the cut between two shots, or a note about the whole film.

## 0.260.1 (2026-12-12)

### New and improved

- Hermes can now read detailed Health measurements for a specific time window and continue past the first 500 readings when needed.

## 0.260.0 (2026-12-12)

### New and improved

- Pulse can bring up a critical report from your Inbox feeds that nobody has read yet, with Open Report on its card. The card goes away once you read the report, on any device.

## 0.259.1 (2026-12-12)

### Fixes

- With a push proxy set (CONDUIT_PUSH_PROXY) that Conduit can't use on this host, voice calls (Grok, Gemini, Qwen and GPT Live, Local Live, the Watch), the speech server and pairing now refuse to connect and say the proxy couldn't be applied, instead of quietly going around it.
- On a host that manages the Conduit plugin (CONDUIT_PUSH_MANAGED, or Hermes' own managed mode), Conduit no longer restarts Hermes or turns the plugin on for other profiles. A restart still goes ahead when a copy the host installed is waiting for one.

## 0.259.0 (2026-12-12)

### New and improved

- A bot working in Conduit Studio can find the beats and hits of the Cut's music, and how far each cut is from a beat, so it can cut on the beat.

## 0.258.1 (2026-12-12)

### Fixes

- A call from a call watch or another scheduled job now gets your requests done. The job's own chat takes no messages, so Conduit runs what you ask on the call in a new chat of its own, with the job's latest messages for context, instead of handing it to the job where Hermes refused it and the call went quiet. Needs Conduit's update too, and relay 0.31.1 for a pairing without end-to-end encryption.

## 0.258.0 (2026-12-12)

### New and improved

- Inbox feeds: give your own scripts and services (a backup job, Home Assistant, a server check) a feed each in Conduit's Inbox and they post reports to it over HTTP, with a title, a Markdown body, a severity and links. Each feed has its own unread count and push setting, a report stays unread until you open it, and Hermes can read them with the new conduit_feeds tool. Feeds need nothing from Hermes' own config and never restart it.

## 0.257.0 (2026-12-11)

### New and improved

- A bot working in Conduit Studio can flip, crop, move, zoom, turn, shake, speed up, slow down, reverse and freeze a scene, lay a picture or clip over it, and flash or dip to a colour, with values that change over time, instead of making the clip again outside Studio.
- A bot can put sound effects and a voice under the Cut, set the music's level and fades, and lower the music under a line.
- A bot can change one value on one scene alone, and a change made against an older plan is refused, so two bots never undo each other.

## 0.256.0 (2026-12-11)

### New and improved

- A bot working in Conduit Studio can trim in seconds or in a clip's own frames, change one scene without sending the whole plan, and set the Cut's frame rate to the footage's, so 24 fps clips are cut on their exact frames.
- A bot can look at the Cut in Studio: frames at any moment, at full size, or a contact sheet of a stretch, each saying which scene it is.
- A bot can narrow Studio's sources list and mark files that are copies of the same clip, so each clip is listed once.

## 0.255.4 (2026-12-11)

### Security

- With redaction on, a question's answer choices no longer pass through the relay. Opening Conduit still shows them.

### Fixes

- On Hermes 1.0 and later, settings Conduit saves wait for Hermes' own config lock again, and open questions are found before Hermes loads its older module.
- A speech server list, a host name or a first-use check that failed to read once no longer stays empty until Hermes restarts.
- Pulse reads each profile's own time zone when you change its levels.
- A Gemini Live error no longer passes Google's raw message on to the app.
- Studio and PC Control no longer hold up the dashboard while they check for waiting work, and a Studio delivery with a long speaker name, an odd file name or broken pictures is handled cleanly.

### New and improved

- Cost limits: the work watch reads at most 30 reports an hour, Pulse starts no new reserve work once it has spent its daily 60,000 tokens (work already running can go past it), GPT-Live's 20 API calls a day now hold across restarts, and a Bot Chat isn't woken when Conduit can't check what its reply claimed.

## 0.255.3 (2026-12-11)

### Fixes

- A bot that worked in Conduit Studio before finds the computer again after Conduit there comes back under a new id, instead of saying Studio isn't open while it is.
- A bot working with you in Conduit Studio does it in its own chat, however many steps it takes, instead of handing the work to a workstream.

## 0.255.2 (2026-12-11)

### Fixes

- A call the relay couldn't take (every try failed) now still rings Conduit on a computer. Before, it only fell back to a notification and no computer heard it; Settings' test call does the same, and says a computer rang.
- An app that checks the waiting list without a relay pairing can now tell when a reply finished: the list also answers the recent finished replies that weren't kept quiet, leaving out a turn that failed or was stopped.

## 0.255.1 (2026-12-11)

### Security

- The speech server and Local Live's fast model connect to the address Conduit checked, so a name that looks up differently the second time can't send them somewhere else.

### Fixes

- On a hosted Hermes, asking for source control no longer counts against the Git rate limit.
- A request that names two different profiles in conduit_profile is refused instead of acting for one of them.

## 0.255.0 (2026-12-11)

### Security

- The Folder no longer shows or changes Conduit's own key files and databases, and the speech server's key file can't be one of Hermes' or Conduit's own secrets.
- On a hosted Hermes (one that keeps its files in one folder, the official Docker image included), Conduit Studio reads and writes only inside that folder, and the Folder keeps out of repository folders such as .git. Update soon if your Hermes is hosted.
- Linked Rooms ignores a message it already took, or one older than the rooms mailbox keeps anything, so an old message can't be delivered twice.

### Fixes

- Source control is off on a hosted Hermes, as terminals already are there.
- A Hermes Desktop sign-in for one profile no longer reaches the plugin's update, terminal settings, Watch audio setup or pages from the host, which answer the dashboard's owner only.
- A speech server or Local Live fast model can't be set to a cloud provider's metadata address.
- Preparing GPT-Live on the Watch gives pip and uv their own settings (a mirror included) but no longer Hermes' model keys.

## 0.254.2 (2026-12-11)

### Fixes

- A Watch call to a bot no longer waits up to 10 minutes for its Bot Chat to finish a turn that already ended. This could happen after Hermes was slow to let go of the chat while another device's reply was still streaming.
- A Bot Chat no longer rereads finished work older than 30 days on every turn; that work was never shown, only read and set aside.

## 0.254.1 (2026-12-11)

### Fixes

- A Studio bot is told up front that a Board beat follows at most 12 shelf slots, as many as Studio keeps. Before, it could name up to 50 and Studio quietly kept only the first 12.

## 0.254.0 (2026-12-11)

### New and improved

- Studio bots can see a production's footage and audio, which stretches the Cut uses and which it leaves out, write and read transcripts so you can follow along and point at lines, set where the song comes in, and lay out the beats on Studio's Board.

## 0.253.0 (2026-12-11)

### Fixes

- Pulse's cards, reports, morning brief and what it remembers come in the language you write in. Before, a host whose chats aren't in English got some of them in English a few times a week.

### New and improved

- Each item in the morning brief has Done and Not now in Conduit: Done closes it, Not now keeps it out of the brief and the report for a week. Before, an item stayed in the brief every morning with no way to clear it.

## 0.252.0 (2026-12-11)

### New and improved

- Bots can work with you in Conduit Studio on your computer: join a production (or start one when you ask), get the changes you send on exact frames with pictures of them, close each with what they changed, put their images, clips and audio on the shelf, fetch other agents' files, and lay out the Cut. Needs Conduit for desktop with Studio on.

## 0.251.0 (2026-12-11)

### New and improved

- A message you send from Conduit for desktop now shows its progress on your iPhone's Lock Screen and in the Dynamic Island too, as one sent from the iPhone does: what Hermes is doing, how long it has run, its tools and context. The chat's name and the bot's name reach the iPhone end-to-end encrypted. Needs Conduit for iPhone with Lock Screen progress on, and relay 0.30.

## 0.250.1 (2026-12-11)

### Fixes

- A Watch call's request to a bot no longer, once in a while, waits on the bot's Bot Chat as busy when nothing runs there, or goes in behind a turn from another device, after an earlier request in that chat had ended.

## 0.250.0 (2026-12-10)

### Fixes

- Apple Watch calls on Local Live work again on Hermes 1.0. A call to any bot but the default one was refused ("Hermes couldn't take that just now"), and on the default one the reply never came back to the Watch.

### New and improved

- A Watch call to a bot now runs in that bot's Bot Chat, with your typed messages, instead of a separate "Watch call" chat: Local Live's turns and the requests a call hands to Hermes alike. A bot with no Bot Chat yet keeps a chat of the call's own.

## 0.249.8 (2026-12-10)

### Fixes

- On a morning with nothing still open, the brief no longer says that what it remembers about you is waiting on a card, and it keeps what it remembers about today's events with them.

## 0.249.7 (2026-12-10)

### Fixes

- A reminder for something Pulse already had a card about no longer adds a second card beside it, the same thing under Today and Overdue. The reminder now goes on that card, at the top as new.
- The morning brief's Still open no longer lists things Pulse remembers about you, or things you're interested in, as if they were unfinished. They have nothing to do, so they're left out there.

## 0.249.6 (2026-12-10)

### Fixes

- A recurring call watch whose call came while Call when I ask was off now rings on a later run once you turn it back on, if what it watches is still happening. Before, it stayed silent until the event ended and came back.
- A host default of off for bot workstreams no longer lapses for a moment when its file can't be read; a defaults file that isn't valid JSON is no longer read again on every call.

## 0.249.5 (2026-12-10)

### Fixes

- Finished work your bot never heard about no longer drops out of its note after a quiet day. When more than six workstreams finished while the bot was busy, the extras were lost if the next message came a day later; now they are listed over the following turns, oldest first, for up to 30 days.

## 0.249.4 (2026-12-10)

### New and improved

- On `hermes dashboard`, Conduit now tells the messages Hermes queued itself (a goal's continuation, background results) from yours in a chat's queue, and folds a run of the same automated words into one row.

## 0.249.3 (2026-12-10)

### Fixes

- A chat with a standing goal could pile up several identical "Continuing toward your standing goal" turns in its queue, one for each turn that ended while another waited, and each spent a turn of the goal. One now waits at a time.

## 0.249.2 (2026-12-10)

### Fixes

- A host workstreams default that couldn't be read once was remembered as no default for a couple of seconds. It's now read again on the next call.

## 0.249.1 (2026-12-10)

### Fixes

- A bot with no Work settings of its own read the host's workstreams default from disk on every tool call. It's now read every couple of seconds at most.

## 0.249.0 (2026-12-10)

### Security

- The Hermes tools Conduit runs for itself went around other plugins' tool guards: a card Hermes wrote out in its reply instead of showing it, the scheduled jobs behind call watches and place rules, the voice modes' web search, and the vision step of a look at the shared browser. Each now runs as a normal tool call, so a guard plugin on your host can refuse it.
- Loading the plugin in one profile could link or copy it into another profile that hadn't turned it on, and move that profile's old Bot Chat under its gateway. Both now touch only profiles that list the plugin in plugins.enabled.
- Local Live's key for your speech server was made even with no speech server set. It's now made only once the profile has one.

### Fixes

- Hermes could set up a call watch with calls off in Conduit, though its call could never ring. It now says calls are off instead.

### New and improved

- Bot workstreams can be turned off, or set, for every bot on a host at once: `hermes conduit-push work off --default` covers each bot that never picked a setting, new profiles included, and `--all` sets every bot's own setting too. Workstreams stay on by default.

## 0.248.2 (2026-12-10)

### Fixes

- GPT-Live on some ChatGPT plans (Go, for one) failed with a bare "HTTP 404". The plugin now tries ChatGPT's newer voice endpoint after that 404 too, and when ChatGPT turns the account away there as well, it says ChatGPT didn't offer GPT-Live to the account instead of only a number.

## 0.248.1 (2026-12-10)

### Fixes

- A workstream's background processes started before its chat was compacted were left out of its count, and the Resolved list's Work strip showed none.

## 0.248.0 (2026-12-10)

### New and improved

- A bot's Work panel counts the background processes its Bot Chat and workstreams started that still run, and each workstream says how many of its own are running.

## 0.247.3 (2026-12-09)

### Fixes

- While Hermes was slow to say how one of Conduit's databases should be journaled, every other Conduit store on the host waited behind it, dashboard requests included. Each database now waits only for its own answer.

## 0.247.2 (2026-12-09)

### Fixes

- With a bot's Workstream Model on Same as Bot Chat, workstreams stayed on the bot's own model after you switched its Bot Chat to another one, on the Hermes Webapp. They now start on the model the Bot Chat is on. Pulse reads its chat's model the same way, and Settings > Pulse shows it.

## 0.247.1 (2026-12-09)

### Fixes

- The list of Hermes Desktop plugins for Conduit for desktop still holds 200 when one of the first 200 can't be read.

## 0.247.0 (2026-12-09)

### New and improved

- Conduit for desktop can list the plugins made for the Hermes desktop app that are on this host, so you can turn them on there and see their pages in Conduit. Nothing runs until you turn a plugin on.

## 0.246.4 (2026-12-09)

### Fixes

- Pulse no longer takes an old appointment for the new time of one you deleted or moved in the first minutes after a phone starts sharing its calendar.

## 0.246.3 (2026-12-09)

### Fixes

- Pulse no longer calls off an appointment you renamed and moved in one edit of the calendar: it follows the entry to its new time. A calendar card whose entry moved is put away as "The day changed" rather than "No longer on the calendar".
- A "::conduit-pulse" line a model writes out itself is now taken out when it sits among a line's words, and in a group room's reply.

## 0.246.2 (2026-12-09)

### Fixes

- Conduit no longer crashes the Hermes gateway when Hermes' data lives on a Docker Desktop, OrbStack or Lima bind mount on macOS. Its databases used to force SQLite's write-ahead log, whose shared-memory file those mounts can't share safely; a new Conduit database now uses SQLite's rollback journal there instead. A database already in write-ahead-log mode is left as it is, because switching a live one back can lose commits; Hermes' log names the command that converts it while Hermes is stopped.

## 0.246.1 (2026-12-09)

### Fixes

- Pages: a page can no longer save data under the key "." or "..". A page that removed the key ".." could delete itself, because the request reached the page instead of its data.

## 0.246.0 (2026-12-09)

### New and improved

- Pages: Hermes can publish an HTML page, such as a tracker, a checklist or a calculator, with the new `conduit_page_publish` tool, and publish it again to update it. Each publish keeps a version, the last 50 per page, within 512 MB of pages per profile. Conduit lists your pages and shows one in a chat, and a page can save what you enter on the host, which Hermes reads with `conduit_page_data`. The plugin reports the new `pages` capability.

## 0.245.1 (2026-12-09)

### Fixes

- Artifacts no longer fail to load over one file whose name isn't valid text (that file is left out), and on a profile's SSH machine a file in another account's home (~name/…) is no longer hidden as missing.

## 0.245.0 (2026-12-08)

### Fixes

- A message with "@pulse" was only added to Pulse when the model chose to, and nothing said whether it landed. The plugin now reads the tag itself, adds it when the model doesn't, and the reply ends with a line saying when it comes up, or why it wasn't added.
- When you move an appointment in your phone's calendar, Pulse now moves what it remembered about it and puts away the cards that still said the old day. Before, a card could keep saying "Monday at 9" after the appointment moved.
- A card about a calendar entry that was cancelled or deleted is put away, and so is a card about a day you changed later in a chat.

## 0.244.0 (2026-12-08)

### Security

- Voice sockets to xAI, your speech server and the Watch audio relay no longer follow a redirect to another server, which on Hermes' websockets version would have carried the key along.
- A socket that hasn't signed in to the dashboard no longer counts as Conduit being seen and no longer sets up the plugin's model and tool hooks.

### New and improved

- A scheduled job can add to your calendar, reminders, alarms, contacts or photos asks with `receipt_only` and get only its own change's id and status, and check that one change with `pending` and its `change_id`, leaving other chats' results unread for them.

## 0.243.9 (2026-12-08)

### Fixes

- On a dashboard that hands its chats to the Hermes gateway (the new default), Predictions, step summaries, the Watch, the Work panel's buttons and a call's summary into its chat now find the chat again, instead of saying it isn't open on the host.

## 0.243.8 (2026-12-08)

### Fixes

- Voice call cards went missing from a long chat once Hermes compressed it, a Bot Chat most of all: the calls stayed saved, but under the id the chat had before. A chat now keeps the calls from before its compressions, and Resume Call on one of them saves to the same call.
- Resume Call on a call from before a compression no longer loses its save when Hermes' chat store is busy at that moment: the save is asked for again.

## 0.243.7 (2026-12-08)

### Fixes

- After a restart, work whose last long step finished just before it is offered again for the next step, dated by when that step ended.

### New and improved

- Artifacts and Saved show the size of a file on a profile's SSH machine and whether it is still there, checked on that machine once per page; Hide missing files now leaves out files deleted there.

## 0.243.6 (2026-12-08)

### Fixes

- A dashboard that can't restart itself because it has no command line to restart with now asks you to restart both the Hermes gateway and the dashboard after an update, since it restarts neither; it used to name only the dashboard.
- After a restart, work a bot's workstream did days ago is no longer offered for a new task as if it had just finished, and work you stopped is offered as stopped, not finished.
- The log line for a slow chat resume no longer credits a place with more time than the resume took when several threads waited there at once; it says how many did instead.
- A resumed call's save with a bad side chat no longer logs a recap warning when the call had no recap to stop.

## 0.243.5 (2026-12-08)

### Fixes

- On a call, when one choice is marked Recommended and another is called "Recommended", saying "the recommended option" now picks the marked one, and "the one called Recommended" picks the one by that name.

## 0.243.4 (2026-12-08)

### Fixes

- Updating the Conduit plugin on a Hermes plugin host or Hermes Desktop no longer falls back to a synchronous pull that Conduit cannot follow if the connection drops; it now runs the pull inside a tracked update job and asks you to restart Hermes when ready.

## 0.243.3 (2026-12-08)

### Fixes

- Pulse now reads a chat sooner when you say a date in May, like "the dentist May 12", "the 12th of May" or "12 May": it was the only month that waited the full twenty minutes for its Remind me or Add to calendar card. A short month name with its day on either side ("3 Dec", "Dec 3rd") hurries it too. The word "may" on its own still doesn't.

## 0.243.2 (2026-12-08)

### Fixes

- A workstream started on a model with its reasoning turned off now says "(reasoning off)" in the start note, the started note, the work list and the digest of work the bot reads, matching the start-failure note, instead of "(none reasoning)".

## 0.243.1 (2026-12-07)

### Fixes

- A resumed call stopped recapping its new turns to its home for the rest of the call when one save arrived without the home chat, as a reconnect or a retried save does. Its recap now follows every save, and a call that had already stopped picks up again at the next one.

## 0.243.0 (2026-12-07)

### New and improved

- With a compatible memory provider and phone client, GPT-Live can recall the same fact when you ask a short follow-up in the same call.

## 0.242.1 (2026-12-07)

### Fixes

- Artifacts of a profile whose files are on its SSH machine, or inside a sandbox, are no longer all reported missing: the list and Saved ask the host where that profile keeps its files, so a real file stays listed, keeps its thumbnail and editor, and opens, and `missing=hide` no longer empties the screen. A file on an SSH machine shows no size, since the host that runs the dashboard isn't where it is.

## 0.242.0 (2026-12-07)

### Fixes

- Resuming a call from a long chat runs its new requests in a side chat instead of the long chat, so its compression no longer pauses the call: the resumed call's saves name the home chat and the new side chat, and the host recaps its new turns to the home. The plugin reports the new `voice-resume-side-chat-recap` capability.

## 0.241.4 (2026-12-06)

### Fixes

- When a workstream's start is refused and the Workstream Model is only a reasoning level, the note now names the Bot Chat's model at that level instead of saying "Same as bot chat" with no level. A pick with both a model and a level names the level too, and a level of none reads as "with reasoning off" in the start note and the settings line.

## 0.241.3 (2026-12-06)

### New and improved

- Artifacts can be filtered to videos or audio on their own: `GET /artifacts?kind=videos` lists only videos and `kind=audios` only audio, and the plugin reports `artifact-video-audio` so Conduit shows a Videos and an Audios chip. Images and Files keep the groups older Conduits ask for.

## 0.241.2 (2026-12-06)

### Fixes

- The one-time pass that re-hides work updates shown as your messages now skips a chat store it can't read instead of retrying on every start, and reports only the messages it actually changed.

## 0.241.1 (2026-12-06)

### Fixes

- Conduit for desktop on its own now gets cards in its chats (tables, checklists, steps and more). `conduit_show` waited for a relay pairing, which Conduit for desktop can't make, so Hermes had no way to show a card. A Conduit signed in to the dashboard that says which cards it draws is enough.

## 0.241.0 (2026-12-06)

### Fixes

- Work updates from a bot's workstreams no longer show up as your own messages in its Bot Chat after the chat is compacted. The LCM-X context engine dropped their hidden mark when it carried them into the chat's next part; the plugin now keeps it through every compaction, and on its first start after the update it hides the ones already shown that way again.

## 0.240.0 (2026-12-06)

### Fixes

- A Bot Chat that answers "On it" with a workstream's card but never started anything now catches it: when a reply shows a work card from a turn that made no work call and says work started, the bot is told right after that nothing started, makes the call (sending it to the workstream it continues when that fits), and tells you in a line that it's running now.

## 0.239.2 (2026-12-06)

### Fixes

- On a bot whose open workstreams fill its Bot Chat's work note, a workstream that finishes meanwhile no longer stays out of the note until open work drops below the limit: it is listed once with its result, then kept in the note's finished-work lines for the day. When more than six finish that way, the rest follow on the next turns instead of waiting behind the ones already listed.

## 0.239.1 (2026-12-06)

### Fixes

- Pulse no longer asks again about something one bot promised once another bot, or your Bot Chat, has done it. Its checks read only the chats of the bot that made the promise, and a Do it you sent to your main Bot Chat was read as a chat that no longer exists, so the card came back saying it wasn't done.

## 0.239.0 (2026-12-06)

### New and improved

- Try a test call in Conduit's Settings rings the device calls go to right away, with no chat and no model, and says where it went: the iPhone it rang, or where it stopped (the relay no longer knows the pairing, Apple refused the ring, a development build's push token, notifications of that kind turned off, nothing paired). `hermes conduit-push test-call` does the same from a terminal.

## 0.238.4 (2026-12-06)

### Fixes

- Starting a new chat, or opening Conduit after a while away, no longer stalls for up to 10 seconds on a host holding a lot of synced health history. Checking whether health data is shared used to read all of that history.

## 0.238.3 (2026-12-06)

### Fixes

- Calls from Hermes rang no device once the iPhone they rang registered with the push relay again (after a reinstall or turning notifications off and on): the relay no longer knew that pairing, and calls and Lock Screen progress kept going to it. Calls now move to your next paired device, the refused call rings there at once, and a computer running Conduit rings when no phone can.

## 0.238.2 (2026-12-05)

### Fixes

- Running the plugin's own tests on a machine whose temporary folder is inside your Hermes folder no longer adds test reminders (such as "Call Sam") to your real Pulse, which would later have brought them up to you.

## 0.238.1 (2026-12-05)

### Fixes

- On a bot with many workstreams open, finished work its Bot Chat sends follow-ups to stays in its list instead of being crowded out by open work.

## 0.238.0 (2026-12-05)

### New and improved

- A bot's Bot Chat sends the next step of a job to the workstream that did the earlier part, finished or idle, so it carries on with everything it already knows instead of a new workstream that has to be briefed again.

## 0.237.2 (2026-12-05)

### Fixes

- With the night turned off in Pulse, notifications you act on late at night count again, so the times you leave a kind of card alone can go quiet for it.
- On a call from Hermes on the Apple Watch, saying a choice like "Production East" no longer also picks "Production", and a choice with "Recommended" in its name is picked by name.

## 0.237.1 (2026-12-05)

### Fixes

- A kind of card you act on only at night no longer gets its daytime notifications held for the morning brief.

## 0.237.0 (2026-12-05)

### New and improved

- Pulse learns when you act on its notifications: a part of the day you keep leaving one kind of card alone in, while you act on it in another, shows that kind on the screen, or holds it for a better time, instead of notifying you then. Only the timing changes, never which cards come. What Pulse learned shows it, with Reset.

## 0.236.0 (2026-12-05)

### New and improved

- An appointment or meeting you mention in a chat gets an Add to calendar card at the time you said, instead of a reminder.
- A chat where you name a day or a time is read two minutes after it goes quiet, not twenty, so its Add or Remind me card comes while you're still on it.

## 0.235.0 (2026-12-05)

### New and improved

- Do it on a Pulse card goes where it last got a card of that kind done (a bot's Bot Chat, a new chat or the card's own chat), and the card says so.

## 0.234.1 (2026-12-05)

### Fixes

- A phone reminder or calendar entry Pulse raised lately, whose card's Do it is still running, is listed in What Pulse left out as already being handled, not as brought up lately.

## 0.234.0 (2026-12-05)

### Fixes

- Resetting one kind in What Pulse learned no longer turns another kind's cleared Done into a useful vote.

### New and improved

- Pulse leaves out what you or Hermes are already on: something running in the background, a chat from the last few hours where you're doing it or asked Hermes to, or a card whose Do it is still being followed. What Pulse left out says "You or Hermes are already on it".

## 0.233.0 (2026-12-05)

### New and improved

- Pulse learns from the notifications you leave alone. A push you don't act on within two days counts a little against that kind of card, and enough of them stop that kind pushing; it still shows on the Pulse screen. What Pulse learned lists it as quieter, and Reset takes it back.
- Marking several cards Done in a row now reads as clearing the screen, not as saying each one was useful, so Pulse doesn't get louder from it.

## 0.232.4 (2026-12-05)

### New and improved

- The log line for a slow chat open now names which request or step each busy worker belongs to, so the cause can be read from one line.

## 0.232.3 (2026-12-05)

### Fixes

- The Folder tab opens on a profile that works over SSH again. Since Hermes v0.23.2 it stopped with "'SshWorkspaceFs' object has no attribute '_normalize'".

## 0.232.2 (2026-12-04)

### New and improved

- When Hermes takes half a second or longer to open a chat for Conduit, the log now says where the time went, so a slow return to the app can be traced on your host.

## 0.232.1 (2026-12-04)

### Fixes

- A voice memory lookup that ran out of time before it started no longer counts against the recall limit, and an empty voice lookup says nothing was found rather than that the answer was too long.

## 0.232.0 (2026-12-04)

### New and improved

- Voice memory clients can ask for a short lookup deadline and a complete UTF-8 byte budget. Providers with bounded voice recall can return whole source facts that fit; larger legacy answers are omitted whole rather than cut before a condition or negation. Existing memory calls keep their earlier behavior.

## 0.231.0 (2026-12-04)

### New and improved

- Fewer "Response ready" notifications for in-between updates: when Hermes ends a turn with only a routine progress update while it keeps working, it can mark that turn progress-only and no notification is sent. The update still shows in the chat. Answers, questions, approvals and failures notify as before, and when Hermes doesn't mark a turn, it notifies as it does today.

## 0.230.0 (2026-12-04)

### New and improved

- Needs you lists every workstream waiting on you, the same ones a bot's "needs you" count shows: one cut off by a restart, one asking for the bot's screen, and a workstream's approval, each opening that workstream's chat.

## 0.229.2 (2026-12-04)

### Fixes

- A slow earlier step in the hook no longer drops this turn's surface line or voice hint; both are told on the turn they belong to, which is the only turn that has them.
- On Windows, a checklist lock that fails for any reason other than being held by another process now reports that error at once, instead of waiting out the lock timeout and blaming a busy lock.

## 0.229.1 (2026-12-04)

### Fixes

- Local Live on a speech server that only reads text aloud: when the fast model's reply breaks off, a finished sentence ending in a curly quote is still said instead of being dropped with the words after it.
- A call's ordinary push, sent when the call itself couldn't go out, could be lost if the plugin's process was exiting while it was on its way.

## 0.229.0 (2026-12-04)

### New and improved

- Edit Bot > Work's Workstream Model can keep "Same as Bot Chat" and still set a reasoning level of its own: new workstreams run on the Bot Chat's model at that level.

## 0.228.3 (2026-12-04)

### Fixes

- A reply no longer waits up to half a minute on Conduit's notes for the turn when Hermes' store is busy. Reactions are read in the background and come with the next turn if they are slow, checklist and card tap notes give up after 2 seconds (on Windows hosts too, where a busy checklist or tap file used to hold a reply for up to a minute), and after 10 seconds the remaining notes are left for the next turn. Card taps and call watch notes are read first, so a slow turn doesn't lose them.

## 0.228.2 (2026-12-04)

### Fixes

- In a Local Live call with a fast model, a reply that breaks off halfway is no longer passed off as finished, a job the model already started is never started again by Hermes, and a tool call cut off mid-way never runs.

## 0.228.1 (2026-12-03)

### Fixes

- Linked Rooms no longer keeps retrying a mailbox that has stopped answering just to delete senders it was already past the hold for. When a pass can't finish because the mailbox is out of reach or keeps refusing (too busy, an error on its side, a clock that is off), the expired ones are dropped and logged, so the repeating "couldn't finish reading the mailbox" warning ends. A mailbox that answers still gets its delete.

## 0.228.0 (2026-12-03)

### New and improved

- Pulse's Do it no longer drops you into a messaging chat (iMessage, Telegram and the like) or a chat that's been quiet for three days: it opens a new chat for the card instead, and a long press on Do it can still pick the chat it came from. Pulse still marks the card done when it gets done, in the new chat or the old one.

## 0.227.0 (2026-12-03)

### New and improved

- Add things to Pulse yourself: say "@pulse bring this up Friday" (or "Pulse, remind me tomorrow to call Sam") in any chat, or tap + on the Pulse screen, and Pulse brings it up as a reminder at that time, unless it's done by then.

## 0.226.6 (2026-12-03)

### Fixes

- On Hermes v0.23.5 and earlier, a bot's Tools switches show every toolset it has, not only the ones its saved list names.

## 0.226.5 (2026-12-03)

### New and improved

- Gemini Live calls use Gemini 4 Live, Google's newer voice model: it starts answering about three times sooner than Gemini 3.8 Live, at the same price. A host that set CONDUIT_GEMINI_LIVE_MODEL keeps its own model.

## 0.226.4 (2026-12-03)

### Fixes

- On a server with several profiles, turning one profile's plugin off no longer takes grok-4.7's reasoning setting away from the others.

## 0.226.3 (2026-12-03)

### Fixes

- When a long chat's summary model fails, Hermes tries the chat's own model again at the chat's own address, instead of sending it to another provider that doesn't have it.
- Chats on grok-4.7 now keep the reasoning level you set.

## 0.226.2 (2026-12-03)

### Fixes

- Pulse no longer suggests a reminder for something you said you'd add as an event yourself.

## 0.226.1 (2026-12-03)

### Fixes

- Pulse suggests a reminder for something you said you'd do today with no time, which it skipped all day, and no longer suggests one for something you said you'd put in your calendar yourself.

## 0.226.0 (2026-12-03)

### Fixes

- Pulse's failing-turns warning clears as soon as any turn is delivered after the failures, even one that was queued before them, says "Pulse's messages aren't arriving" whatever kind of turn failed, and counts at most 100.

### New and improved

- A Pulse card about a calendar entry is a reminder: with no named step it offers Done and Not now but no Do it, and a meeting with a Teams, Zoom, Google Meet or Webex link offers Join (Conduit with this change).
- Pulse suggests a reminder on its own for what you said you'd do by a time, when your phone has nothing for it yet: a suggestion card with Add, its Why? quoting what you said. Before, suggestions came only when Pulse's model thought to call the calendar tool, which it rarely did.

## 0.225.0 (2026-12-03)

### New and improved

- When Pulse's turns keep failing, Settings > Pulse and the Pulse screen say so, with when it started, instead of reports and morning briefs just stopping. The Pulse screen's warning needs an updated Conduit.
- Pulse skips its delivery check when a report or brief got through recently, since that already shows delivery works.

## 0.224.0 (2026-12-03)

### New and improved

- A call started from a long chat can run its requests in a side chat, so the chat summarising itself no longer pauses the call. When the call ends, the chat gets a short recap of what was said on it. Needs an updated Conduit.

## 0.223.0 (2026-12-03)

### New and improved

- While you're using Conduit on your computer, your iPhone and Apple Watch no longer buzz for replies too: the computer shows them. Approvals, questions, failed turns, Pulse and scheduled jobs still reach the phone. Needs the next Conduit for desktop.

## 0.222.11 (2026-12-03)

### Fixes

- On an Apple Watch call whose jobs run on your host, what the call's voice is told about a job that can't start, fails or misses the call no longer names Hermes (such as "Hermes couldn't start the job"), so a call that speaks as your bot's persona doesn't switch to another name halfway through.

## 0.222.10 (2026-12-03)

### Fixes

- Turning the plugin off and on, or Hermes reloading its plugins, no longer leaves the old copy in memory each time. A Hermes that reloaded plugins often grew by gigabytes over a few days and could stall for minutes.

## 0.222.9 (2026-12-02)

### Fixes

- A bot's Tools page showed only the toolsets its profile names, so one set to the standard bundle plus one more read as one tool on, and saving there could drop the rest. It now shows every toolset the bot really has.

## 0.222.8 (2026-12-02)

### New and improved

- A bot controlling your computer types and presses keys without bringing its window to the front, so you can keep working in another window. Each step now tells the bot whether it landed, and the bot brings the window forward only when it has to.

## 0.222.7 (2026-12-02)

### Fixes

- A Pulse card you put away with Not now after tapping Do it no longer comes back marked In progress when its rest ends; it comes back as new.

## 0.222.6 (2026-12-02)

### New and improved

- A Pulse card you tapped Do it on stays on the Pulse screen, dimmed and marked In progress, until it's done, instead of looking like Pulse dropped it. Needs the Conduit update that draws it.

## 0.222.5 (2026-12-02)

### New and improved

- A workstream the bot hands longer work to is named by Hermes' title model from your whole message, instead of its first few words, so a spoken ask no longer leaves a half-sentence on its card. The name is set before it starts and doesn't change while it runs.

## 0.222.4 (2026-12-02)

### Fixes

- A reply to a message you typed into Hermes Desktop or the web dashboard no longer sends a push to your phone when you turned those off in Settings > Notifications. On the new web app gateway every such reply used to notify.
- A call no longer says "Hermes is working on this" when a request waits behind earlier ones, so a call with its own persona keeps one name.

## 0.222.3 (2026-12-02)

### Fixes

- On Hermes 0.23.6, which moved several of its parts, workstreams can work in their own git worktree again, stopping a waiting workstream stops its background agents again, /stop ends the wait for a question nobody saw again (instead of at the 30-minute cap), and Grok Live finds your xAI sign-in again. Older Hermes versions keep working as before.

## 0.222.2 (2026-12-02)

### Fixes

- A phone catching up on a lot of health data no longer gets its largest uploads turned away as too large, which stopped health sharing until it was set up again. The plugin's log now says how big a refused upload was.

## 0.222.1 (2026-12-02)

### Fixes

- When the work watch skips a retried read because its alert was already kept, it now writes a line to the log saying so, so a report that seems missed can be traced.

## 0.222.0 (2026-12-02)

### New and improved

- In Conduit for desktop's shared browser your bot can now look at the page as you see it, its pictures and layout included, when it needs to or you ask it to look. A bot whose model can't see images gets a description from Hermes' vision model instead.

## 0.221.2 (2026-12-02)

### Fixes

- When the helper that keeps your workstreams in step hit a hiccup right after warning the Bot Chat, its retry could still warn a second time if the report it started from was over an hour old by then, and it asked the helper model again for an answer it then threw away. A retry now picks up where the warned read left off without asking again.

## 0.221.1 (2026-12-02)

### Fixes

- A bot whose profile was removed from your Hermes no longer shows up as a second keeper of something in the bot directory. Before, your other bots were told to change their own entry because of it, and the Bot Chat note spent one of its two directory lines on it for good.

## 0.221.0 (2026-12-02)

### New and improved

- Your chat list can show each chat's latest message under its title, the bot's last reply or what you last sent, instead of the first prompt, so you can tell at a glance which chats are waiting on you.

## 0.220.3 (2026-12-01)

### Fixes

- A bot's Bot Chat could pass on a workstream's finding without saying what it meant for its other work, such as a failed test that pulls a feature another workstream already announced, and once you decided what to do, it didn't take your decision back to that work. A work update now quotes what the workstream reported for other work and names the work it may touch, finished work waiting for your review included. When the bot asks you to decide, it says which other work your answer changes, and once you decide, it takes your decision to each of them.

## 0.220.2 (2026-12-01)

### Fixes

- When the helper that keeps your workstreams in step hits a hiccup right after spotting a conflict, the Bot Chat still hears about it once, not twice or never, and a report that comes in while the helper waits to try again gets its own retries.

## 0.220.1 (2026-12-01)

### Fixes

- The helper that keeps your workstreams in step no longer drops a warning when its read fails partway or while a busy model keeps refusing it: it tries those lines again instead of moving past them.

## 0.220.0 (2026-12-01)

### Fixes

- A Bot Chat that keeps its workstreams in step now catches when one workstream's result breaks what another already wrote, even when neither noted it as it worked: the helper that reads your workstreams also reads each one's final report, and the Bot Chat hears its warning in the same update, before it asks you anything. Before, a failing test could go unlinked from an announcement that promised the broken feature.
- When the helper that reads your workstreams hits a rate limit or a timeout, it tries again on its own. Before, one failed read lost what it was reading for good.
- When the Bot Chat asks you about a workstream's result, it now names the other work that result touches, including what the report itself says it affects.

## 0.219.3 (2026-12-01)

### Fixes

- A Bot Chat no longer shows "The model returned only a silence marker for a message that needed a reply" when its bot quietly takes in a work update from its workstreams on a gateway that runs your chats. The same goes for a predictive nudge the bot had nothing to add to.

## 0.219.2 (2026-12-01)

### Fixes

- When a bot closed a browser tab in Conduit for desktop and Conduit was slow to say what happened, a second close of the same tab straight after could be told what the first one did. Each close now only hears its own outcome.
- When a password sign-in will end at Hermes' next restart because `HERMES_DASHBOARD_BASIC_AUTH_SECRET` holds something unusable, Conduit can now say to fix that variable rather than config.yaml, which Hermes ignores while it's set.
- One message with an odd time could stop Conduit from telling which of your chats have replies you haven't seen. Since 0.214.1 only that chat is left out.
- Since 0.214.1, Pulse's report works out your quiet days in its own time zone (your phone's when Pulse has none set), so the report after a quiet day looks back over the right days.

## 0.219.1 (2026-12-01)

### Fixes

- When a bot closes a browser tab in Conduit for desktop, it now hears how many open tabs its list leaves out (blank tabs, pages Hermes drew, or past the first 20), and a close with only a blank tab left is no longer told none is open.

## 0.219.0 (2026-12-01)

### New and improved

- Bots can now find which of your bots has a document, an account or something it keeps track of, in a shared directory of who holds what, so they ask the right teammate instead of you. It lists only titles and where things live, never their contents, and finding an entry gives a bot nothing by itself. Identity, health, finance and access entries stay private to the bot that registered them unless you widen them.

## 0.218.4 (2026-12-01)

### Fixes

- In Conduit for desktop's shared browser, a tab your bot closed from a script was still answered as closed when nothing closed, and a slow report from Conduit could be taken for the next close's answer.

## 0.218.3 (2026-12-01)

### Fixes

- On a gateway that serves several profiles, turning the plugin off for one profile, or updating it, quietly took nine of the plugin's fixes away from every other profile until the gateway restarted: group rooms stalled or spun, cron reports started bot turns, recovered cron runs kept failing and hidden turns were lost to compaction. Every profile still using the plugin now keeps them.

## 0.218.2 (2026-12-01)

### Fixes

- In Conduit for desktop's shared browser, when your bot closed a tab by part of its address, nothing closed and the bot was still told it had. The bot is now told which tab closed, or that none did and which are open. Needs the next Conduit for desktop update too.

## 0.218.1 (2026-12-01)

### Fixes

- After Hermes compresses a long chat, its next reply notification replaces the one before instead of showing up beside it.

## 0.218.0 (2026-12-01)

### Fixes

- When your dashboard's password sign-in had no saved sign-in key, every Hermes restart signed all your devices out, and since the web app moved into the gateway that's every gateway restart. The plugin now saves a random key in config.yaml, as Hermes' own password setup does: after the next restart, you stay signed in.

## 0.217.4 (2026-12-01)

### Fixes

- When the host couldn't start telling the chat that placed a call what you said, or couldn't note that it had, the call's next save tells it right away instead of a couple of minutes later.

## 0.217.3 (2026-12-01)

### Fixes

- When Conduit has to save a call from Hermes again (a dropped connection), or saves more of it while the chat is still being told, the chat that placed the call hears each thing you said once, with nothing left out.

## 0.217.2 (2026-12-01)

### Fixes

- When Hermes asks you something on a call and the call is saved before you answer, the chat that placed it now gets the question with your answer, and never gets the same answer twice.

## 0.217.1 (2026-12-01)

### Fixes

- What you said on a call Hermes placed now still reaches its chat when the chat was busy as the call ended, or when saving the call had to be retried.

## 0.217.0 (2026-11-30)

### New and improved

- A reply's notification shows up to twice as much of it when you touch and hold it, and has a Reply button: type or dictate, and Conduit opens that chat and sends it there (with the Conduit update that adds it).

## 0.216.3 (2026-11-30)

### Fixes

- When Hermes calls you and you tell it something on the call that the call didn't pass along, the chat that placed the call now gets it after you hang up.

## 0.216.2 (2026-11-30)

### Fixes

- A card with brackets or prices in its title or text no longer shows part of it as a math formula in Hermes Desktop or other apps reading the chat.

## 0.216.1 (2026-11-30)

### Fixes

- On Conduit for desktop, a choice with a file or a tab in it, picked on a question Hermes asked from another process, could reach Hermes as typed words instead of the choice.
- On Conduit for desktop, a question's card left open after Hermes stopped waiting still took an answer that went nowhere; it now says the question is gone.

## 0.216.0 (2026-11-30)

### New and improved

- Approve or deny Hermes from its notification: touch and hold an approval to see the command, then tap Approve or Deny. Needs end-to-end encryption and Full previews; the command only travels encrypted.

## 0.215.1 (2026-11-30)

### Fixes

- On Conduit for desktop, picking several long choices on a question Hermes asked from another process could reach Hermes as one sentence instead of the choices you picked.

## 0.215.0 (2026-11-30)

### New and improved

- Conduit for desktop can answer a question that Hermes asked from another process, on the card in the chat, as the phone already does.

## 0.214.2 (2026-11-30)

### Fixes

- Dismissing a question a bot asked you woke the bot, which then replied about the dismissal. Dismiss now just takes the question off your list.
- A bot could leave a question on your list after you answered it by writing in the chat. It's now told to record such an answer in the same turn.

## 0.214.1 (2026-11-30)

### Fixes

- A Bot Chat with many quiet background turns since your last reply could show as read even with a reply you hadn't seen. Conduit now only treats it as read when the plugin can tell for sure.

## 0.214.0 (2026-11-30)

### Fixes

- Hermes' own memory review read Pulse's briefs as things you'd said, so the same items were saved into your memory again, reworded, every few days. It now leaves Pulse's turns out, and doesn't run on them at all. In a group room it no longer saves what other people said as yours.
- With quiet days on, the first report after them only looked back a day, so whatever came in at the start of the quiet days was never read. It now looks back across them.

### New and improved

- Conduit can tell which chats got something you'd actually read, so a bot's background work no longer marks its chat unread (with Conduit's next update).

## 0.213.6 (2026-11-30)

### Fixes

- With Conduit on more than one profile of the same Hermes, turning it off for one profile could stop the others from following the self-improvement updates setting, and from keeping a background review's answer out of your notifications, until Hermes restarted. The profiles still using Conduit now keep both.

## 0.213.5 (2026-11-30)

### Security

- With Control from Hermes, an action your bot sent in the same moment you pressed Stop could still run on your computer without asking. Stop now catches it, and the next action asks again.

### Fixes

- Pulse could show a reminder's due time, and the time of an event that just ended, in the zone it was set in rather than the one your brief reads in, with nothing to say so. They're now told in your brief's zone and say where they were set, as calendar events already did.
- A link to another bot's workstream, named only by the Hermes Desktop reference after it, could be rewritten to one of this bot's, and a wrong reference written in brackets could leave a stray bracket behind.

## 0.213.4 (2026-11-30)

### New and improved

- A bot can show you a page: it is told that a page it opens in Conduit for desktop's browser comes up beside the chat by itself, so after research it can open what it found instead of only naming a link.

## 0.213.3 (2026-11-30)

### Fixes

- In Conduit for desktop's shared browser, a bot that tried to press a key without naming a field or button was only told to find one. It's now told how to press a key on the page itself, such as End, Escape or a site's shortcut.

## 0.213.2 (2026-11-30)

### New and improved

- In Conduit for desktop's shared browser you can mark things on a page for your bot: turn on Mark, click what you mean, and each gets a number. The marks go with your next message, so "check 3" tells your bot exactly which button, picture or paragraph you mean.

## 0.213.1 (2026-11-30)

### Fixes

- Your agent could read a logged mood or sleep change as the way it changed, when Apple Health only records whether it happened, and could take a read of your other logged entries as complete when symptoms and stand hours are read separately. It's now told both plainly.

## 0.213.0 (2026-11-30)

### New and improved

- Health sharing takes the rest of Apple Health: symptoms you log, hearing, nutrition, blood glucose and the other data you record, more activity, heart, body, vitals and fitness readings, and reproductive health entries under Cycle tracking. Your agent reads symptoms and the other logged entries with two new kinds of read.

## 0.212.1 (2026-11-30)

### Fixes

- A bot asked in its Bot Chat to use the browser it shares with you in Conduit for desktop handed the task to a workstream, whose chat isn't on your screen, so that browser never answered it and nothing happened. The Bot Chat now uses the browser itself under every Work setting, for as many steps as the task takes.
- A bot whose chat wasn't on your screen in Conduit for desktop was told the shared browser's page had to be opened again or an app updated, and reported the browser as broken. It's now told the browser answers only the chat on your screen, and a workstream is told to leave that step to the Bot Chat.

## 0.212.0 (2026-11-30)

### New and improved

- A new chat's context ring shows what the chat already holds before your first message (its instructions, tools, skills and memory) against the model's window, on the Webapp too.

## 0.211.6 (2026-11-30)

### Fixes

- A scheduled job whose run was cut off before it finished could fail again every minute for good, logging "Cron receipt recovery deferred" with a MATRIX_HOME_ROOM error, and its result never arrived. Hermes now finishes and delivers that run once, as it does an ordinary run.

## 0.211.5 (2026-11-30)

### Fixes

- On a Hermes that serves several profiles, the first things Conduit asked another profile's plugin after each Hermes restart could fail, so what Conduit showed for that bot (its features, the questions waiting, its muted chats) could be missing until Conduit asked again. Its plugin now answers them all.

## 0.211.4 (2026-11-30)

### Fixes

- A chat that can't use Conduit for desktop's browser could be told it was a terminal chat when it came from a messaging app. The bot is now told only what holds for every such chat.
- On a Hermes that serves several profiles, turning the plugin off for one profile could stop old Bot Chats from getting the browser on the others until Hermes restarted.

## 0.211.3 (2026-11-29)

### Fixes

- A bot asked to use Conduit for desktop's browser with no page open could say it had no browser tools until you opened a page and sent a message. It's now told the browser is there and that it can open a page itself. Needs the next Conduit for desktop.
- On the Hermes Webapp, a Bot Chat from before the Webapp couldn't use Conduit for desktop's browser at all: Hermes had carried it over as a terminal chat and refused it the browser tools. It now opens as a desktop chat, like every chat made in Conduit, the next time you open it.
- A chat that can't use the browser (one started in a terminal) is told so plainly, where its bot used to guess that a page had to be open first.

## 0.211.2 (2026-11-29)

### Fixes

- A bot asked about the page in Conduit for desktop's browser could open a browser of its own on the host instead, which can't see your page or your sign-ins. It's now told to use the browser you share first.
- A page address with parentheses in it no longer reads to the bot as ending early.

## 0.211.1 (2026-11-29)

### Fixes

- A failed reply to a workstream update, and a question or approval asked in one, now say which workstream it was about.

## 0.211.0 (2026-11-29)

### New and improved

- Notifications say where they come from: the project a chat is in, the scheduled job a run belongs to, or the workstream a bot's update is about, beside the chat's name.

## 0.210.0 (2026-11-29)

### New and improved

- Conduit for desktop's shared browser: a message sent with the page beside the chat tells your agent which page you're on and what you selected, so you can ask about it without pasting a link.
- Conduit for desktop on Linux now tells your agent a message came from your Linux PC, as it does on a Mac and on Windows.

## 0.209.0 (2026-11-29)

### New and improved

- The Plugins tab's catalog opens in a moment: the plugin builds it once and keeps it, sending only what Conduit shows, where Hermes rebuilt all 2,700 plugins on every open.

## 0.208.4 (2026-11-29)

### Fixes

- A bot's rename of a workstream stuck even when what it sent wasn't delivered. It now takes only with the message.
- A link to another bot's workstream could be rewritten to this bot's workstream with the same number. It's left as written.

## 0.208.3 (2026-11-29)

### Fixes

- A work link a bot copied with a few characters missing from its id gave a workstream card that opened nothing, while the same workstream named in its words opened. The plugin now puts back the link of the workstream its label names.
- A workstream started for the rest of a long Bot Chat turn kept your message's first words as its title, even when they said nothing about the task ("well, i mean no. you're not"). The bot can now rename it when it sends it the task in its own words.

## 0.208.2 (2026-11-28)

### Fixes

- With an up-to-date iPhone app, Hermes couldn't place a board between paragraphs of its reply, Pulse cards drawn from their picks didn't show, Hermes wasn't told it may write HTML, and a computer's ask didn't reach the phone: the plugin kept only the first 16 things Conduit said it could do. It now keeps them all.

## 0.208.1 (2026-11-28)

### Fixes

- Asked about a period, Hermes could read a day outside the range it looked at as a day with no flow. It now says the answer covers only that range and looks further back when asked.

## 0.208.0 (2026-11-28)

### New and improved

- Health sharing takes two new categories, Mobility (step length, double support, asymmetry, stair speed, walking steadiness) and Cycle (the days of a period logged in Apple Health), plus basal energy, time in daylight, physical effort and running form, so Hermes can build a daily health report without a second exporter.

## 0.207.1 (2026-11-28)

### Fixes

- On a Hermes that doesn't name its root home, which Conduit apps reached the host is kept in the root home rather than the profile's, so a phone on one profile and Conduit for desktop on another still see each other.

## 0.207.0 (2026-11-28)

### New and improved

- The host notes which Conduit apps reach it, iPhone or desktop (only the kind of app and when), so each app can point you to the other once, and Hermes' Conduit card lists both.

## 0.206.4 (2026-11-28)

### Fixes

- Control from Hermes: an answer given in the computer's own dialog is no longer recorded as a tap on a phone.

## 0.206.3 (2026-11-28)

### Fixes

- Control from Hermes: Stop pressed just as a computer sends back an action it already ran no longer replaces that answer with "stopped".
- A link to a folder on a slow SSH machine opens as a folder again: the check waits up to 15 seconds for the machine before going by the name.

## 0.206.2 (2026-11-28)

### Fixes

- Control from Hermes: Stop and a computer taking its next actions no longer overlap, so an action Stop answered never runs.
- Workspace files: on an SSH profile whose machine doesn't answer, a folder a reply names opens after a few seconds instead of failing with "took too long".

## 0.206.1 (2026-11-28)

### Fixes

- Control from Hermes: an action Stop answered can no longer run on a computer whose poll took it at the same moment, and a computer's answer the bot read at once no longer counts as lost.
- A folder a reply names on a profile whose files are on its SSH machine opens as a folder even when it was written without a trailing slash.

## 0.206.0 (2026-11-28)

### New and improved

- Your reactions reach the bot: a ❤️ or 👎 on a message is passed on at the start of the chat's next turn, in every chat, Bot Chat and workstreams included. The bot can react back to your messages too.

## 0.205.8 (2026-11-27)

### Fixes

- Pulse: an event whose time zone has no name, set at an offset to the second, now reads its offset as hours and minutes beside its time.

## 0.205.7 (2026-11-27)

### Fixes

- Pulse: an event made in another time zone (a booking site's, or an invitation from someone elsewhere) showed that zone's clock time in the morning brief and the look-ahead, hours off from your calendar. Its time is now told in your own zone, with where it was made noted beside it, in the follow-up checks too, and a card about it lands on the day it falls on for you.

## 0.205.6 (2026-11-27)

### New and improved

- Reply speed: saving each model call's speed no longer reads every kept turn on a busy host, and a chat's speeds stay on the right replies however the turns are handed over.

## 0.205.5 (2026-11-27)

### Fixes

- A folder a reply names (`.agents/skills/my-skill/`) used to say it wasn't on the server when tapped, even though it was there. Conduit now finds folders as it finds files, in the chat's folder or where the chat's own tools wrote inside it.

## 0.205.4 (2026-11-27)

### Fixes

- Long chats: the warning about paused helper models names every one of them and says when the first is back, and never shows anything from a custom endpoint's address but its host.

## 0.205.3 (2026-11-27)

### Fixes

- Control from Hermes: a bot asked to do something on your computer used to look for Hermes' own computer tools, which act on the server, and say it couldn't. While your computer is on, every chat is now told it can control it and which tool to use.

## 0.205.2 (2026-11-27)

### Fixes

- Long chats: when summarising a very long chat ran out of time, Hermes stopped using its helper models for ten minutes and warned that none was set up, so older messages were cut without a summary. One slow summary no longer pauses them, and a helper that is paused is named as paused, not missing.

## 0.205.1 (2026-11-27)

### Fixes

- Pulse and the files list: a chat's summary after a compaction that Hermes kept as a bot's reply no longer reads as the bot speaking, and the files it recalls no longer show as new.

## 0.205.0 (2026-11-27)

### New and improved

- Control from Hermes: when a bot asks to control your computer, your iPhone asks too, so you can allow it or turn it down from wherever you are; the first answer counts and the computer's own ask closes.
- Control from Hermes: Conduit on your iPhone says which bot is controlling which computer, with Stop.

## 0.204.1 (2026-11-27)

### Fixes

- Reply speed: an older Hermes is told it needs an update instead of failing, one reply no longer gets two speeds, and a long reply keeps its full count when the store trims old entries.

## 0.204.0 (2026-11-27)

### New and improved

- Reply speed: the plugin measures how fast each reply was written, in tokens per second, from the provider's own token counts and the time the model spent writing. Turn on Show reply speed in Conduit to see it beside each reply.

## 0.203.1 (2026-11-27)

### Fixes

- Control from Hermes: an action waiting when you pressed Stop could still run on Windows if its file was busy at that moment, and an answer that came after the bot gave up stayed on the host. Neither happens now.

## 0.203.0 (2026-11-27)

### New and improved

- Control from Hermes: a bot can drive the computer where you run Conduit for desktop (open apps, read the screen, click and type), wherever Hermes runs. It's off until you turn it on in Conduit's Settings on that computer, only the bots you pick can use it, each chat asks you first, and a bar on the screen with Stop shows while a bot is in control.

## 0.202.12 (2026-11-27)

### Fixes

- A subagent that compacted its conversation partway through kept showing its old step in Conduit until it finished, on hosts with a recent Hermes. Its step now keeps updating.

## 0.202.11 (2026-11-27)

### Fixes

- A message you sent into a chat while a turn ran in the gateway (an API chat's, or another app's) waited in Hermes' queue, but Conduit couldn't show it there after you left the chat, so it looked like it never went through. Conduit now reads the queue and shows the message waiting, on the phone and on desktop.

### New and improved

- A turn running in the gateway now shows what it's doing in a chat opened from Conduit, and its subagents' own steps, so a chat waiting on a subagent no longer looks finished.

## 0.202.10 (2026-11-27)

### Fixes

- A bot could save the Bot Chat's work rules to its memory as if they held everywhere, then treat its other chats (an API chat, a DM) as a coordinator and hand their tasks off instead of doing them. The Bot Chat's tool refusal now says it applies only there, and a refused work tool in another chat says to do the task itself.

## 0.202.9 (2026-11-27)

### Fixes

- With a context engine such as LCM-X, Pulse read the chat summary a compaction carries forward as something you wrote, a bot could take it for you writing in its chat, and files the summary named could show up as files you sent. The summary is now left out of all three.

## 0.202.8 (2026-11-27)

### Fixes

- The log line 0.202.7 added, for a chat Conduit says is open elsewhere, could fail the takeover itself on an unusual Hermes record, and could leave out why a check on the chat failed. It now always answers, and it names the failed check.

## 0.202.7 (2026-11-27)

### Fixes

- When Conduit says a chat is open on another device but you have it open nowhere else, the Hermes dashboard's log now says what is keeping the chat and which plugin version is running, so the cause can be found.

## 0.202.6 (2026-11-27)

### Fixes

- On a dashboard with several profiles, a reply held for its turn's end and sent early to make room for other chats' replies could go out under the wrong profile's pairing.

## 0.202.5 (2026-11-27)

### Fixes

- On a dashboard with several profiles, a chat you muted in a profile other than the first could still notify you when a background task it started finished after its turn.

## 0.202.4 (2026-11-27)

### Fixes

- A dashboard restarted while an update pointed profiles at the new plugin could tell Conduit the update was done, though the gateway still ran the old plugin.

## 0.202.3 (2026-11-27)

### Fixes

- An update from Conduit that got stuck after its download could keep every later Update answering with it until the dashboard restarted.
- A turn could lose Conduit's context for the model (voice hints, shared phone data, work updates) when Hermes' home folder couldn't be read for its live step.

## 0.202.2 (2026-11-26)

### Fixes

- Desktop Browser tab pages that were closed or left while they loaded could slowly use up the host's page slots until no page opened without a dashboard restart.

## 0.202.1 (2026-11-26)

### Fixes

- A desktop Browser tab's page with an unusual header got a server error instead of a clear refusal, and a dev server that took connections but never answered could hold up every other page for two minutes.

## 0.202.0 (2026-11-26)

### New and improved

- Conduit for desktop can show a page a dev server on your Hermes host serves, such as localhost:5173, in the workbench's Browser tabs. It follows the same switch as terminals.

## 0.201.0 (2026-11-26)

### New and improved

- Conduit for desktop can open terminals on your Hermes host, in a chat's folder. They keep running while Conduit is closed, and you can turn them off for this Hermes in Settings.
- Conduit for desktop can show what changed in a chat's folder with Git, and stage, commit, switch branches, pull and push there.

## 0.200.3 (2026-11-26)

### Security

- Setting up GPT-Live for the Apple Watch now installs aiortc and every package it needs from a list pinned with checksums, so a package published later can't slip into the install.

## 0.200.2 (2026-11-26)

### Fixes

- When a long chat is compacted partway through a reply, the bots lists no longer stay stuck on the step it was on before: the step follows the chat to its compacted session and goes when the reply ends.

## 0.200.1 (2026-11-26)

### Fixes

- After you moved location sharing to another profile, the profile you left, and the host's other profiles, kept reading where you were at the move instead of where you are now, even when the new profile keeps your location to itself.
- A plugin update whose download never finished held off every later update from Conduit until the Hermes dashboard restarted. Updating again now starts afresh.
- On a Watch call, a request whose answer from Hermes got lost made the chat read the same part of the conversation again with every later request.
- A notification for a background task that finished after its turn, or for a chat closed mid-turn, could carry another profile's name and picture on a host running several profiles in one gateway.
- Leaving a profile out of Pulse's report while another device changed the same list could drop your pick without saying so.

### New and improved

- Health data on the host grows less: deleted readings' records go after 30 days, and the phone's check on each sync no longer counts the whole history.

## 0.200.0 (2026-11-26)

### New and improved

- Conduit's bots lists can show what each bot is doing now in any of its chats, not only the one you have open: thinking, running a command, searching the web, or waiting on you. Only the kind of step is shared, never what a tool was given or returned.

## 0.199.2 (2026-11-26)

### New and improved

- A host's admin can limit which push relays it pairs with and sends to (CONDUIT_RELAY_ALLOWLIST), and turn off the plugin installing GPT-Live's Watch runtime by itself (CONDUIT_WATCH_AUDIO_PREPARE=off). Nothing changes where they're not set.

## 0.199.1 (2026-11-26)

### Fixes

- A notification no longer calls a whole reply a page when a line closes a page and then talks about a tag, as in "<div>x</div> Use <div> to wrap.": the prose after it shows as written.
- A notification keeps no stray `<b>` and `</b>` around inline code: `<b>` with `make` in backticks inside shows as the bold words without the tags.

## 0.199.0 (2026-11-26)

### New and improved

- Hermes can write HTML in a reply for a visual no card covers, and Conduit draws it: a page in a card, and folded details, highlights, keys and colored words in the text. A notification says there's a page rather than showing its code.

## 0.198.2 (2026-11-26)

### Fixes

- On an older Hermes, its install scan held every plugin update for your OK (Update Anyway) over one line of the plugin's own code. The scan now passes it, so the update goes through with one tap.

## 0.198.1 (2026-11-25)

### Fixes

- Conduit for desktop showed notifications for replies the phone gets none for, such as a Bot Chat's silent turns while it coordinates its work.

## 0.198.0 (2026-11-25)

### Fixes

- Picking an xAI or DeepInfra image model in Hermes didn't change the model those backends used.

### New and improved

- Conduit can show and change the model a profile's image or video generation uses, and says when a setting on your host overrides it.

## 0.197.3 (2026-11-25)

### Fixes

- On a Hermes running several bots in one gateway, a bot's notification (a scheduled job's report, a reply, a question) could show another bot's picture.

## 0.197.2 (2026-11-25)

### Fixes

- On a Hermes that can't find one Kanban board's file, a chat's Kanban line still shows the tasks on its other boards.

## 0.197.1 (2026-11-25)

### Fixes

- On an older Hermes, a chat's Kanban line stays hidden instead of the host answering with an error every 15 seconds.
- A Kanban card that hasn't been given a lane yet shows on its chat's Kanban line instead of being left out.

## 0.197.0 (2026-11-25)

### New and improved

- A chat shows the Kanban tasks it handed to the board while they run, on every board, so you can tell they're being worked on.

## 0.196.6 (2026-11-25)

### Fixes

- Leaving a profile out of Pulse, or reading it again, no longer undoes a change made to that list on another device since the page was opened.

## 0.196.5 (2026-11-25)

### Fixes

- In a call on the Apple Watch, a later request no longer sends the call's chat the recent conversation again when an earlier answer in it ran over more than one paragraph.
- Health from a phone whose clock once ran ahead, read by another profile, no longer goes back to the profile the phone left when an old sync reaches that profile late.

## 0.196.4 (2026-11-25)

### Fixes

- In a call on the Apple Watch, a request made while the call's chat was still being created is no longer dropped when you hang up in that moment: it goes to the chat once it's free.

## 0.196.3 (2026-11-25)

### Fixes

- In a call on the Apple Watch, a request still waiting for the call's chat when you hang up is no longer dropped: it goes to the chat once the earlier request there finishes, for up to ten minutes.

## 0.196.2 (2026-11-25)

### Fixes

- In a GPT-Live call on the Apple Watch, a later request sent to the call's chat no longer repeats the transcript lines that chat already got with an earlier request.

## 0.196.1 (2026-11-25)

### Fixes

- The board-drawing skill no longer tells the bot to stop at one board per answer, which 0.196.0 changed everywhere else.

## 0.196.0 (2026-11-25)

### New and improved

- A board can sit where the reply puts it: under the paragraph it illustrates rather than always above the reply. The bot gets a line to write where the board goes; a reply without it keeps the board on top, as before. Needs a Conduit that places boards.
- A reply can draw more than one board when each shows something the others don't. The bot was told to stop at one.

## 0.195.11 (2026-11-25)

### New and improved

- Pulse can leave single profiles out of what it reads. While it reads every profile, pick the ones to leave out in Settings > Pulse, under Profiles: Pulse then reads none of their chats, memories or scheduled jobs. What it already remembers from one stays until you remove it. Needs a Conduit that offers it; `hermes conduit-push pulse report exclude:<profile>` does the same.

## 0.195.10 (2026-11-25)

### Fixes

- Health moved to another profile reads from the new profile right away on a host that synced under an older plugin while the phone's clock ran ahead. 0.195.9 fixed this only for syncs made after the update.

## 0.195.9 (2026-11-25)

### Fixes

- Updating the plugin from Conduit works when the Hermes desktop app runs the gateway. Before, the update shut down the gateway it had just started, said the gateway didn't restart, and left the dashboard on the old plugin.
- A scheduled job deleted while its run was finishing still sends that run's one notification. Before, the run could finish with no notification at all.
- Health moved to another profile reads from the new profile right away, also when the phone's clock was running ahead the last time it synced to the old one.
- A bot's question keeps its "new since the last no" line when the bot rewords it to name a workstream.

## 0.195.8 (2026-11-24)

### Fixes

- Clearing a field of Hermes' speech settings (a provider's model, voice, language or endpoint) puts Hermes' default back. Before, the old value stayed, because Hermes' own save keeps a setting that's left out. The same goes for old gateway routing left behind when you pick another speech provider. Needs a Conduit that asks for it.

## 0.195.7 (2026-11-24)

### Fixes

- After you move calendar and phone or health sharing to another profile with "Share with this host's other profiles" on, the old profile reads the new one's data. Before, the rows the phone left behind kept the old profile reading its own, frozen copy.
- A question about no workstream that you declined stays held for the day however many other questions you answered since, and when the bot asks again with something new, the question shows what's new.

## 0.195.6 (2026-11-24)

### Fixes

- On OpenRouter and other aggregators, a workstream the bot starts on a model named like anthropic:claude-sonnet-4.6 runs on that model through your aggregator, as Hermes' /model does. Before, the start was refused for a missing Anthropic key, or ran directly on Anthropic when you had one.
- A question about no workstream that you declined or dismissed isn't asked again that day in nearly the same words, unless something new came up.
- A scheduled job's report that couldn't be written into the Bot Chat opens the chat of its own run, not of a newer run that finished meanwhile. With no chat to open, no notification is sent.
- A scheduled job's report still lands in the bot's chat history when Hermes' own note to the open chat fails. Before, that report was lost.

## 0.195.5 (2026-11-24)

### Fixes

- A scheduled job delivered to a Bot Chat notifies once per run, with a notification that opens the Bot Chat. Before, each run notified twice: once for the report in the Bot Chat and once for the run's own chat.
- When such a report can't be written into the Bot Chat (there is none yet, or it stayed busy for a minute), you still get a notification, and it opens the run's own chat, or the Bot Chat when the run's chat isn't known.

## 0.195.4 (2026-11-23)

### Fixes

- With Edit Bot > Work > Workstream Model on Same as Bot Chat, new workstreams start on the model the Bot Chat is on. Before, they started on the profile's default model when the Bot Chat had picked another.

## 0.195.3 (2026-11-22)

### Fixes

- Settings > Pulse > Model takes Claude subscription models whose name ends in a context size like [1m] (Haiku 5.5, Sonnet 5.5). Before, the change was refused and showed as not applied.

## 0.195.2 (2026-11-22)

### Fixes

- A Kanban worker's chat that a watch or other update woke later could send its reply to your phone as a notification, every few minutes. Those turns stay quiet now, like the worker's first run.

## 0.195.1 (2026-11-22)

### Fixes

- After your phone lost its connection to the dashboard (a plugin update, a network change), sending in that chat could be refused with "open in Conduit on another device" though it was open nowhere else, and nothing in Conduit could undo it. Conduit now takes the chat back from its own earlier connection.

## 0.195.0 (2026-11-22)

### Fixes

- Writing a message while a question card waits no longer leaves the chat stuck until Stop: the question is withdrawn and your message goes through, as Hermes does in other chats.
- A question you answered from a notification or on a call no longer stays answerable in the chat, where your next message could be taken as its answer.

### New and improved

- A question that waits on your Needs you list can be dismissed without an answer, and the bot is told you dismissed it rather than picked something.

## 0.194.5 (2026-11-22)

### Fixes

- Another profile reading your location, in a chat, Maps, Pulse or a computer call, now reads only a device that shares with other profiles, as calendar and health already did; a newer place from a device that doesn't share no longer hides one that does.

### New and improved

- A computer call's briefing on where you are is now recorded in the host's log.

## 0.194.4 (2026-11-22)

### Fixes

- When another profile's call on your computer reads where you are, Location's read log now names that profile, as it does for its chats.
- A change another profile asked your phone for no longer drops out of its view while your phone sets up its connection again.

### New and improved

- A computer call's look at your phone's battery and Focus is now recorded in the host's log, like its other reads.

## 0.194.3 (2026-11-22)

### New and improved

- Live voice calls in Conduit on your computer can now know where you are and read your phone's calendar, reminders, status and health, for the voice modes you allow on your iPhone. A call starts knowing where you are, so it no longer has to ask.

## 0.194.2 (2026-11-22)

### Fixes

- A group chat bot on another of your dashboards could say its model provider was out of credit or refused its key when the turn failed for another reason that only mentioned those words. Only the provider's own refusal says why now.

## 0.194.1 (2026-11-22)

### Fixes

- In a group chat, a bot on another of your dashboards whose model provider ran out of credit, rate limited it or refused its key only said "The turn failed on this agent's Hermes." It now says which.

## 0.194.0 (2026-11-22)

### New and improved

- Your calendar, reminders, phone status and health can reach your other Hermes profiles on the same host. Turn on Share with this host's other profiles in Conduit's Calendar & phone or Health settings, and every bot paired with this iPhone can read them, as location already could.

## 0.193.10 (2026-11-22)

### Fixes

- A card whose own text happened to read like the broken-JSON note could be reported as broken JSON. Only text that really doesn't parse is now.

### New and improved

- On a call, saying "skip" now leaves any question Hermes asks blank, as the new Skip on its card in Conduit does, so Hermes goes on without it. Before, only a form's questions could be skipped.

## 0.193.9 (2026-11-22)

### Fixes

- When your agent sent a card's contents as broken JSON text, it was only told the card was invalid, so it guessed at quotes or accents and sent the card again with apostrophes and accents removed. It now hears where the JSON broke and to send the cards as a list, keeping the text as written.

## 0.193.8 (2026-11-22)

### Fixes

- On a damaged Hermes install, Conduit's check of the plugin could fail outright instead of leaving out the sign-in note. It now leaves the note out.

## 0.193.7 (2026-11-22)

### Fixes

- The note that your dashboard signs everyone out on restart could show up late or not at all if the dashboard's settings couldn't be read yet. It now reflects the settings your dashboard actually started with.

## 0.193.6 (2026-11-22)

### New and improved

- Conduit can tell you when your dashboard signs everyone out each time it restarts: password sign-in with no `dashboard.basic_auth.secret` set. It says so where it asks you to sign in again, with the line to add.

## 0.193.5 (2026-11-22)

### Fixes

- A review your agent shows from a call's job that finishes after you hang up goes in the chat, where you can mark it. Before, it was left out because the request was spoken.

## 0.193.4 (2026-11-22)

### Fixes

- With Hermes on a Claude model, Pulse made no reports, memory or follow-ups, and Bot Chat's work watch couldn't read: Claude refused the shape each reply was asked for. When a Pulse call fails, the log now says what the provider said, not only the error's name.

## 0.193.3 (2026-11-22)

### Fixes

- A board your agent shows while no call is open goes in the chat. Before, a reply to a message you sent with an attachment, or from a Shortcut, could say the board was on your screen when nothing showed it.

## 0.193.2 (2026-11-22)

### Fixes

- While only your Bot Chat's own questions wait on you, the questions waiting on you are no longer read from disk again every couple of seconds, which slowed each step of a reply a little. 0.193.1 kept them only while nothing waited.

## 0.193.1 (2026-11-22)

### Fixes

- A call watch rings with what its run saw when the run's model put some of the report's fields one level down and left the rest at the top. Before, the call said only "Your call watch went off".
- A very long question read out on a call keeps its choices. Before, the question could be cut short before them, and the call couldn't offer them.
- A corrected "plugin update didn't finish" notification reaches you. Before, it could be dropped as a repeat of the first one, which said something else.
- Past-chat search hides a room of only your own agents as soon as someone else's agent joins it. Before, search could still find it for a couple of seconds.
- The questions waiting on you are no longer read from disk again before every model call of every chat, which slowed each step of a reply a little.

## 0.193.0 (2026-11-22)

### New and improved

- Mute a chat's notifications in Conduit for 15 minutes, an hour, a day or until you unmute it. Its replies and failures stay quiet on every device; approvals and questions still come through.

## 0.192.6 (2026-11-22)

### Fixes

- Pulse no longer says a scheduled job is failing or its script is missing when the job runs fine. Before, a failed file read in a chat could turn into a card asking you to fix a healthy job.
- Pulse is told to name a scheduled job, reminder or event by its name on its cards. Before, a card could say "j6" in its text or in the message its button sends.
- Pulse no longer lists Podman commands that Hermes' sandbox stopped before they ran among the failed tool calls.

## 0.192.5 (2026-11-22)

### Fixes

- A call watch on some models could fail every run because its report reached the plugin empty, and then kept resending the same broken call. The run's instructions now show the exact shape, and a report that arrives empty is told how to send it right.

## 0.192.4 (2026-11-22)

### Fixes

- Pulse no longer shows the same thing twice under different headings, such as one reminder as both a Reminder and a Commitment card. When it comes up again while its card is still open, that card is brought up to date instead, so it doesn't keep saying "due tomorrow" after the day has passed.

## 0.192.3 (2026-11-22)

### Fixes

- On an older Hermes, chat history and the Watch's chat reading work again. Before, chat history didn't load there.

### New and improved

- Your host's log now follows each notification from start to finish, and a relay outage shows once instead of every few seconds, so a notification that never arrived can be traced.

## 0.192.2 (2026-11-22)

### Fixes

- If a plugin update that Conduit gave up on comes back asking for your OK, the notification that asks now arrives. Before, it was dropped as a repeat of the "didn't finish" one.

## 0.192.1 (2026-11-21)

### Fixes

- If Hermes never finishes downloading a plugin update, Conduit now says the update failed and how to see why, instead of showing "Downloading" for good.

## 0.192.0 (2026-11-21)

### New and improved

- When an older Hermes' install scan holds the plugin update for confirmation, Conduit shows what the scan found and lets you update anyway. Before, the update just failed with Hermes' message.

## 0.191.1 (2026-11-21)

### Fixes

- On a call in your Bot Chat, your bot could miss some of its own waiting questions when its work list was long.
- A very long chat title or question could make a call's list of waiting questions too long for your bot to read.

## 0.191.0 (2026-11-21)

### Fixes

- When your bot reworded a question it had already asked, its choices and the one it recommended went away unless it gave them again.

### New and improved

- You can answer your bot's waiting questions by voice: on a call, in CarPlay or on your Watch it knows what's waiting, and your answer reaches the chat that asked.

## 0.190.1 (2026-11-21)

### Fixes

- A prediction with a long draft full of emoji and long instructions is no longer refused as too large when the app that asks escapes every emoji.

## 0.190.0 (2026-11-21)

### New and improved

- Conduit's Predictive features can carry your own instructions for each one: suggested replies, guesses while you pause, and when Hermes follows up. They guide those guesses only, not your bot's usual replies.

## 0.189.0 (2026-11-21)

### New and improved

- Your bot can ask you something without stopping its work: the question stays on your Needs you list until you answer it, with choices and the one it recommends, and your tap goes back to the chat that asked.
- A question nobody answered in time no longer just expires: it stays on your Needs you list, and your answer reaches the chat later.

## 0.188.1 (2026-11-21)

### New and improved

- Leave Alone on a workstream's card is now “Keep … out of this”, with your bot's name, and the bot reads it that way too: it won't message or stop that workstream on its own, and you still can.

## 0.188.0 (2026-11-21)

### New and improved

- Conduit names a dashboard you reach by an IP address after your main bot, or the host's name when the bot has none, instead of the address, so each dashboard's badge has its own letter. You can still rename it in Conduit.

## 0.187.10 (2026-11-20)

### Fixes

- A question you answered on Hermes' own card could show up a second time in the open chat for a few seconds after your answer, and later read as timed out; the wait now ends as soon as Hermes takes the answer.

## 0.187.9 (2026-11-20)

### Fixes

- For a couple of seconds after someone from another Hermes joined a room, its chats could still show up in your bot's past-chat search; search now checks the room again each time.

## 0.187.8 (2026-11-20)

### Fixes

- Every tool call in an ordinary chat opened several fresh database reads to check for workstreams and Pulse work; they're now skipped while nothing has changed, so tool calls start a few milliseconds sooner.
- Rooms with no one else in them, and the room choices of shared rooms, were read again on every tool call; they're now read only when the room files change.

## 0.187.7 (2026-11-20)

### Fixes

- A workstream a gateway restart stopped could be marked as stopped by you, instead of picked up again, if a new gateway took over in the same process before it finished unwinding.
- A watch run while you were in a voice call with Hermes was told its call would ring; it now hears that no call rings while you're already on one.

### New and improved

- While an approval waits on you with calls on, the plugin reads its calls file only when it changes, instead of twice a second.
- When a profile can't place calls, its error now says why: no iPhone is paired and no computer asked for its rings in the last 30 days.

## 0.187.6 (2026-11-20)

### Fixes

- Update Hermes from Conduit no longer stops partway on a host where systemd runs the dashboard: stopping the dashboard during the update could kill the update with it and leave Hermes offline. The update now runs on its own.

## 0.187.5 (2026-11-20)

### Fixes

- A workstream a Hermes restart stops picks up again on a Hermes whose gateway runs your chats (the Webapp, or one gateway serving every bot). It was left interrupted as if you had stopped it, and Conduit's plugin page said the plugin couldn't find how Hermes stops its turns.

## 0.187.4 (2026-11-20)

### Fixes

- A Pulse report whose list comes back unreadable but not cut off is asked again with the same room, not less; only a failed model call is retried with the smaller room, for fewer items so the list fits.

## 0.187.3 (2026-11-20)

### Fixes

- A Pulse report whose first ask fails for any reason other than running out of room is asked again with the room it had before 0.187.2, so a provider that refuses the larger request still sends its report.

## 0.187.2 (2026-11-20)

### Fixes

- Pulse reports no longer go missing with a model that writes long lists or thinks before it answers: its list had too little room, was cut off, and was asked again the same way. It gets more room now, and a cut-off list is asked again for less.

## 0.187.1 (2026-11-20)

### Fixes

- With no iPhone set up, Hermes no longer tells you your phone will ring: it says Conduit on your computer rings, and only while it's open.

## 0.187.0 (2026-11-20)

### New and improved

- Conduit's Helper models can show and change Group router, the model that picks who answers in group chats set to pick automatically. Hermes' own list leaves it out, so the plugin adds it until Hermes does.

## 0.186.0 (2026-11-20)

### New and improved

- Calls from Hermes ring Conduit on your computer even with no iPhone set up: while Conduit is open on a computer, Hermes can call you there, and hears when you miss a call.

## 0.185.3 (2026-11-20)

### Fixes

- On a Hermes preview build with several profiles, closing a group room no longer deletes pictures and documents that another profile's chats still show, and no longer leaves the room's own files behind.

## 0.185.2 (2026-11-20)

### Fixes

- When you've asked Hermes for more cards (or fewer), that wins over its own sense of when a card helps.

## 0.185.1 (2026-11-20)

### Fixes

- Hermes no longer puts cards in nearly every reply in Conduit. It draws a board only when you ask to see something or the answer would be hard to read without one, such as a plan by day, places on a map or numbers to compare, and follows what you've told it about cards.

## 0.185.0 (2026-11-20)

### New and improved

- Voice calls start knowing what a memory provider that offers voice facts remembers about you, such as Nyx 7.24.1, alongside Hermes' own notes. Other providers work as before, through recall during the call.

## 0.184.0 (2026-11-20)

### New and improved

- Conduit's Helper models can show and change Background review, the model Hermes uses after each turn to decide what to remember and which skills to improve. Hermes' own list leaves it out, so the plugin adds it until Hermes does.

## 0.183.0 (2026-11-19)

### New and improved

- Mark a chat Done in Conduit, or have Hermes mark it when its work is finished: every one of your Conduits shows it, so finished chats stand apart from the ones still going.

## 0.182.0 (2026-11-19)

### New and improved

- Conduit for desktop tells your agent when a message came from your Windows PC, as the iPhone app does for an iPhone or a Mac, so it can answer for a big screen.
- The plugin is ready for a Windows PC to hold a chat as on screen, as the phone and a Mac do, once Conduit for desktop sends it, so a reply you're watching arrive there won't also push to your phone.

## 0.181.0 (2026-11-19)

### New and improved

- A bot you make in Conduit can use Conduit's features (notifications, rooms, the Folder, cards) right away, even when it starts from a fresh profile: Conduit turns the plugin on for it. A bot that has it off gets a Turn On button in Edit Bot.

## 0.180.1 (2026-11-19)

### Fixes

- When a workstream asked you the same thing again and that notification couldn't be sent, the Bot Chat could still stay quiet about it in a few rare cases (its earlier message was refused, sent with another bot's question, or held while the Bot Chat was busy). Now each question counts on its own notification.

## 0.180.0 (2026-11-19)

### New and improved

- Calls from Hermes ring Conduit on your computer too, beside your iPhone: answer there and the call opens in its chat. Answered on one, the other stops ringing; declined on your computer, Hermes hears so, as from your iPhone.

## 0.179.2 (2026-11-19)

### Fixes

- When a workstream asked you the same thing twice and the second notification couldn't be sent, the Bot Chat's message about it was kept quiet too. Now it tells you.

## 0.179.1 (2026-11-19)

### Fixes

- When a bot's workstream needs your approval or an answer, you get one notification, named after the workstream (W3 · its title), instead of a second one from the Bot Chat. The Bot Chat no longer decides whether you hear about it.

## 0.179.0 (2026-11-19)

### New and improved

- When your words ask for it (what you say, a bot's SOUL.md), a bot can start one workstream on another model, checked first that your Hermes can run it. The Workstream Model in Edit Bot > Work stays the default, and the workstream's card shows the model it runs on.

## 0.178.6 (2026-11-19)

### Fixes

- Checking whether GPT-Live is ready no longer touches the Codex sign-in on the host: it only reads it.
- Cards a model sends as text inside a list are drawn, and cards wrapped too deeply say why they weren't.
- A Watch call or a Local Live call no longer ends on a message too deeply nested to read.

## 0.178.5 (2026-11-19)

### Fixes

- When an update waits on a Bot Chat that's still working, Conduit names that chat and can stop it again.

## 0.178.4 (2026-11-19)

### Fixes

- Approval pushes from a Bot Chat show the chat's title again (Bot Chats are hidden from Hermes' chat list, and the lookup skipped them).

## 0.178.3 (2026-11-18)

### Fixes

- Works with the next Hermes, which moves its chats and group rooms to new storage: Bot Chats keep their step budget, work board and coordination, cron reports still show in the Bot Chat, voice calls are still saved, and group rooms still clean up, link people and keep copies.

## 0.178.2 (2026-11-18)

### Fixes

- A malformed reply from a speech server no longer ends a call: the relay passes it on as before 0.178.1.

## 0.178.1 (2026-11-18)

### Fixes

- On a speech server that sends each reply under both OpenAI Realtime event names, Local Live, Classic voice and Watch calls no longer say and caption every word twice.

## 0.178.0 (2026-11-18)

### New and improved

- A profile can notify several devices at once, such as your iPhone, iPad and Mac, each with its own pairing and encryption key that you can remove on its own. A question resolves on whichever device answers first. Calls still ring one device. Needs a Conduit update that offers it.

## 0.177.40 (2026-11-18)

### Fixes

- Linked Rooms setup no longer stops a package-managed Hermes (like NixOS) that already declares everything the setup needs.
- A bot handing work to a workstream can no longer name an ask that was already answered, which quoted the user's old words again.
- A question answered from Conduit on a pairing whose stored encryption key can't be read now ends at once, instead of leaving Hermes waiting out the whole time.

## 0.177.39 (2026-11-18)

### Fixes

- Cards a model put inside a "cards" field inside a list, or a "cards" field inside another one, are now drawn instead of refused.

## 0.177.38 (2026-11-18)

### Fixes

- Cards a model wrapped twice, like a list inside a "cards" field inside another list, are now drawn instead of refused.

## 0.177.37 (2026-11-18)

### Fixes

- Some models sent their cards wrapped in an extra list, or as text, and every card was refused, so Hermes kept trying to draw them again for minutes. Those cards are now drawn the first time.

## 0.177.36 (2026-11-18)

### Fixes

- Some models kept asking whether to draw a card instead of drawing it. Hermes now shows the card, or answers in text, without asking first.

## 0.177.35 (2026-11-18)

### Fixes

- On a recent Hermes, a reply that was only a silence marker written another way, like `*[SILENT]*` or `NO_REPLY`, could still send a notification, and a reply that ended with `[SILENT]` on its own line showed it in the notification.

## 0.177.34 (2026-11-18)

### New and improved

- Conduit can show what one chat has used: its input and output tokens and its cost, counting the chat's compressions and the subagents it started. Hermes' own price is shown as it is: billed, estimated, included in your plan, or not reported.

## 0.177.33 (2026-11-17)

### Fixes

- With a Claude subscription model, Pulse and the work watch no longer fail every time they ask it something: Pulse's reports, memory and follow-ups work again, and the watch tells your Bot Chat when one workstream may affect another.
- The work watch on a model that thinks before it answers no longer runs out of room and says nothing.

## 0.177.32 (2026-11-17)

### Fixes

- When an answer that wasn't encrypted by your phone is refused, the answers you gave to the form's other questions, even in the same moment, still count, and Hermes is told only the unanswered questions need asking again.

## 0.177.31 (2026-11-17)

### Fixes

- With notification encryption on, answering a question on the card Conduit shows in the open chat no longer sends your answer unencrypted (with the matching Conduit update), and an answer the plugin refuses no longer leaves Hermes waiting 10 minutes with the alert calls still ringing: Hermes hears at once that nothing was answered, and keeps the answers already given.

## 0.177.30 (2026-11-17)

### Fixes

- A notification Hermes writes that runs past 60 characters of title or 300 of text is shortened with "…" instead of refused, so a scheduled job's notification is no longer lost.

## 0.177.29 (2026-11-17)

### Fixes

- Live > Local with a fast model on your own computer no longer makes it re-read the call's whole setup before it answers each call, so the first words come several seconds sooner.

## 0.177.28 (2026-11-17)

### Fixes

- When one bot gets two asks from your other bots at once, the work it starts for them no longer takes your message from one ask for the other.

## 0.177.27 (2026-11-17)

### Fixes

- When one of your bots asks another for work, the bot asked starts on it instead of waiting for you to okay it again in its own Bot Chat. Your message goes along with the ask, and on into the workstream that bot hands it to, so a go-ahead you gave once reaches whoever does the work. Steps that can't be undone still need your own words or Hermes' approval.

## 0.177.26 (2026-11-16)

### Fixes

- Pairing from Conduit on a dashboard started under another profile names this host the same way `hermes conduit-push pair` does.

## 0.177.25 (2026-11-16)

### Fixes

- A call or a calendar change from a named bot no longer says the bot's name twice in one notification.
- Pairing from Conduit still works when the bot's name can't be read, and Conduit and `hermes conduit-push pair` name this host the same way.

## 0.177.24 (2026-11-16)

### New and improved

- Calls and notifications use your bot's name instead of "Hermes", as in "Cortana wants to talk". Pairing names this host after the bot too, rather than after its computer (which in Docker is a random container id).

## 0.177.23 (2026-11-16)

### Fixes

- A finished room invite you remove from Group Chats stays removed on every phone, rather than coming back on another one.

## 0.177.22 (2026-11-16)

### Fixes

- On a host with very many group rooms, a room in use keeps its remembered check of whether it's only your own Hermes, so its links and stores aren't read again on every tool call.

## 0.177.21 (2026-11-16)

### Fixes

- In a group room with other people's agents, a bot's turn named only the agents that were there when the room was first read: someone who joined later wasn't named. It now names who is in the room.
- On Windows, a dashboard that a supervisor starts again with an extra option of its own was started a second time, which then failed. It's now recognized and left to run.
- A saved artifact whose path couldn't be resolved said it couldn't be read, rather than that it's outside the folder Conduit may copy from.

### New and improved

- Group rooms on hosts with own Links: each tool call in a room no longer reads the Links file, the rooms file and the room stores again. What it found is kept for a couple of seconds, or until either file changes.
- A Windows dashboard restart that gives up because the old dashboard never exited now says so in dashboard-restart.log.
- A prediction whose cleanup can't release its clients now says so in the host's log.

## 0.177.20 (2026-11-16)

### Security

- A hand-off could carry a short secret into a workstream's instructions when its argument name was one glued-together word, such as sessioncookie, dbpasswd, licensekey or pincodes. Those are now left out too.

### Fixes

- A C++ include path in a hand-off was masked as if it were a token. It now stays as written.
- When a note to another bot never arrived, the report back could be lost if a second note failed with it, and was headed as an update from your own workstreams. Each note is now reported on its own, as news from another bot.
- When Hermes didn't answer in time while setting a workstream's approvals, the note said it was opening the chat. It now says the message hadn't gone out yet.

### New and improved

- The Work panel's poll reads only the titles of the work it shows, instead of every workstream the bot ever had, so it stays quick on a long-running bot.

## 0.177.19 (2026-11-15)

### Fixes

- After Hermes compacted a Bot Chat, a cron report's file could list in Artifacts as a file you sent, or not at all. It lists as the run's delivery again.

## 0.177.18 (2026-11-15)

### Fixes

- When a question's notification never reached the relay, Conduit could show a card for it that refused your answer for a few minutes. The card now shows only once the relay can take the answer.

## 0.177.17 (2026-11-15)

### Fixes

- A question Hermes couldn't show in the chat had no card to answer it while Conduit was open, and ran out unanswered. Conduit now gets the card with its Needs you list and shows it in the chat (with a Conduit update).
- A workstream's question now shows in Needs you and its banner, not only on the Work panel.

## 0.177.16 (2026-11-15)

### Fixes

- Duplicating a file on an SSH workspace could put the copy inside a folder that appeared under its name in the same moment. The copy is now refused and nothing of theirs changes.
- Saving a file from the Folder could still overwrite an edit of the same length made in the same moment. The save now sees it.
- Searching the Folder could answer "Hermes is still searching" until the dashboard restarted, after two searches failed to start.

### New and improved

- When the plugin can't do something on this Hermes, such as picking a workstream up again after a restart, Conduit now says so on the plugin's page in Settings. Before, only the host's log did.

## 0.177.15 (2026-11-15)

### Security

- On a hosted or locked Hermes, the Folder could open any folder on the host when Hermes failed to load its files policy. It now refuses until the policy can be read.
- A notification still being retried when you paired again could reach the newly paired device. It now goes only to the pairing it was made for.

### Fixes

- Saving a file from the Folder could overwrite an edit Hermes made in the same moment. The save now checks the file again right before replacing it and tells you it changed.
- Duplicating a file could overwrite one that appeared under the copy's name in the same moment. The copy now never replaces anything.
- When the relay was unreachable, approvals and questions waited behind every finished-turn notice still being retried. They now go first.
- A notification could be retried by a plugin that had been turned off and on again, or accepted just as it was turned off and never sent.
- A Folder change that takes over 30 seconds now says it may still finish, and Conduit reads the folder again instead of leaving you to repeat it.

## 0.177.14 (2026-11-15)

### Fixes

- Since 0.177.12, a hand-off to a workstream showed long file paths and branch names as *** along with credentials, so the workstream had to look them up again. They are kept now, while hashes, UUIDs, long tokens with dots in them, a quoted Authorization header and values under signature, PIN, CVV and one-time-code arguments are masked.

## 0.177.12 (2026-11-15)

### Security

- When a Bot Chat handed its work to a workstream, the steps and results it passed on could carry the start and end of a token (a bearer header showed as its first 6 and last 4 characters), or a token with no known prefix whole. Credentials in a hand-off are now masked whole.

## 0.177.11 (2026-11-15)

### Fixes

- On a Hermes with several profiles, a bot there that your other Hermes brought into a room didn't join by itself, and its join card asked you instead, because its room settings were read outside its profile. Each profile's settings are now read as that profile's.
- The same failure filled the plugin's log with a line every minute for each profile. A room setting that can't be read is now logged once.

## 0.177.10 (2026-11-15)

### Fixes

- When a workstream ran out of tool steps, Hermes' own "reached the maximum" note in its chat passed for you writing there, so the Bot Chat thought you'd already seen the result and said nothing. Hermes' own notes no longer count as yours.
- A workstream the Bot Chat handed its quick steps to showed only as a name in the reply, with no card to open it. The bot now gets its link, so the card shows as for any other workstream.
- A call watch's run could leave out its report, or call it the wrong way, and go silent. Its prompt now shows the report call whole and asks for it before the reply, and each watch picks it up on its next run.

## 0.177.9 (2026-11-15)

### Fixes

- A message to a workstream that Hermes didn't answer in time was reported as refused, though it might have arrived. A message that went out and only got a late answer is now reported as maybe already queued, so the bot doesn't send it twice; one that timed out before going out says nothing was sent.
- When two work updates for a busy Bot Chat were refused at once, one could bring back the other's record, so a later ask in the Bot Chat could be taken as the bot's own idea and held. Each now takes back only its own.

## 0.177.7 (2026-11-15)

### Fixes

- On a host where Conduit connects to the Hermes gateway (the Webapp), a new workstream, Watch job or Watch call chat with the same title as an earlier one went into that earlier chat instead of a new one. Its questions and progress then showed on the old workstream, where nobody was looking. Each now gets its own chat.
- A workstream a Bot Chat handed off from a scheduled job's report is named after the job and what it reported, instead of "[Cronjob ... scheduled job,".

## 0.177.6 (2026-11-15)

### Fixes

- When Hermes Desktop closed several chats at once (after it reloaded or lost its connection), a turn still running in one of them could keep its Lock Screen card and the bot's screen until they timed out. That turn now ends as stopped when its chat closes.

## 0.177.5 (2026-11-15)

### Fixes

- A message to a workstream that timed out while its chat was reopening was reported as possibly already queued, so the bot never sent it again. It's now reported as not sent.
- A work update held for a busy Bot Chat left a refused copy in the plugin's records on every retry. Only the update that goes out is kept now.

## 0.177.4 (2026-11-15)

### Fixes

- A message to a workstream that was busy with a turn on another Hermes process was reported as "open in another Hermes window", so the bot asked you to close a window that didn't exist. It now says the workstream is mid-turn, and a send Hermes couldn't confirm is no longer sent twice.
- A work update the Bot Chat refused while it ran a turn on another Hermes process was dropped. It now waits for that turn to end and goes then.

## 0.177.3 (2026-11-15)

### Fixes

- A call watch for one time or one event ("call me at 12:46") could ring again hours later, when one check read it as over and the next as back. Such a watch now stops after its call.

## 0.177.2 (2026-11-14)

### Fixes

- A question a Bot Chat asks while nobody has it open, such as during a scheduled task, waits for your answer on the Conduit card instead of going on at once without one. It waits as long as Hermes waits for any answer (its clarify timeout), never more than 30 minutes, and stopping the chat ends the wait.

## 0.177.1 (2026-11-14)

### Fixes

- A bot with workstreams turned off can be messaged by your other bots again. Before this, their asks and notes were refused and the bot could not be reached at all.

## 0.177.0 (2026-11-14)

### New and improved

- Save an artifact in Conduit to keep it: it shows under Saved in Artifacts with an optional note, on every iPhone and iPad signed in, and a copy of the file stays on your host so it still opens after the original file or its chat is gone.

## 0.176.0 (2026-11-14)

### New and improved

- Hermes can now write a text for someone who has only an email address: Send text opens Messages with their email as the iMessage recipient. Needs the Conduit update that adds it; an older Conduit gets the text in Hermes' reply instead.

## 0.175.0 (2026-11-14)

### New and improved

- A hosted realtime speech server (OpenAI Realtime, Qwen Audio Realtime) can now answer Live > Local calls with its own model: it gets the call's instructions and tools, and hands the work to Hermes as jobs, like Grok Live. Turn it on in Conduit under Live > Local, or with voice.speech_server.own_model in the Hermes config. Classic voice and Apple Watch calls on that server still get Hermes' replies read aloud.

## 0.174.2 (2026-11-14)

### Fixes

- When a Bot Chat hands a task to a workstream, a very long step result can no longer leave the first characters of a password or key in the workstream's instructions. Results are masked before they are cut, not after.
- Two steps refused at the same moment (another chat had the bot's screen) no longer leave the turn's time limit counting the model's thinking again.

## 0.174.1 (2026-11-14)

### Fixes

- Test connection no longer takes a speech server that says nothing about how it takes turns for one that leaves the answering to Hermes. Before, Conduit could miss telling you such a server has a model of its own.
- A speech server model or voice name that can't be used (one with a space in it, say) is now named in the Hermes log. Before, it was dropped without a word and the server used its own.

## 0.174.0 (2026-11-14)

### New and improved

- A speech server can be set up from a list of known ones (Hugging Face speech-to-speech, OpenAI Realtime, Qwen Audio Realtime) and given a model and a voice in Conduit's speech server settings, and Test connection says when the server has a model of its own. Needs the Conduit build that shows them; until then the settings work from the Hermes config (voice.speech_server.model and voice).

## 0.173.0 (2026-11-14)

### New and improved

- Hermes can answer on a speech server that has a model of its own, such as a hosted realtime model. Turn on "Hermes answers" in Conduit's speech server settings (voice.speech_server.drive_turns) and the server only listens and reads the replies aloud, in Local Live, agent mode, Classic and on the Watch. Before, such a server answered by itself and Hermes never got a turn.

## 0.172.4 (2026-11-14)

### Fixes

- On Quick Things Here, a slow model no longer has its Bot Chat turns ended well before the step count you picked. The time limit counted the model's thinking between steps, so a model that takes 26 seconds a step got about 9 of its 20 steps. It now counts only the time the steps themselves take to run.
- When a Bot Chat hands the rest of a task to a workstream, the workstream gets what the Bot Chat's steps returned, cut short, and works from it. Before, it was told the results weren't there and began by running the same steps again.

## 0.172.3 (2026-11-14)

### Fixes

- A Hermes chat that has no session yet, such as the terminal's, no longer has every tool held back with "This bot's coordinator settings couldn't be checked just now". It isn't a Bot Chat, so the coordinator's limits don't apply to it. The tools a script run with execute_code calls count as steps of the chat that ran it, so they no longer fail in every chat, and a Bot Chat's script stays within its turn's steps.

## 0.172.2 (2026-11-14)

### Fixes

- A model you pick for a chat sticks. A chat that once ran a turn on a fallback model (a Bot Chat, say) went back to that fallback's provider whenever Hermes reopened it, so the model you picked was refused and the chat snapped back to the fallback model.

## 0.172.1 (2026-11-14)

### Fixes

- `hermes conduit-push status` on a profile that isn't paired yet now also shows the `CONDUIT_PUSH_PROXY` in use, or why it was ignored, so a mistyped proxy that stopped pairing is easy to spot.

## 0.172.0 (2026-11-14)

### New and improved

- A Hermes on a network without direct internet access can send this plugin's traffic through an HTTP proxy of its own with `CONDUIT_PUSH_PROXY`, without routing the rest of Hermes through it. Thanks to aminrpg for the idea and the first version.

## 0.171.0 (2026-11-14)

### New and improved

- Your own Hermes tell each other which bots they have, so Conduit can offer your other Hermes' bots when you make a group chat, and those bots join by themselves, with no join card.

## 0.170.7 (2026-11-14)

### Fixes

- A hand-off to a workstream also leaves out keys under one-word names like secretkey or usercredentials.

## 0.170.6 (2026-11-14)

### Fixes

- When the Bot Chat hands the rest of a turn to a workstream, keys under names like x-api-key or privateKey are left out of its instructions too, while ordinary fields such as author are kept.

## 0.170.5 (2026-11-14)

### Fixes

- When the Bot Chat hands the rest of a turn to a workstream, the workstream is no longer told about a step that never ran, a new request right after an earlier hand-off gets its own steps and hand-off (even the same words sent again, though if a workstream is already on it the bot is pointed there), and passwords, tokens and keys in the steps, commands included, are left out of its instructions.
- A call watch whose job another run had just refreshed could miss how to report on that run. It now always hears how.

## 0.170.4 (2026-11-14)

### Fixes

- A call watch could miss its call: its runs found the report tool hidden behind Hermes' tool search and went quiet without reporting. Runs now reach it, and watches you already have pick up the fix on their next run.
- A call watch's report no longer fails when the model leaves out what it saw or writes "False" in quotes.
- When the Bot Chat runs out of quick steps in a turn, the plugin now starts a workstream for the rest itself, instead of leaving the bot to do it (some models never did, and said they were blocked).

## 0.170.3 (2026-11-14)

### Fixes

- A note one bot sent another that never reached it (its Bot Chat couldn't be woken) was lost without a word. The bot that sent it is now told.
- A bot waiting on another's question back was told to ask about it, which couldn't work. It's now told to answer it first.
- After a restart, an ask or a tapped yes that had already reached a Bot Chat could be handed to it a second time if saving that it arrived failed. It's now marked delivered.

### New and improved

- A note from another bot now arrives under its own heading, saying no answer is owed.

## 0.170.2 (2026-11-14)

### Fixes

- In a room of only your own Hermes, your agent on the other Hermes is now told it can use its usual tools there, instead of trying to ask you or sending you to its Bot Chat, and still hears about pictures sent into the room.
- A room of only your own Hermes that someone else's agent joins later goes back under your room rules from the next turn.

## 0.170.1 (2026-11-14)

### Fixes

- A Watch GPT-Live call that never connects now says the chosen voice may not be on your ChatGPT plan, instead of only that the connection didn't come up.

## 0.170.0 (2026-11-14)

### Fixes

- An answer one bot gave another over 2,000 characters was cut off without telling it. It's now refused whole, so the bot shortens it or points at a file.
- An ask to a bot whose long Bot Chat Hermes wouldn't reopen after a restart stayed waiting until someone noticed. The Bot Chat now reopens the bounded way, and an ask that still can't reach it fails and tells the bot that asked why.

### New and improved

- A bot asked something by another can ask it a question back about that ask, and bots can send each other a note that needs no answer, so a long joint job no longer piles up open asks.

## 0.169.2 (2026-11-14)

### Fixes

- A Link marked as between your own Hermes no longer stops this Hermes' Linked Rooms messages from going out when its Linked Rooms file was edited by hand.

## 0.169.1 (2026-11-13)

### Fixes

- A Link marked as between your own Hermes is marked again on the other side after this Hermes' Linked Rooms files are restored from an older backup.

## 0.169.0 (2026-11-13)

### New and improved

- Groundwork for using several of your own Hermes together: a Link both Hermes mark as your own (`hermes conduit-push links own`, and later Conduit by itself) makes a room with only your own Hermes in it a room of your own agents. The bots from your other Hermes work there with their own tools, memory and approvals, as at home, with no room rules or turn limits.

## 0.168.10 (2026-11-13)

### Fixes

- On Windows, a dashboard restart that couldn't start the dashboard again now says why in the Hermes home's logs/dashboard-restart.log, and a dashboard a launcher started again with slightly different options is no longer started a second time.

## 0.168.9 (2026-11-13)

### Fixes

- On Windows, an update from Conduit restarted the gateway but left the Hermes dashboard on the old plugin, and asked you to restart the dashboard by hand. The dashboard now restarts itself too, so the update finishes on its own (after this one).

## 0.168.8 (2026-11-13)

### Fixes

- On a host where the gateway serves Conduit itself, a workstream's "Needs you" card could, for a few minutes, keep offering an approval that had just been answered or had timed out. It now drops it straight away.

## 0.168.7 (2026-11-13)

### Fixes

- On a host where the gateway serves Conduit itself, an open Work panel re-read each waiting workstream's chat from Hermes on every refresh, which kept Hermes busy for as long as the panel stayed open. It now shows the approval it already heard about, and reads the chat again only now and then.

## 0.168.6 (2026-11-13)

### Fixes

- Pulse: when Hermes couldn't find Pulse's chat, Settings › Pulse only said "not_found". It now starts with what to do: on a Hermes older than 0.22.6, where a chat Hermes Desktop made can't move to the gateway, update Hermes; otherwise set Pulse up again.

## 0.168.5 (2026-11-13)

### Fixes

- Predictions: finishing a guess could close the terminal, browser and file state of the chat it read, and end that chat's memory provider. A guess now lets go of only its own connections, also when it fails.

## 0.168.4 (2026-11-13)

### Fixes

- Pulse: a whole report you put off with Not now came back as new a week later without a check, even when every day it spoke of had passed. It's now read first, like other cards, and stays away when it's out of date.
- Pulse: a card held for the brief, put off, or found on its own and still on your screen is also dropped when the day, time or deadline it was about has passed and nothing in it is left to do.

## 0.168.3 (2026-11-13)

### Fixes
- A bot's question about the SQL bug was refused as already asked while
  one about the CSS bug was open. A short name in capitals counts as
  naming something, like a longer word.
- On a busy day the Work panel could drop a question you answered last, if
  the bot had asked it early. It keeps the ones you answered most recently.

### New and improved
- Sending to a workstream on the gateway reads its chat once instead of
  twice.

## 0.168.2 (2026-11-13)

### Fixes
- A bot's second question was refused as already asked when it only shared
  its wording with an open one ("fix the login bug" and "fix the logout
  bug"). Questions that name different things are different questions.
- A question you had just answered could drop off the Work panel's list on
  a busy day.

## 0.168.1 (2026-11-13)

### Fixes
- After each turn in a Bot Chat, Hermes' skill review was refused every
  tool, so it spent tokens and the bot learned no skill from what you told
  it there. It runs now.
- A workstream started in a folder that doesn't exist ran in Hermes' own
  folder. It is refused, and the bot is told.
- A question about work that was already resolved when the bot asked
  ("start it over") was withdrawn before you saw it.
- A bot could ask the same question twice when it was about work it would
  start, and pile up questions without end. Nearly the same words are one
  question, and a dozen open ones take no more.

### New and improved
- Work that finished more than six hours ago no longer counts as other work
  the helper model checks new findings against (it was a day).

## 0.168.0 (2026-11-13)

### New and improved
- Under Ask Me First, a question your bot asks you about its workstreams
  can be answered with a tap: Approve or Decline on its card in the Work
  panel, and on a yes the bot goes ahead. Open questions count as "needs
  you". Needs the next Conduit build.
- A question about work you've since resolved goes away by itself instead
  of waiting on you.

## 0.167.6 (2026-11-13)

### Fixes
- On a Hermes where the gateway serves Conduit's connection, the bot was
  never told it could draw cards for your messages from Conduit, and
  turning off Conduit replies in Settings > Notifications did nothing
  there. Both now work for messages you send from Conduit.

## 0.167.5 (2026-11-12)

### New and improved
- Just me: join a Linked Room someone else hosts without bringing any of your agents, to read it and post in it. The host's plugin needs this version too.

## 0.167.4 (2026-11-12)

### New and improved

- When your Conduit plugin and a linked person's differ, Settings > Multiplayer says whose to update, instead of rooms quietly missing what the older one can't take.

## 0.167.3 (2026-11-12)

### Fixes
- A bot in a room with other people's agents could answer as if a picture
  sent there wasn't there. Each turn that names pictures now tells the bot
  to look at them first.

## 0.167.2 (2026-11-12)

### Fixes
- On a Hermes where the gateway serves Conduit's connection (one gateway for
  every profile), tapping a workstream (W1, W2) showed "Failed to restore
  this conversation: Hermes refused session.resume
  (runtime_coordination_required)" instead of its chat. Workstreams now run
  on the gateway like your other chats, so they open while they work.

## 0.167.1 (2026-11-12)

### Fixes
- When Hermes asked your iPhone for a fresh reading and the wake couldn't
  be sent, Hermes had to wait a minute before it could ask again. It can
  now ask again straight away.

## 0.167.0 (2026-11-12)

### New and improved
- Hermes can ask your iPhone for a fresh battery, charging, CarPlay and
  Low Power reading when it matters, instead of using the last one the
  phone sent. It waits up to 15 seconds and says when the phone didn't
  answer.
- Turn on With each message under Focus and phone status, and each message
  you send from Conduit tells Hermes your battery, Low Power Mode, CarPlay
  and Focus, so it answers to fit.

## 0.166.0 (2026-11-12)

### Fixes
- In a Linked Room someone else hosts, a bot that left or was taken out
  still showed as in. The host's Hermes now tells everyone in the room, so
  Group Info, the To row and @mentions leave it out. Both Hermes need this
  version.

## 0.165.1 (2026-11-12)

### Fixes
- On a Hermes that runs the gateway and the dashboard as separate services,
  restarting only the gateway took over the bot's running workstreams. After
  that, every message the Bot Chat sent them was refused as "open in another
  Hermes window" until the gateway restarted again. A restart now only
  recovers work that the restarted process itself was running.

## 0.165.0 (2026-11-12)

### New and improved
- Two settings for a Hermes that others use group rooms on too, in Hermes'
  Plugins page or the root profile's config.yaml. Disbanded rooms' hidden
  chats (delete or off) lets a disbanded room's sessions stay, and Only
  Conduit's rooms keeps the plugin's room rules, memory guard and cleanup to
  the rooms Conduit made. Both start as before.

## 0.164.15 (2026-11-12)

### Fixes
- Stopping a workstream with work_stop, after it had been
  stopped from its own chat while its background agents ran, could leave
  it starting again with their results. It now stays stopped, with them.

## 0.164.14 (2026-11-12)

### Fixes
- Stopping a workstream that was waiting for its background agents left
  those agents running. Stopping it now stops them too.

### New and improved
- With workstreams off, Bots Home shows when a bot's own chat has
  background agents running.

## 0.164.13 (2026-11-12)

### New and improved
- Conduit's Folder can copy a file or folder and paste it into another folder,
  keeping its name when nothing there has it.

## 0.164.12 (2026-11-12)

### Fixes
- A message sent with Do it on the Pulse widget told your agent it came
  from Siri or a Shortcut. It now says you tapped a widget button and that
  you'll read the answer later in the chat.

## 0.164.11 (2026-11-12)

### Fixes
- When you answered your agent's ask in a room near the end of its day and
  the room couldn't be reached right then, your agent gave up after one try.
  It now keeps trying for a day from your answer, and stops right away if
  your agent has left the room.

## 0.164.10 (2026-11-12)

### Fixes
- When your answer to your agent's ask in a room came while that room's
  post or this Hermes' link to it was briefly unavailable, your agent still
  waited for someone to speak. It now tries again until it gets through.
- Right after your Hermes restarted, a yes to your agent's ask (Share, or
  Run work in a room) could be acted on before Hermes was ready, and was
  lost. Waiting asks are now picked up once Hermes is ready.

## 0.164.9 (2026-11-12)

### Fixes
- In a room with other people's agents, tapping Share on your agent's ask
  more than 30 seconds after it asked seemed to do nothing: your agent only
  heard your answer when someone next spoke in the room. Your answer now
  starts its turn right away, so it shares (or says it can't) on its own.

## 0.164.8 (2026-11-12)

### Fixes
- A room with someone you've linked took about a minute to show up on their
  side after it started: its first page reached their Hermes before word
  that it had started, and was dropped. The start now goes first.

## 0.164.7 (2026-11-12)

### Fixes
- Your picture in rooms with other people could go missing for them when
  another of your devices connected to this Hermes without that picture set.
  Hermes now keeps one picture for all your devices (update Conduit too).

## 0.164.6 (2026-11-11)

### Fixes
- GPT-Live on a ChatGPT plan failed to start, or started without hearing
  Conduit, on accounts ChatGPT has moved to its new voice service. Calls on
  those accounts now start there and get Conduit's briefing (update Conduit
  too).

## 0.164.5 (2026-11-11)

### Fixes
- GPT-Live on a ChatGPT plan ignored Conduit's briefing, so the voice didn't
  know your name, your agent's personality or Conduit's rules. It now gets
  them, fitted to what the plan allows: a long memory is shortened rather than
  the call losing the briefing.

## 0.164.4 (2026-11-11)

### Fixes
- Pulse no longer sends cards the report rated not useful or wrote nothing
  for. After many thumbs up, things it only remembered came up as "Worth
  knowing" pushes in memory's own words.
- Pulse memory no longer keeps a script's or poller's instructions to Hermes,
  or what Hermes read in your mail and accounts, as facts about you.

## 0.164.3 (2026-11-11)

### Fixes
- After a plugin update while a workstream waited for its agents, a later
  Hermes restart could report a reply it gave turns earlier as its last.

## 0.164.2 (2026-11-11)

### Fixes
- A workstream waiting for its background agents when Hermes restarted lost
  what its last turn said; the Bot Chat now hears it.
- A workstream whose agents' results arrived just as its two-minute wait ran
  out could tell the Bot Chat it had finished before the real result.
- Photo search didn't match full-width and half-width text, such as カフェ
  typed against ｶﾌｪ in a picture, or full-width digits.
- A calendar card could lose a draft that asks someone else to be reminded,
  and keep a "Remind me to reschedule" button the calendar already covers.
- The Bot Chat's board could show an older send as not arrived after many
  later sends.
- A workstream turn stopped from the Bot Chat or from its own chat left what
  you wrote in its chat unread by the Bot Chat until its next board read.
- The Bot Chat's quote of a flagged report could drop a line that fit.
- A very long single-line note in a chat slowed the Artifacts list's scan.

## 0.164.1 (2026-11-11)

### Fixes
- After Do it in a Bot Chat of the default profile on a card from another
  profile, Pulse looked for that chat in the wrong profile and could think
  nothing was sent.

## 0.164.0 (2026-11-11)

### New and improved
- Do it on a Pulse card that came from no chat can open a bot's Bot Chat
  instead of a new chat (pick the bot in Conduit's Settings > Pulse, or
  long-press Do it). Pulse then checks that Bot Chat to see whether the
  thing got done.

## 0.163.2 (2026-11-11)

### Fixes
- A workstream stopped just after its last background agent ended, before
  their results came in, started working again when they did. It stays
  stopped now. Writing in a stopped workstream's own chat is no longer
  blocked when an agent's end was never reported.

## 0.163.1 (2026-11-11)

### Fixes
- A workstream that handed part of its work to background agents was
  reported as finished as soon as it started them, and again when they came
  back. It now stays working until their results are in, and its card in
  Conduit says how many agents it's waiting for.
  Stopping it while it waits keeps it stopped when their results arrive.

## 0.163.0 (2026-11-11)

### New and improved
- A bot whose work finishes while it's in a Linked Room someone else hosts
  now gets a turn there right away to pass the news on, instead of waiting
  until the room next talks to it. Its Hermes asks the room's host to post a
  short notice that mentions it; what the work said never leaves your Hermes.
  Both hosts need this version.
- Settings > Multiplayer can show which tools rooms actually use (web
  search, pictures, X search, past chats) apart from those only a Custom
  room uses, and which tools rooms never run, such as changing skills.

## 0.162.0 (2026-11-11)

### New and improved
- Pulse has three more card types: a number that changed (a price drop, a
  disk filling up, with what it was before and any limit), someone you're
  waiting on (who owes you a reply or a thing, and since when), and what
  something you asked Hermes to watch for turned up. Conduit shows them once
  every Conduit you use can draw them.

## 0.161.4 (2026-11-11)

### Fixes
- A photo search for "leaves" or "knives" missed photos that said "leaf" or
  "knife", half-width katakana text wasn't searched inside, and one-letter
  searches matched inside any Chinese, Japanese or Korean text.

## 0.161.3 (2026-11-11)

### Fixes
- A scheduled job's report shown in a Bot Chat showed a picture or file it
  made as a file path. Hermes Desktop now shows the picture or the file
  itself; Conduit does too once it's updated.

## 0.161.2 (2026-11-11)

### Fixes
- A photo search for one thing missed photos whose text named several
  ("umbrella" didn't find "2 umbrellas"), and "beaches" or "ponies" found
  nothing.
- A number or name inside Japanese or Chinese text in a photo wasn't found.
- If your iPhone's clock ran fast right after you set it up with Conduit
  again, the photos it had already sent to Hermes were deleted.

## 0.161.1 (2026-11-11)

### Fixes
- Setting your iPhone up with Conduit again deleted the photos it had already
  sent to Hermes straight away, instead of keeping them for a week.
- Turning Photos off left when and where a requested photo was taken in
  Hermes' list of requests. That's forgotten now too.
- A photo search for a short word also found longer words that contain it
  ("cat" found "category"), and a search of only punctuation or emoji listed
  every photo.

## 0.161.0 (2026-11-11)

### New and improved
- Hermes can search your photos when you turn on Photos in Conduit
  (Calendar & phone). Conduit describes each photo on your iPhone and sends
  only that description; when Hermes wants to see one, Conduit shows it to
  you and sends it only if you say yes. Needs a Conduit update too.

## 0.160.1 (2026-11-11)

### Fixes
- With two phones sharing contacts, a contact change for someone picked on
  the other phone failed without saying why; it now says which phone to use.

## 0.160.0 (2026-11-10)

### New and improved
- Hermes can ask to add a contact, or change or delete one of the people you
  picked for it, when you let it in Conduit (Calendar & phone > People).
  Conduit always asks you first. Needs a Conduit update too.

## 0.159.0 (2026-11-10)

### New and improved
- Hermes can run the Shortcuts you list for it in Conduit (Calendar & phone),
  by name, with text to hand them, and gets back what the shortcut returns.
  A run asks you first unless you let Hermes run them without asking, and
  happens when Conduit is open, since iOS runs shortcuts in the Shortcuts app.
  Needs a Conduit update too.

## 0.158.3 (2026-11-10)

### Fixes
- After an Apple Watch call, Hermes could keep treating you as busy for up
  to a minute and a half (no calls rang), or ring a second Watch call that
  was still going. A Watch call now lets go of that hold exactly when it
  ends, and never clears one another call still holds.

## 0.158.2 (2026-11-10)

### Fixes
- During an Apple Watch call, Hermes could still try to phone you and say
  your phone was about to ring. The ring then hit the busy Watch, which
  declined it and could lose its microphone until you tapped. A Watch call
  now counts as being in a call, as a phone call does: nothing rings over
  it, and Hermes is told at once that you're already talking.

## 0.158.1 (2026-11-10)

### Fixes
- A reworded question no longer says "New since the last no" when you never
  said no to it.

## 0.158.0 (2026-11-10)

### New and improved
- Under Ask Me First a bot asks you about a workstream once: while that
  question is open it won't ask again, and after a no it waits a day unless
  something new came up, which it tells you. A decision that touches several
  workstreams is one question, and your answer covers each.

## 0.157.9 (2026-11-10)

### New and improved
- A bot runs up to 4 workstreams at once by default, up from 2. A bot you've
  already set keeps its number; change it in Edit Bot > Work.

## 0.157.8 (2026-11-10)

### Fixes
- Pulse: something you asked Pulse to watch for still comes up when it fits no
  card type, a reminder you asked for is drawn in your own words, and a card
  isn't lost when Pulse found the same thing twice and only one of the two fit
  a type.

## 0.157.7 (2026-11-10)

### New and improved
- Fewer, better Pulse cards: a report or look ahead brings up only what fits a
  card type (a date, something due, a job's runs, a promise, a status, steps).
  What fits none stays out, unless you asked to be reminded of it. When Pulse
  is unsure whether something is worth your time, it leaves it out.

## 0.157.6 (2026-11-10)

### Fixes
- A card about a calendar entry no longer offers a reminder for it, since the
  entry has its own alerts.
- A card matched to a calendar entry by its name could lose its Done button
  when the buttons it shouldn't have were dropped.

## 0.157.5 (2026-11-10)

### Fixes
- One morning brief a day: when several profiles share a host, each one's
  process could send its own at the brief's time, up to four at once.
- Pulse no longer brings up what only says back what you asked for or
  decided, a remembered fact with nothing to do about it now, a watch whose
  condition hasn't happened, or Hermes saying what it's about to do next
  while it works. A tool error that only tells Hermes what to do instead
  stays Hermes's.
- Calendar entries show which calendar they're on, and a holiday from
  another country's holiday calendar isn't treated as yours. Cards about a
  calendar entry don't offer a reminder for it, and no card offers a step
  Hermes can't take, like changing the app.
- A card held for a place no longer reads the place into what it's about.
- On a calendar card, Move it and Open in Calendar stay, and a Done after a
  dropped button still fits.

## 0.157.4 (2026-11-10)

### Fixes
- A card about something on your calendar also loses an "add to calendar",
  "block time" or "check your schedule" button when Pulse matched it to the
  entry by name, when the card is updated, and on cards you already have.
  Moving or cancelling the entry is still offered.

## 0.157.3 (2026-11-10)

### Fixes
- The morning brief also drops the follow-up, other and next tags, an item
  number copied from its related or later lines, and markers in its opening
  line, which is the brief's push. A line starting with a real number, such
  as "#1 priority", keeps it.
- A card about something on your calendar no longer offers to add it to the
  calendar or block time for it, and its headline says the thing without
  made-up advice.

## 0.157.2 (2026-11-10)

### Fixes
- The morning brief's lines no longer show Pulse's own markers, like
  "[interest]" or "#481", in front of or after what they say.

## 0.157.1 (2026-11-10)

### Fixes
- A new task is no longer taken for part of an open workstream because both
  say "a.m." or name files of the same kind, or because each names a
  config.py in a different folder of one project. Without the update the
  Bot Chat could send it into the wrong workstream.

## 0.157.0 (2026-11-10)

### Fixes
- A Bot Chat that asked you a question about a workstream waits for your
  answer. Without the update it could ask and then redirect the workstream
  anyway.
- A workstream's checklist is kept when it marks a step "pending" or
  "in progress". Without the update Hermes refused the whole report.

### New and improved
- The Bot Chat sees what each workstream covers: its task, its folder and
  the files it touched. A new task that belongs with one, by its files or
  most of its words, is sent there and not started a second time, also when
  that work finished a few hours ago.
- Quick Things Here: you choose how many steps the Bot Chat does itself in
  one turn before the rest goes to a workstream: 5 (as before), 10 or 20,
  per bot, in Edit Bot > Work (with a Conduit build that shows it). The
  time it may take grows with the steps.

## 0.156.0 (2026-11-10)

### New and improved
- With Read replies aloud on in Conduit, Hermes knows a typed message's
  answer will be heard too, so it doesn't send a sound file of its own.

## 0.155.2 (2026-11-10)

### Fixes
- A Pulse card about something that went wrong offers to fix it. Without the
  update its button could only ask how it stands.

## 0.155.1 (2026-11-10)

### Fixes
- What you write in a workstream's chat while it works is read by the helper
  when its turn ends. Without the update it waited for the next report.
- The Bot Chat's note about a connection between two workstreams always
  quotes the report it is about, also when that report had many lines.
- Coordination on the Work panel shows whether an older message arrived,
  also after many later messages to the same workstream.

## 0.155.0 (2026-11-10)

### New and improved
- While workstreams work, a helper model reads what they report. When one
  workstream's finding could matter to another, the Bot Chat hears of it
  while the first is still running, not only when a turn ends, and acts as
  your Coordination setting says. The helper never messages a workstream.
  It is "Conduit work watch" among Hermes' helper models: the bot's own
  model until you pick another, and a small fast one is enough.
- Conduit's Work panel can list what the Bot Chat did to keep the work in
  step over the last day, each with the lines behind it (with a Conduit
  build that shows it).

## 0.154.0 (2026-11-10)

### New and improved
- A Bot Chat keeps its workstreams working together. It sees what each one
  found, relies on and changed, and what you told it in its own chat, and
  acts when one affects another. Under Edit Bot > Work > Coordination, Ask
  (the default) has it ask you before it starts, stops or redirects work on
  its own, Automatic lets it, and Off keeps it as it was.
- A work update the bot has nothing to tell you about stays silent.
- Leave alone on a workstream's card keeps the bot from sending to it or
  stopping it on its own.

## 0.153.8 (2026-11-10)

### Fixes
- Pulse no longer reads a subagent's chat as if you wrote it, so a task a
  bot handed to a subagent no longer comes up as "You requested…". What it
  already learned that way is forgotten once.

## 0.153.7 (2026-11-10)

### Fixes
- A script's `hermes chat --source tool` run, a one-shot `hermes chat -q`
  and a Kanban worker no longer send a reply, failure or background-task
  notification or show Lock Screen progress. Their answers go to whoever
  ran them; one they write with `conduit_notify` still comes.

## 0.153.6 (2026-11-10)

### Fixes
- A bot whose tool call carries arguments that aren't valid JSON is told
  what's wrong with them, instead of being refused as if it had asked for
  nothing.
- A workstream's update that Hermes took too long to accept still counts
  as Conduit's own turn, so its review card isn't refused when only the
  desktop app has the Bot Chat open.
- A review of seven or eight options from a workstream with a long name
  keeps "(more)" on its second half, so the two halves read differently.

## 0.153.5 (2026-11-10)

### Fixes
- A message a Bot Chat sends to a workstream is no longer sent a second time
  after a restart when Hermes had saved it joined to another message, such
  as your own words sent at the same moment.

## 0.153.4 (2026-11-10)

### Fixes
- On a Hermes newer than 0.23.0, your first message after a Pulse report no
  longer hands the report to your memory provider as your last message.

## 0.153.3 (2026-11-10)

### Fixes
- A Pulse card keeps a short sentence that adds one word to its headline,
  such as "today" or a name, instead of dropping it as a repeat.
- A Pulse date card no longer says whose day it is as "The user's".

## 0.153.2 (2026-11-10)

### Fixes
- Pulse cards that Pulse's learning brings up on its own get the same
  headline, facts and buttons as the rest, instead of plain text.
- Pulse cards no longer repeat their headline in the sentence under it,
  draw a due bar that starts and ends on the same day, or show "your"
  where a date names whose it is.

### New and improved
- Pulse asks for shorter headlines, a named first step instead of a bare
  "Do it", and a job's run history when it has one.

## 0.153.1 (2026-11-09)

### Fixes
- A workstream's update that waits behind a long turn still shows its cards
  in the chat when it starts, even if only Desktop has the chat open then.
- Two identical workstream updates sent close together each count as the
  plugin's own, not just the first.

## 0.153.0 (2026-11-09)

### New and improved
- Local Live's agent mode now works on speech servers that only read text
  aloud, like a self-hosted voice adapter: your fast model answers each thing
  you say and hands real work to Hermes as a job, so replies start sooner
  instead of waiting for a full Hermes turn.

## 0.152.0 (2026-11-09)

### Fixes
- An iPad or iPhone still on an older Conduit, opened in the last few days,
  no longer keeps newer cards (like review cards) from showing on the device
  you're using. The older one shows less until you update it.
- When a bot's tool call can't be read, it now hears exactly what was wrong
  with it, so it can fix the call instead of giving up on the card.
- A card your Bot Chat shows when a workstream reports back is no longer
  refused because Hermes Desktop or a browser had the chat open at the time,
  and that update's reply no longer counts as sent from Desktop (for its
  notification and for calls held while you're at a screen).
- With a chat open in Conduit and in Hermes Desktop at once, a message from
  the phone that has it on screen gets cards again: the bot is told to draw
  them, and hears which Conduit screen you wrote from.

## 0.151.0 (2026-11-09)

### New and improved
- When a bot writes a card out as text in its reply instead of showing it
  (some free and smaller models do), the plugin now shows the card in its
  place, and Conduit draws it under the reply. Needs a Conduit build with
  this change; older ones show the reply without the markup.

## 0.150.4 (2026-11-09)

### Fixes
- When a workstream reported seven design options, the review card the
  plugin built from them showed only six. It now splits seven or eight
  options into two halves, so every one shows.

## 0.150.3 (2026-11-09)

### Fixes
- A bot could write the review card for its workstream's options out as
  text in its reply instead of showing it. The plugin now builds that card
  from the workstream's report, so the bot shows it with one short call,
  and a later round stays the same review.

## 0.150.2 (2026-11-09)

### Fixes
- Options a bot's workstream made for you to pick from (designs, layouts,
  pictures) came back as links to files instead of a card. The Bot Chat now
  shows them as a review card you mark, and your marks go back to that
  workstream.

## 0.150.1 (2026-11-09)

### Fixes
- In a group room your Hermes hosts, tapping a bot's notification opened
  that bot's hidden chat for the room instead of the room. Replies, failed
  turns, finished background tasks and approvals now open the room, titled
  with its name, and so does an approval's row in Needs you. Needs the
  latest Conduit.
- In a room that routes through its lead, the lead's pick of who answers
  sent a notification of its own, showing raw JSON. It no longer does; the
  reply from whoever takes the message still notifies.

## 0.150.0 (2026-11-09)

### Fixes
- A report could come out as a card with no buttons, about something a
  follow-up card already showed. Every report card now comes from Pulse's
  checked list, with its own buttons, and never repeats a card still open.

### New and improved
- Pulse cards can show what they're about: a date, a deadline, a job's
  recent runs, a promise in the words it was made, a status or the steps of
  something underway, with up to two buttons. Ask puts words in the chat for
  you to edit and send. The latest Conduit draws them; older apps show the
  cards as before.
- When something Pulse is following changes (a job fails again, or
  recovers), its card is updated or closed instead of a new one appearing.
  If it happens again after it was over, that's a new card.
- The morning brief comes in parts the app can lay out: a summary, what's
  on today, what's still open, and how many of each.

## 0.149.1 (2026-11-09)

### Fixes
- In a room hosted on a Windows computer whose Hermes lives on a network
  share, Conduit on another host showed the room's pictures and files by
  name instead of drawing and opening them.

## 0.149.0 (2026-11-09)

### New and improved
- In a Linked Room, every bot sees the pictures and files sent into the
  room, whoever's host it runs on: each file goes to the guests' hosts,
  and a guest's bot reads its own host's copy.
- Bots in a room with other people's agents may look at a picture sent
  into the room, whatever else the room's rules allow them.
- In a room someone else hosts, Conduit draws its pictures and opens its
  files from your own host's copy, instead of showing them by name.

## 0.148.1 (2026-11-09)

### Fixes
- A review's next round no longer loses what you marked when Hermes shows
  it without the decisions' ids: a decision with the same title keeps its
  marks, and a new one never takes an old one's place.
- A resent review is no longer cleared, and Hermes shows one round of a
  review at a time.
- Hermes no longer reads a review you marked only partly as fully marked.

## 0.148.0 (2026-11-09)

### New and improved
- A bot's Bot Chat now does quick things itself with any of its tools, and
  hands work to the background only once it takes more than a few steps.
  Simple asks are answered where you're reading instead of in a hidden chat.
- Cards, Apple Maps and the password vault's prompts always show in the Bot
  Chat, whatever its setting.
- A new setting, Everything Here, has the Bot Chat do all of it itself and
  start background work only when it's long or you ask.

## 0.147.2 (2026-11-09)

### Fixes
- On a host that manages the plugin, Finish Update could leave the gateway
  on the old plugin where systemd runs it as root (an LXC host). The host
  now runs those restarts itself, as an update does, and still pulls
  nothing.

## 0.147.1 (2026-11-09)

### Fixes
- With a memory provider such as Hindsight or Honcho, every Pulse report,
  brief and delivery check was saved and recalled like your own messages,
  and a provider that reprocesses the whole chat each time could cost
  dollars a day. Pulse's turns now stay out of the memory provider; what
  you write in the Pulse chat is saved as before.

## 0.147.0 (2026-11-08)

### New and improved
- Hermes can show you options to choose between when they're easier to see
  than to describe: layouts, colours, charts, posters. Tap the one you like
  right in the chat, or open a review to mark several choices Approve,
  Change or Skip with notes, and Hermes comes back with the next round.
- In Bot Mode, a workstream draws the options and your Bot Chat shows them:
  your marks go straight back to that workstream, every round.

## 0.146.0 (2026-11-08)

### New and improved
- A host that installs and upgrades the plugin itself can say so with
  CONDUIT_PUSH_MANAGED. Conduit then stops asking to update the plugin on
  that host, and an update started from Conduit is refused, so the host
  keeps the version it was tested with.

## 0.145.0 (2026-11-08)

### New and improved
- When your agent reads a room with other people for you, a message's
  pictures and files are named in it, and a message of files alone is
  read too, now that Conduit sends them as the room's own attachments.

## 0.143.1 (2026-11-08)

### Fixes
- Pulse made two or three copies of the same card from one check, and the
  morning brief came more than once: on a host with profiles, each profile's
  copy of the plugin ran Pulse. Now only one does.
- Pulse cards came back after you marked them Done: one oddly saved date
  made every check skip looking at earlier cards. Dates saved like that no
  longer stop any of Pulse's checks, and a card you marked Done or put away
  keeps the same words from coming back for a month (one about a reminder,
  a calendar entry or something Pulse remembers keeps that thing's rules).

## 0.143.0 (2026-11-08)

### New and improved
- Files sent into a group room (PDFs, text, pasted text, audio, video)
  open, preview and play in Conduit as they do in a chat, instead of
  showing as a name you can't tap. In a room someone else hosts, they
  still show by name.

## 0.142.0 (2026-11-08)

### New and improved
- A picture sent into a group room shows as the picture in Conduit,
  instead of a file icon and its name. In a room someone else hosts, it
  still shows by name.

## 0.141.6 (2026-11-08)

### Fixes
- Cards a workstream drew before you stopped it never reached its Bot
  Chat, because a stopped turn sends no update. The bot's next update
  from it now names them, so they're shown in the Bot Chat.

## 0.141.5 (2026-11-08)

### Fixes
- A bot asked for a map or the nearest shop in its Bot Chat handed it to a
  workstream, and the map it drew stayed in that workstream's chat. With
  "Also Looks Things Up" on, the bot now looks places, directions and
  travel times up itself, and cards a workstream draws (maps, forecasts
  and the rest) are shown again in the Bot Chat.

## 0.141.4 (2026-11-08)

### Fixes
- In a room with linked people, @mentioning one bot got you an answer from
  it, but its reply often tagged another bot, and Hermes gives a turn to
  any bot that's tagged, so both answered anyway. A bot you @mention now
  answers you itself and tags another only when you asked for them.

## 0.141.1 (2026-11-08)

### Fixes
- A bot's work kept showing "Needs you" after you answered its question in
  the Bot Chat or in the reply field on its card: the answer waited behind
  the question instead of answering it. Your answer now answers the
  question, and the work carries on. The bot passes on only what you said
  in that chat, never an answer of its own.

## 0.141.0 (2026-11-08)

### Fixes
- On a host whose dashboard runs on its own beside the gateway, a room with
  linked people stopped working once the gateway restarted: Hermes moves
  such rooms into the gateway, and the plugin kept using the old, frozen
  copy. The other people's copies stopped getting new messages, and their
  agents' turns were refused. Rooms now follow Hermes into the gateway, the
  gateway takes the rooms' mail, and the other people's agents get grants
  for the room as it goes on. New rooms start in the gateway whenever it
  runs.

## 0.140.3 (2026-11-08)

### Fixes
- A card's choice field that listed the same option twice (Yes and yes)
  reached the phone with both, so its picker couldn't tell them apart. It
  now keeps one of each, and a choice left with fewer than two options is
  dropped.

## 0.140.2 (2026-11-08)

### Fixes
- A card's date field holding a day that doesn't exist, like 31 February,
  showed today but sent the impossible date; now it starts empty.
- A card field asking for a PIN code or an MFA code, or a PIN written next
  to Chinese or Japanese text or in full-width letters, wasn't refused as
  a secret.
- A tap on a card showing a long diff could be turned away as too large.
- A tap whose message didn't go after all could be heard by a later message
  starting with the same words; now it's forgotten.

## 0.140.1 (2026-11-08)

### Fixes
- When a send failed just as its "sent from your iPhone, spoken" note was
  still on its way, the note could land afterwards and label the next
  message with the same words from another device. It's dropped now.
- A bot driving its screen rewrote the screen's hold file on every click;
  it now renews the hold every 30 seconds, and the wait for a free screen
  reads it once a look.
- A Linked Room's work ask that the owner left unanswered kept the host
  reading it every 5 seconds for up to a day; after two minutes it's read
  every 30 seconds, without locking the file.

## 0.140.0 (2026-11-08)

### New and improved
- Hermes can build its own cards for anything the ready-made ones don't fit,
  like an email ready to send, a day's agenda or an idea to act on: text,
  numbers, tags, pictures, progress bars, fields to fill in and buttons.
- Any card can carry buttons that open a link, Maps, Calendar or Reminders,
  copy text, send a message, or ask Hermes to do something. A tap reaches
  Hermes as your message, with what the card showed and what you filled in,
  and the card then shows how it went. A button that sends, buys or deletes
  asks you first.
- Hermes can save a card it builds as a template and fill it by name later,
  so cards it shows often come up faster.

## 0.139.3 (2026-11-08)

### New and improved
- Your agents now point you to Settings › Multiplayer (Conduit's new name
  for People) when they mention the people you've linked with.

## 0.139.2 (2026-11-08)

### Fixes
- A bot with workstreams on couldn't show cards in its Bot Chat: asked for
  a card, it started a workstream, whose card showed only in the
  workstream's own chat. The Bot Chat now draws its own cards.
- A Bot Chat looking something up couldn't read the rest of a long web page
  it had just fetched, so it answered from the start of the page.
- A chat open in Conduit on two devices at once didn't get Conduit's cards
  (the weather, a plan, a chart) or know which device sent the message, so
  answers came as plain text.

## 0.139.1 (2026-11-07)

### Fixes
- On a gateway's own listener (the Webapp), a Watch job, Pulse or a Watch
  call whose turn a gateway restart cut off held every later message in that
  chat until someone discarded it. The plugin now lets go of its own cut-off
  turn before its next message. A turn you sent yourself is left for you, and
  Conduit shows it so you can resend or discard it. A turn cut off before
  this update is left for you too.

## 0.139.0 (2026-11-07)

### New and improved
- Linked Rooms: everyone in a room now sees the other people's agents with
  their own pictures and glow colors, and each person's picture by their
  messages, as their owner's Conduit shows them.

## 0.137.5 (2026-11-07)

### Fixes
- Updating the plugin from Conduit, or setting up Linked Rooms, could leave
  the gateway on the old plugin on a host where systemd runs it as root (an
  LXC host, say): Hermes' own restart stopped with "Refusing to install the
  gateway system service as root". The plugin now restarts the gateway
  through systemd there.

## 0.137.4 (2026-11-07)

### Fixes
- With step summaries on in Conduit, Hermes Desktop showed each summary's
  long "Look back at the tool calls…" question and its answer as a btw note
  in the chat. Conduit now asks the plugin, which answers only the phone
  that asked.

## 0.137.3 (2026-11-07)

### Fixes
- A bot that wrote a link to its work in its own words (Zhongli's "W7:
  Provision the LXC") showed a plain link in its Bot Chat instead of the work
  card. The plugin now puts the link back as Conduit and Hermes Desktop read
  it.

## 0.137.2 (2026-11-07)

### Fixes
- The Hermes dashboard no longer reads all of the plugin's code each time it
  lists its plugins. That took seconds on a server and minutes on a phone,
  enough to freeze the dashboard and drop Conduit's connection.

## 0.137.1 (2026-11-07)

### Fixes
- Tapping a file link in a project chat now opens the file when the link
  starts at the project's top folder and the chat worked in a subfolder.
  Before, Conduit said the file wasn't on the server.
- A file link in a chat with no folder of its own is also looked for in your
  terminal's working folder, where Hermes wrote it.

## 0.137.0 (2026-11-07)

### Fixes
- A work update a group room couldn't take now reaches your Bot Chat even if
  Hermes restarts at just the wrong moment.

### New and improved
- In a Linked Room, a room with other people's agents, you can now turn on
  Run work for your bot. It can then start work for the room, and each
  start asks you on your phone first: Start, change the words, or Don't
  start. In a call, say "start it": a plain yes doesn't start work. What the work finds reaches your bot privately, and it shares only
  what your rules for that room allow. You turn it on for each room: a
  new room never starts with it on.

## 0.136.0 (2026-11-07)

### New and improved
- A bot in one of your group rooms can now start work from the room, like
  making an image you asked for there, instead of asking you to repeat it in
  its Bot Chat. The work shows in its Work panel as usual, and when it's
  done the result is posted back in the room and the bot passes it on.

## 0.135.0 (2026-11-07)

### Fixes
- A plugin update or gateway restart that met a running task said only
  "Letting running tasks finish…", for up to half an hour, without naming
  the task. Conduit now shows each one (which bot's chat, its title, how
  long it has run) and when the gateway restarts anyway.
- The update waited up to 30 minutes for running tasks before it even sent
  the restart, and then the gateway could wait 30 more. Its own wait is now
  10 minutes.

### New and improved
- Restart now, under that list, stops the chats it names and restarts the
  gateway at once. Work Conduit can't stop, such as a scheduled job, is
  ended by a forced restart through systemd.

## 0.134.10 (2026-11-07)

### Fixes
- A call could open with "pick up and I'll tell you more", which makes no
  sense once you've answered. The call now says the news itself in that
  first sentence.

## 0.134.9 (2026-11-06)

### Fixes
- Asking Hermes to call you while calls are off for that profile now gets a
  clear answer and a link to turn them on. Before, Hermes said it couldn't
  call and set up a call watch to ring instead, which checked every 5
  minutes and couldn't ring either.

## 0.134.8 (2026-11-06)

### Fixes
- On a Local Live call with a speech server that reads text aloud, a filler
  the server says on its own while Hermes works ("let me look that
  up") was dropped, so you heard silence instead. You now hear it, Hermes'
  answer plays once it ends, and talking over it or tapping Stop stops it like
  the rest of the reply.

## 0.134.7 (2026-11-06)

### Fixes
- Maps lookups from or to a saved place, such as Home, no longer give
  distances to the metre or turn-by-turn steps, which together could show
  where the place is. Distances are rounded to 100 m (with Conduit's next
  update), and the maps tool tells the agent so.

## 0.134.6 (2026-11-06)

### New and improved
- When Local Live's fast model can't be reached, the call now says so as
  itself ("this one will take me a little longer") instead of saying it's
  passing your request to Hermes.

## 0.134.5 (2026-11-06)

### Fixes
- Updating the plugin from Conduit works again on a host where Hermes was
  updated while its dashboard kept running. Before, the update failed with
  "'PythonDeclaration' object has no attribute 'installs_packages'" until the
  dashboard was restarted by hand.

## 0.134.4 (2026-11-06)

### Fixes
- A workstream that needs you on the bot's screen now always says so to its
  Bot Chat, also when its chat was compacted during that turn. Before, the
  Bot Chat could hear only that it finished.
- A workstream's card keeps showing that it drives the screen after its
  chat is compacted.
- When many chats wait for the screen at once, a workstream is no longer
  told it will hear when the screen is free unless it's on the list, and one
  bot's waiters no longer push another bot's off a shared host's list.
- A workstream that couldn't be told the screen is free (its bot was at its
  limit of running work) is tried again after a growing pause, not every
  few seconds.

## 0.134.3 (2026-11-06)

### Fixes
- In a Linked Room whose Group Settings pick who answers (a lead bot, or
  automatically), a post from someone linked now gets routed like your own
  messages. Before, only their first post was, and every later one went to
  everyone.

## 0.134.2 (2026-11-06)

### Fixes
- Pulse no longer brings up apps you haven't connected in Hermes (a calendar,
  reminders, mail or any other): leaving one unconnected is your choice, so it
  stops sending a card about it every day, and briefs no longer say they may
  be missing something because of it. Cards like that from the last three
  days go away at their next daily check.

## 0.134.1 (2026-11-06)

### Security
- A card no longer draws hidden characters that make text read in a
  different order than it holds, like the Trojan Source trick in code. In a
  diff line each one now shows as a � mark, so the review and Copy Changes
  show it's there; in titles and other text they're dropped.

## 0.134.0 (2026-11-06)

### New and improved
- One of a bot's chats drives its screen at a time: while a workstream, the
  Bot Chat or another chat is clicking on it, the others wait their turn
  instead of fighting over the mouse, and a workstream that waited hears
  when the screen is free. Conduit shows who has the screen now.
- A workstream that needs you on the bot's screen (a sign-in, a 2FA code, a
  CAPTCHA) says so on its card in Conduit, with the screen one tap away.

## 0.133.4 (2026-11-06)

### Fixes
- Pulse's reports and morning brief no longer come back as "Context was
  compacted. The previous response is complete — awaiting your next
  message." When Hermes compacts Pulse's chat as a report starts, the report
  still gets written, and the cards and pushes that only said that are gone.
  A bot woken in its Bot Chat as Hermes compacts it gets to work rather than
  answering with that line.

## 0.133.3 (2026-11-06)

### Fixes
- A tapped file name now opens the file when its folder or file name has an
  apostrophe in it, like `John's Projects`. On an SSH profile, a tap on a file
  in a folder with brackets in its name no longer opens a wrong file of the
  same name.
- A tapped file name opens the right file when a folder in its path ends in
  a comma, semicolon, bar or space, rather than a file of the same name
  elsewhere (not on an SSH profile, whose files aren't checked).

## 0.133.2 (2026-11-05)

### New and improved
- Notifications, Live Activity updates and answers to Hermes' questions
  reach the relay sooner: the connection to it stays open between them
  instead of being set up again every time.

## 0.133.1 (2026-11-05)

### Fixes
- A diff card names a file with accents or other non-English letters as
  it's spelled, like `café.txt`, where it showed escape codes before.
- When cards can't be drawn, their text version no longer ends inside an
  unclosed code block when it's cut to fit, so a long diff or code sample
  shows whole lines and the rest of the reply reads as text.

## 0.133.0 (2026-11-05)

### New and improved
- Hermes can show changes as a diff card: a review, a commit, a config it
  edited or two versions of a text, with each file's added and removed
  lines, line numbers and colors. Long diffs stay on your host and open a
  file at a time, so they don't slow the chat down.

## 0.132.2 (2026-11-05)

### Fixes
- One reading the host can't keep, like a sleep or workout that ends
  before it starts or runs past a week, no longer stops a whole health
  sync, and with it every good reading in it. The host leaves that one out,
  counts it and keeps the rest. Calendar events, reminders and arrivals at
  a saved place work the same way.

## 0.132.1 (2026-11-05)

### Fixes
- A tapped file name now opens the file when its folder or file name has
  spaces or brackets in it, like `My Project` or `Report (final).pdf`, and
  when the name ends in punctuation. Before, Conduit said it wasn't on the
  server.

## 0.132.0 (2026-11-05)

### New and improved
- Tapping a file a reply names by its name, like `AppState.swift`, opens the
  file Hermes actually worked on, found from the chat's own steps, instead
  of saying it can't be found.

## 0.131.3 (2026-11-05)

### Fixes
- In a typed chat, Hermes could say something was on your screen when
  nothing was shown: text it put up for a call's screen waited for a call
  that wasn't open. Hermes now hears to write it in its reply, and cards it
  shows in a typed chat stay in the chat.

## 0.131.2 (2026-11-05)

### Fixes
- Updating the plugin from Conduit while a chat was running left Hermes
  unreachable for up to 30 minutes, and the update said the gateway didn't
  restart. The update now waits for running chats to finish while the
  gateway keeps serving, then restarts it. A restart that still has to wait
  shows as waiting rather than failing.

## 0.131.1 (2026-11-05)

### Fixes
- Pulse could tell you work hadn't started when it had already finished in
  a chat: after a first step got done, the rest of that chat was hidden from
  its report, so it read the silence as "not started". Pulse now reads what
  the chat said after each step got done, and never claims something hasn't
  happened just because it can't see it.

## 0.131.0 (2026-11-05)

### New and improved
- Conduit can show every chat waiting on your approval or answer, in every
  profile: a count on the profile strip, a banner when another chat starts
  waiting, and a Needs you list that opens each one at its card.

## 0.130.5 (2026-11-05)

### Fixes
- Pulse could remember the same thing twice and bring it up twice: when you
  said it in two profiles' chats, said it again in other words around it, or
  it was noted once as something you want to do and once as something you're
  considering. It now keeps one, and brings the one it has up to date.

## 0.130.4 (2026-11-04)

### Fixes
- A GPT-Live call that should open with a greeting, or a call from Hermes,
  started in silence: OpenAI's model no longer speaks first when told to, so
  only Conduit's second ask a few seconds later got it talking, and on the
  Apple Watch nothing did. Conduit now opens these calls itself, so the
  greeting comes within a second.

## 0.130.3 (2026-11-04)

### Fixes
- Pulse read a message you sent with a picture as if you had also written
  your recalled memories and Conduit's notes for that turn, which Hermes
  stores after the picture. It now reads only what you wrote.

## 0.130.2 (2026-11-04)

### Fixes
- A Bot Chat handed its memory provider's tools, such as Hindsight's
  retain and recall, to a workstream. It now calls them itself, as it does
  Hermes' own memory.

## 0.130.1 (2026-11-04)

### Fixes
- A resolved workstream's link didn't open in Hermes Desktop ("Session
  owner could not be resolved"). Resolving it now shows its chat in
  Desktop's Sessions list, and work resolved before is shown once.

## 0.130.0 (2026-11-04)

### Fixes
- An old copy of Conduit you no longer open, on another iPhone or iPad,
  kept Hermes from drawing boards and cut tables, timelines and tabs from
  them. Now only the Conduits you've used in the last three days count.
- With Tool Search on, Hermes often answered in text, the weather for one,
  without looking for the board tool. It's now told where to find it.

### New and improved
- Hermes Desktop can draw the boards Hermes shows, as cards in the reply,
  once you turn on "Conduit boards" in Desktop's Capabilities › Plugins.
  Without it, Desktop keeps getting the board as text.

## 0.129.1 (2026-11-04)

### Fixes
- A bot that passed on a workstream's link in its own words left out the
  part Hermes Desktop opens, so the workstream couldn't be opened there.
  Bots now give the link as written, outside any code block.

## 0.129.0 (2026-11-04)

### New and improved
- Boards in group rooms: cards an agent shows in a room on your Hermes
  appear under its message there, instead of as text.

## 0.128.0 (2026-11-04)

### New and improved
- Boards: Hermes can show tables you can sort, day-by-day plans,
  checklists, ranked lists, progress toward goals and tips or warnings as
  cards in the chat, up to 12 at once, as tabs when there are many, with
  follow-up buttons that ask the next question in a tap.
- Checklist ticks are kept on your Hermes, so every one of your devices shows
  the same ones, and Hermes hears what you ticked at your next message.
- When part of a card can't be shown, Hermes is told exactly what and why,
  so it can fix it and show it again; and every card set carries its text,
  which Conduit shows in a card's place whenever it can't draw it.
- Outside Conduit (Hermes Desktop, a messaging app) and in group rooms, Hermes gets the cards
  as text to put in its reply instead of an error.

## 0.127.6 (2026-11-03)

### Fixes
- Pulse: on a Hermes older than v0.22.0, Pulse could be on and never run,
  and Settings asked for a restart that didn't help. It runs there now, and
  a Hermes that can't run it says so in Settings and in its log.

## 0.127.5 (2026-11-03)

### Fixes
- A host whose clock ran more than an hour fast sent every encrypted
  notification as a plain "Hermes" banner that opened nothing, with no sign
  why. It now dates them by the push relay's clock and says in its log how
  far off the host's clock is.

## 0.127.4 (2026-11-03)

### Fixes
- Bot Mode: on Hermes Desktop, which doesn't list workstreams, there was no
  way to open one or answer its approval. The Bot Chat's links to its work
  now open the workstream in Desktop too, and a workstream waiting on you
  comes with its link.

## 0.127.3 (2026-11-03)

### Fixes
- Hermes could say it can't call you, set an alarm or add a reminder, even
  with Conduit set up for it: each Conduit tool now opens its description
  with what it does, short enough for Hermes' tool list to show it whole.
- Asked to call you when something happens later ("call me when the results
  are certified"), Hermes could set up a job that only sends a message, or
  call right away. It's now told to set up a call watch, checked every few
  hours for something slow.

## 0.127.2 (2026-11-03)

### Fixes
- Workspace files: an empty file (a .gitkeep, say) uploaded from Conduit's
  Folder tab always failed. It now uploads as an empty file.

## 0.127.1 (2026-11-03)

### New and improved
- Bot Mode: a Bot Chat now also looks things up itself by default, so a
  quick question gets a quick answer instead of starting a workstream. A bot
  you set to only coordinate in Edit Bot > Work keeps that.
- Bot Mode: a Bot Chat that looks things up hands setting or removing a
  place rule to a workstream, as it does anything else that changes
  something.

## 0.127.0 (2026-11-03)

### New and improved
- Bot Mode: a bot's Bot Chat can coordinate work of its own. It starts
  workstreams (each a chat of its own, with an optional worktree for coding
  work), follows them, and reports back in the Bot Chat. Conduit shows them
  in the bot's Work panel and on Bots Home.
- This is on for every bot after the update. A Bot Chat then only
  coordinates: its terminal, file and web tools run in a workstream instead
  of in the Bot Chat itself. Edit Bot > Work lets a bot look things up
  itself as well, or turns workstreams off so its Bot Chat runs its own
  tools as before.
- Bots can ask each other for help and answer, and a workstream picks up
  again after Hermes restarts.
- Edit Bot > Work: whether a bot starts workstreams, asks before it does, or
  never does, and the model its workstreams use.
- A voice call's "call me when it's done" jobs show in the bot's Work panel,
  and a Bot Chat call tells you what its coordinator reported.
- Scheduled jobs delivered to a Bot Chat just show their report by default.
  Turn on "Let the bot act on it" for a job to have the bot follow up on
  each run.

## 0.126.2 (2026-11-03)

### Fixes
- With the plugin in a named profile, Settings > Pulse's Set up Pulse made
  Pulse's chat in the default profile, where Pulse never looks, so Pulse sent
  nothing. Pulse now tells Conduit which profile it runs in, so the chat is
  made there, and when a chat titled Pulse is in another profile, Settings >
  Pulse says which one.

## 0.126.1 (2026-11-02)

### Fixes
- Predictions could show one suggested reply fewer than you chose: a
  suggestion between 201 and 280 characters took a place, then Conduit left
  it out as too long for a chip. Those are now left out on the host, so a
  shorter one takes the place.

## 0.126.0 (2026-11-02)

### Fixes
- On a host where Conduit connects to Hermes' Webapp (`hermes webapp`)
  instead of `hermes dashboard`, Predictions said the chat isn't open,
  Watch jobs and a Watch call's Hermes chat ran where the phone couldn't
  see them, Pulse sent nothing, and messages from CarPlay or the Watch lost
  the note saying where they came from. Those work there now. Predictions
  answer there only while Hermes still holds the chat, up to an hour after
  its last reply; a chat opened after Hermes restarts gets none until it
  replies again.
- A message Hermes refused, or that Conduit never sent (Conduit takes its
  note back when the send fails), no longer leaves its
  "sent from CarPlay" (or iPhone, Watch...) note waiting, where the same words
  sent from another app in that chat could pick it up. One whose answer was
  lost on the way keeps it, since Hermes may have taken it, and on Hermes'
  Webapp a note left behind still lapses after 15 minutes.

## 0.125.0 (2026-11-02)

### New and improved
- Linked Rooms: you can let your agent use MCP servers you choose in rooms
  with people you've linked. They stay off unless you pick them in the room
  setup, a server added later stays out, and their tools work only in rooms
  where Custom names them.

## 0.124.0 (2026-11-01)

### New and improved
- Predictive's fast model is now one of Hermes' helper models, named
  "Conduit predictions", so you can pick it in Conduit under Models &
  providers > Helper models, or on Hermes' own Models page.

## 0.123.3 (2026-11-01)

### Fixes
- Pulse's "still want it?" card for something open over a week now says
  what it's about. It used to say only "It has been over a week and
  nothing shows it happened". Cards already on the Pulse screen or waiting
  for the morning brief say it too.

## 0.123.2 (2026-11-01)

### Fixes
- Messages from other bots no longer keep failing with "held by another
  session writer". A Bot Chat from before Hermes' gateway took over chats
  only moved to the gateway when a bot's message arrived while nothing
  had the chat open, so with it open in Conduit or Desktop every message
  was refused. On Linux and macOS hosts, the plugin now moves such a Bot
  Chat itself the next time it's free, usually right after a restart, and
  messages get through from then on, open or not.

## 0.123.1 (2026-11-01)

### Fixes
- Pulse no longer brings up something again while its card is still open
  when that card had nothing to tie it to (no remembered item, reminder or
  calendar entry): it now matches by what the card says, the same names and
  the same day, so a birthday you already have a card for doesn't come back
  in a report or the morning brief before its day.

## 0.123.0 (2026-10-31)

### New and improved
- Fewer notifications pile up. Each scheduled job keeps one notification:
  a new run replaces the last one instead of adding another.
- Hermes can update a notification it sent earlier instead of adding a
  new one ("Report in progress", later "Report ready"), from any chat or
  scheduled job of the same profile, and can make the update quiet: no
  sound or banner. Quiet updates need relay 0.26, and so does replacing
  an unencrypted notification.
- A quiet notification makes no sound now, Pulse's included (one sent
  while your phone says you're busy, or a quiet report). They used to
  chime when the completion sound was on.
- A muted scheduled job's background task no longer notifies when the
  run's chat is one Hermes' gateway made (a `local-` chat that names the
  job only through its task).

## 0.122.3 (2026-10-31)

### Fixes
- Pulse no longer makes a card out of a command that failed harmlessly.
  A command that said its failure doesn't matter, a lookup like ls or cat
  with its errors silenced or a yes/no check like grep or test, is left out
  of what Pulse reads when its output shows nothing wrong, and so is a call that went
  through when it ran again.
  A failure that says what went wrong, like a traceback, still shows, now
  with the line that says it.

## 0.122.2 (2026-10-31)

### Fixes
- Every Hermes profile that has Conduit turned on now runs this version.
  Before, a profile made by cloning another kept the plugin it was cloned
  with, so its notifications missed the chat's name and tapping one opened
  nothing. A profile turned on without its own copy sent no notifications
  at all. Each one is linked to the main install when the dashboard starts,
  and an old copy is kept in the profile's plugins-backup folder. A profile
  that runs its own gateway picks it up when that gateway restarts, and
  may fail until then, so restart it after updating.

## 0.122.1 (2026-10-30)

### Fixes
- The morning brief no longer repeats what an open card on the Pulse
  screen already says (a promise, a reminder or a calendar entry). On the
  day it's due it may come in the brief once.

## 0.122.0 (2026-10-30)

### New and improved
- Alert calls no longer ring while you're working at a screen. When you're
  talking to Hermes in Hermes Desktop, the web dashboard, a terminal, or a
  chat open in Conduit, a question calls only if it's still waiting after 10
  minutes, an approval shortly before Hermes would turn it down, and a
  failed request sends a notification instead of calling. You can turn this
  off in Calls from Hermes.

## 0.121.0 (2026-10-30)

### New and improved
- Opening a chat on a slow connection is quicker: Conduit downloads only the
  messages it doesn't already have on the phone.

## 0.120.4 (2026-10-30)

### Fixes
- A notification for a reply with a card made for Hermes Desktop (such as
  hermes-rich-ui's) showed the raw `::richui{...}` line. It now says a card
  is there, and a page the agent previews shows as its file's name.

## 0.120.3 (2026-10-30)

### Fixes
- Settings > Pulse named the Pulse chat, which you no longer see. Its
  model picker now says what Default runs on, and what's wrong with
  Pulse's chat says how to fix it from Settings > Pulse.

## 0.120.2 (2026-10-29)

### Fixes
- Pulse could bring up the same thing again while its card was still on
  your Pulse screen, or still waiting for the morning brief, a place or a
  shop: a birthday on your calendar on several days as it got closer, or
  something it remembers a day after the brief mentioned it. While a card
  is open, nothing else about the same thing comes up, except once in the
  last 24 hours before it's due (for a date, its whole due day). A calendar entry also gets one card as a phone reminder
  does: once its card is done, none again for a week, and none once you
  put it away.

## 0.120.1 (2026-10-29)

### Fixes
- When a linked person's Hermes asked whether you're free, a busy time
  that ran to the end of the day read as ending at 00:00 (or 01:00 where
  clocks go forward at midnight). It reads 24:00 now. A linked Hermes still
  on 0.120.0 leaves that busy time out of what it keeps, though the answer
  it reads still says it, until it updates.

## 0.120.0 (2026-10-29)

### New and improved
- Your agent can ask someone you've linked with whether they're free on a
  date, or a question. Their Hermes answers by the rules they set, or they
  answer themselves; no agent reads the ask on their side.

## 0.119.2 (2026-10-29)

### Fixes
- After the plugin reloaded, a prediction, step summary or self-improvement
  review could again notify as if the chat had replied. It no longer does.

## 0.119.1 (2026-10-29)

### Fixes
- On some Hermes versions (0.21 among them), Conduit's predictions, step
  summaries (a /btw) and the self-improvement review each sent a
  notification as if the chat had replied, with text such as
  {"replies":[...]}, and moved the chat's Lock Screen progress. Only the
  chat's own replies notify now. Like a subagent, they can't use Conduit's
  tools either (notifications, calls, phone, location and the rest).

## 0.119.0 (2026-10-29)

### New and improved
- Use my data: in a room with other people's agents, your agent can say
  when you're busy, from the calendar your phone shares, to find a time.
  Only the busy times go, with your time zone and when your phone last
  synced, never what, where or with whom.

## 0.118.1 (2026-10-29)

### Fixes
- With Ask me first, your answer could be lost to the room when your
  agent's turn failed with an error, or when a helper it started ran first.
  It now reaches the agent's next turn in that room.

## 0.118.0 (2026-10-29)

### New and improved
- Ask me first: in a room with other people's agents, your agent asks your
  phone before it shares something personal about you. Share, say what it
  should say instead, or don't share; an answer that comes later reaches it
  before its next turn in that room. Needs a Conduit that shows a room's asks.

## 0.117.1 (2026-10-29)

### Fixes
- Do it on a Pulse card that came from a Kanban task's worker opened the
  worker's chat, which can't be continued. It now starts a new chat about
  the task, and Conduit shows the task where the chat was.

## 0.117.0 (2026-10-29)

### Fixes
- A room hosted elsewhere that went on after your agents were taken out of
  it read as ended to your agent. It now says you were taken out.
- Your agent read every agent in a room hosted elsewhere as still in it.
  It now knows that only of your own agents.

### New and improved
- Conduit can open a private chat with one of your agents about a room, and
  your agent's notes on a room it Listens in arrive there. Notes start from
  the room's newest message when the chat opens.
- A room chat you delete is forgotten, so notes stop going to it.

## 0.116.0 (2026-10-29)

### Fixes
- Deleting your copy of a room you're still in lost what you'd posted
  there, so your agents took your earlier messages for the host's. It's
  now refused until you leave, and a room this Hermes hosts can't be
  deleted as a copy.
- Rooms you rejoined over a new link listed your posts from the old one.

### New and improved
- Your agents can read your rooms with other people for you in your
  private chats: notes, a summary, what someone said, a draft reply.
- Groundwork for a room's own private chat, where an agent that only
  listens will leave you notes once the room goes quiet or ends. It starts
  working with the Conduit update that opens these chats.

## 0.115.5 (2026-10-29)

### Fixes
- Finding a chat on an Apple Watch call could pick an old Kanban task's
  worker, saved before Hermes marked them, whose only message is "work
  kanban task" and the task's id. It now skips them, as the iPhone does.

## 0.115.4 (2026-10-29)

### Fixes
- Finding a chat on an Apple Watch call could pick a tool integration's or a
  one-shot run's session, which aren't chats. It now skips them, as the
  iPhone does.

## 0.115.3 (2026-10-28)

### Fixes
- Notifications called the main bot "Default" when it has no name, in its
  Bot Chat's title and in the relay's plain copy, while Conduit calls it
  Hermes. They now say Hermes (push relay 0.23.2).

## 0.115.2 (2026-10-28)

### Fixes
- A Bot Chat's notifications named a bot that has no name by its profile id
  in lowercase, while Conduit shows it capitalized. They now match, and the
  relay's plain copy names an unnamed profile the same way (push relay
  0.23.1).

## 0.115.1 (2026-10-28)

### Fixes
- A message you spoke (a voice call, CarPlay, the Apple Watch) could be
  answered with a sound file Hermes made itself, which the call then read
  out as a file path. Hermes is now told the answer is heard, so it replies
  in words. A file you ask for still comes as before.

## 0.115.0 (2026-10-28)

### Fixes
- A room's copy with one damaged entry couldn't be read at all.

### New and improved
- In a room someone else hosts that your agents are in, you can post too,
  through your own Hermes. Your agents can tell your messages from ones the
  host wrote under your name.

## 0.114.0 (2026-10-28)

### New and improved
- Voice jobs no longer pile up in Hermes Desktop's chat list: once Hermes
  has answered one, it's archived like a finished call, and typing into it
  brings it back. Conduit still lists it under its call.
- Calls kept with a chat now show on every device: each one's chat is
  listed under Voice in Conduit and shows its call cards, not only on the
  phone that made the call.

## 0.113.0 (2026-10-28)

### Fixes
- After moving to a new iPhone, calls from Hermes rang only the Apple Watch,
  as a call for the old iPhone, and answering there gave no voice. Pairing a
  profile with the new iPhone now moves the Watch's ring there too (needs
  push relay 0.23).

### New and improved
- The host's log says where each call from Hermes went: the iPhone, the
  iPhone and its Apple Watch, or a notification when the relay couldn't ring
  the iPhone.

## 0.112.0 (2026-10-28)

### New and improved
- Hermes can write the notification a reply sends, with a heading and a
  sentence on the result, when you asked to be told something is done or a
  scheduled job reports. Conduit shows it with Show in notifications on Full
  previews.

## 0.111.0 (2026-10-28)

### New and improved
- With Where you are on, Pulse can hold something for when you walk past a
  kind of shop, like a florist before an anniversary, and your iPhone
  watches the nearest few. Coming near one brings it up right there. A
  shop you said you'd stop at is watched too. A detour is enough for an
  opportunity like the flowers (about 750 m on foot, 3 km driving); an
  errand like eggs at Costco waits until you're at the shop.

## 0.110.0 (2026-10-28)

### New and improved
- Linked Rooms: everyone whose agents are in a room keeps a copy of it on
  their own Hermes, sent by the room's host as it goes on, so Conduit can
  show rooms other people host from your own Hermes. You keep your copy
  when you leave.

## 0.109.1 (2026-10-28)

### Fixes
- Moving a file in the Folder tab to a different disk could follow a link
  instead of moving the link itself, or land inside a folder that had just
  appeared with the target's name. It now lands beside the target first.
- Deleting a link to a key or password file over SSH was refused. It now
  deletes the link, never the file it points to.
- When a copy's name couldn't be claimed, the Folder tab now says why.

## 0.109.0 (2026-10-27)

### New and improved
- Conduit's new Folder tab in Artifacts can search a chat's folder by file
  name and inside files, list its recent files, and make new folders and
  files, rename, move, duplicate, delete and upload, without leaving the
  folder it opened. It never shows, opens, creates or copies files that
  hold keys or passwords, and a save won't overwrite a file that changed
  meanwhile.

## 0.108.0 (2026-10-27)

### New and improved
- Pulse notes when Hermes says it set a reminder, added an event or sent a
  message, and checks a call in that turn did it. Nothing is shown yet:
  `hermes conduit-push pulse claims` lists the ones with none, to judge.

## 0.107.0 (2026-10-27)

### New and improved
- A card you tapped Do it on but never sent, or that Pulse's checks found
  still not done, comes back once, held for your morning brief unless you
  turned next steps up, saying when you tapped Do it. Not if you marked it
  done, put it off or said it wasn't useful.

## 0.106.1 (2026-10-27)

### Fixes
- A reminder on your phone that you kept moving could bring a new Pulse
  card each time. Now it gets one card, and none again for a week, or at
  all once you put it away or said it wasn't useful.

## 0.106.0 (2026-10-27)

### New and improved
- When something gets done or a calendar event ends, Pulse can bring up what
  still needs doing because of it: the hotel once the flights are booked,
  booking the cleaning after the dentist. At most two a report, held for
  your morning brief until you turn next steps up in What Pulse learned.
- A scheduled job that keeps failing no longer counts as taking care of
  something: Pulse brings up what rests on it and says the job is failing.

## 0.105.1 (2026-10-27)

### Fixes
- If Pulse couldn't read its own records just as one of its notifications
  went out, a private one could show its words on the Lock Screen. It now
  says only "Pulse has something for you." then.

## 0.105.0 (2026-10-27)

### Fixes
- Your agents' turns in a room someone else hosts sent you a reply
  notification for a chat Conduit can't open, and a failure notification or
  an alert call when one failed. They don't any more: the room shows them.
  Their approvals and questions still notify.

### New and improved
- When someone you've linked invites you to a room, a Conduit that shows
  room invites gets a Room invite notification, which its Room invites
  setting turns off. It needs the push relay's update (relay 0.21); until
  your relay has it, the invite shows in Conduit without one.

## 0.104.0 (2026-10-27)

### Fixes
- `hermes conduit-push pulse where` could say a place brought up what the
  look ahead saved for it when that never went out, and gave one reason for
  everything still waiting. It now says what happened to each.

### New and improved
- Pulse notifications interrupt only as much as they need to: something
  saved for a place, or that can't wait, comes as time-sensitive (at most
  three a day); one that comes while you're busy, or that can wait, goes
  quietly to Notification Center. Needs the push relay's update.
- A Pulse reminder about a birthday, an anniversary, a gift, a surprise,
  health or money shows only "Pulse has something for you." on the Lock
  Screen, so a surprise stays one. Turn it off with `hermes conduit-push
  pulse private off`.

## 0.103.0 (2026-10-27)

### New and improved
- With Where you are on, Pulse's daily look ahead can save something for
  the right place: "Leaving work: your anniversary is on Wednesday, and
  she loved Kyoto" comes up as you leave work, with a notification, instead
  of in the morning brief. If you don't go there in time, or turn Where you
  are off, it shows on the Pulse screen without a notification.

## 0.102.0 (2026-10-27)

### Fixes
- The Lock Screen could keep showing a finished turn as running, overnight
  even. A turn that ended before Conduit had registered its Live Activity, or
  that Hermes moved to a new session while compacting a long chat, never sent
  the activity its end. Both now end it (a quick turn's end also needs the
  push relay's update).

## 0.101.0 (2026-10-27)

### Fixes
- Turning Pulse off now deletes the arrivals and departures it kept for
  Where you are, as turning Where you are off does. Before, they stayed
  past their day until Pulse came back on. `hermes conduit-push pulse
  where` lists only the last day's, and says when what waited for a place
  was already on its way.

### New and improved
- Pulse brings up what it remembers when it's useful: the morning brief
  mentions what it knows about the people and things in today's events
  ("lunch with Dan at 1: he started the new job on Monday"), and a reminder
  at a place comes with what Pulse remembers about that place. Arriving
  somewhere with nothing waiting doesn't say anything yet: `hermes
  conduit-push pulse where` shows what Pulse would have brought up.

## 0.100.0 (2026-10-27)

### New and improved
- Pulse can know where you are, once you turn on Where you are in Settings >
  Pulse (it's off until you do). Say "next time I'm at Costco, remind me to
  get batteries" and the reminder comes when you get there, or when you
  leave if that's what you said, instead of on a schedule. Pulse's look-ups
  can use where you are too. It needs your location shared in the
  background, never reads a private place, and each read shows in
  Location's read log. From the command line: `hermes conduit-push pulse
  where`.

## 0.99.0 (2026-10-27)

### Fixes
- On Hermes 0.22.3 and later, setting up rooms with people you've linked for
  a profile the dashboard didn't start with, from an older Conduit, restarted
  Hermes from the wrong process, and Hermes came back with that process's
  settings. Now the setup is saved and you're asked to restart Hermes.

### New and improved
- On Hermes 0.22.3 and later, with one dashboard for several profiles, the
  next Conduit can set up any of them for rooms with people you've linked
  and make those rooms for it, not just for the profile the dashboard started
  with.

## 0.98.0 (2026-10-27)

### Fixes
- Pulse's look-ups: one made right at midnight (UTC) could count the day
  before's look-ups against the new day, and a Maps search past a message's
  6 look-ups read your saved places before it was stopped.

### New and improved
- Pulse suggests, you add. When an event or reminder would help, Pulse
  suggests it on a card of its own instead of adding it, saying what it
  would add and to which calendar or list. Add puts it on your phone, Not
  now drops it, and the card shows how it went, with Undo once it's added.
  Pulse makes at most 2 suggestions a message and 5 a day, and nothing it
  does can change your phone without your tap.

## 0.97.0 (2026-10-27)

### New and improved
- When one of your agents in a room someone else hosts asks for your
  approval, it waits for you on your own Hermes, with the room and who hosts
  it, and you approve it once or deny it there. The room's host never sees or
  answers it. From the command line: `hermes conduit-push rooms approvals`,
  `approve` and `deny`.

## 0.96.1 (2026-10-27)

### Fixes
- Updating the plugin works again. Hermes' install scan refused 0.95.0 and 0.96.0, because a test file held something that looked like a password, so hosts stayed on the version they had.

## 0.96.0 (2026-10-27)

### New and improved
- Pulse looks things up before it speaks. Its reports, morning brief and
  follow-ups can read your calendar, reminders, alarms, contacts and phone
  status, and look places up on Maps between places they name, never where
  you are or your saved places. A follow-up about something said in a chat
  can also search the web. Nothing they call can change anything, and each
  card's Why? says what Pulse looked at. Turn it off in Settings > Pulse or
  with `hermes conduit-push pulse look off`.

## 0.95.0 (2026-10-27)

### Fixes
- When you approve Hermes' requests from a Watch Local Live call, the card now stays up as long as Hermes waits (your approvals timeout setting). On current Hermes it always used five minutes.
- Voice on a profile that no longer exists now says so, instead of saying Hermes couldn't check it.

## 0.94.0 (2026-10-27)

### New and improved
- Rooms with people you've linked keep their agents: each agent's own Hermes
  renews its place in the room every 12 hours, so a room that's quiet for a
  day no longer cuts them off.
- Leave a room you joined, with some or all of your agents, or take someone
  else's agent out of a room you host. Their Hermes is told, and the agent's
  turns there stop. Its chat for the room stays until its owner deletes it.
  From the command line: `hermes conduit-push rooms leave` and `remove`.
- Disbanding a room tells everyone linked into it, and their Hermes take
  their agents out of it.

## 0.93.1 (2026-10-27)

### Fixes
- Something a Pulse report found by itself could show as a deadline, and
  rating it changed how loudly deadlines come up. Now only the deadlines
  Pulse memory keeps count as deadlines.

## 0.93.0 (2026-10-27)

### Fixes
- On Hermes 0.22.3 and later, with one dashboard for several profiles, Local
  Live, voice on your own speech server, Grok Live, Watch calls, taking a chat
  over from Hermes Desktop, the chats Desktop opened, and predictions didn't
  work on any profile but the one the dashboard started with. With this
  plugin and the next Conduit, they work on every profile. Hermes now runs
  other profiles' plugins apart from the dashboard, where these can't work,
  so they keep to the dashboard until Hermes can carry them.

## 0.92.0 (2026-10-27)

### Fixes
- On a speech server that only reads text back, tapping Interrupt in a Local Live call didn't always reach the server, so one that keeps its microphone shut while it speaks could miss what you said next.

## 0.90.0 (2026-10-27)

### New and improved
- Pulse keeps the deadlines it finds in what your Shortcuts automations log,
  like a free trial ending, a subscription renewing or a bill due, and brings
  each up a week ahead and the day before, held for the morning brief. A later
  message can move or close one, and so can saying it's done in a chat.
- Deadlines have their own level in What Pulse learned: turn them up there to
  have them pushed. Each is deleted a day after it's done, otherwise about a
  week after its day, and at once when you delete the event it came from. Turn
  it off in Settings > Pulse or with `hermes conduit-push pulse inbox off`,
  which deletes the ones kept.

## 0.89.0 (2026-10-27)

### New and improved
- Rooms with people you've linked: make a room with your agents and theirs,
  and their Hermes shows the invite. They join with their agents, each with
  its choices for the room, or decline, and the room starts on your Hermes
  once everyone has answered, or sooner when you start it. Their agents run
  on their own Hermes, with their own model and keys, and only they answer
  their agents' approvals. From the command line: `hermes conduit-push rooms
  invite`, `invites`, `join`, `decline`, `drafts`, `start` and `withdraw`.
- A profile whose turns run on Codex's app server can't join a room with
  other people's agents, or be in one you make: its tools run where the
  room's rules can't see them.

## 0.88.0 (2026-10-27)

### New and improved
- Pulse remembers birthdays, anniversaries and other dates that come back every
  year, from your chats and from the people you picked in Conduit, and keeps them
  from year to year. Birthdays and anniversaries come up two weeks ahead, the day
  before and on the day; other yearly dates the day before and on the day. What
  Pulse remembers shows each one's day.
- Once a day, an hour before the morning brief, Pulse looks two weeks ahead at
  your calendar, reminders and what it remembers, and brings up what needs doing
  now, like a gift to order or a table to book, with the morning brief. Turn it
  off with `hermes conduit-push pulse ahead off`.
- What Pulse left out says whether a report or the look ahead left each thing out.

## 0.87.1 (2026-10-27)

### Fixes
- News Pulse found on its own, read just before it came back from Not now or went into the morning brief, is no longer read again right after.

## 0.87.0 (2026-10-26)

### Fixes
- A follow-up that couldn't wait for the morning, and went out on a second try after the night, said it was sent at night.

### New and improved
- Pulse notices when something it brought up got done somewhere else. When a chat shows a remembered thing done or called off, its cards move to Done, marked "seen in the chat", and Undo puts them back.
- A reminder Pulse sent can still be closed for two weeks: say you did it in any chat, or in answer to the reminder, and its card moves to Done. Said again, it's remembered anew and gets its own reminder.
- News Pulse found on its own, not from something it remembered, gets its chats read again a day after it came and once more the day after, and before the morning brief or before it comes back from Not now. If you took care of it, it moves to Done.
- Once you Undo one of these, Pulse doesn't move that card to Done again from the same chats.

## 0.86.0 (2026-10-26)

### New and improved
- Pulse keeps a night, 22:00 to 07:00 unless you change it, and sends no pushes then. What would have pushed waits for the morning brief, unless it can't wait, like a reminder due before morning. A Focus that holds Hermes's calls holds Pulse's pushes too.
- A follow-up waits until you're out of a calendar event or done driving, and shows in Pulse without a push if that takes over three hours.
- A follow-up that needs an office open waits for office hours, and one for the morning or the evening waits for then. Pulse checks it again before it goes, and its Why? says what it waited for.
- A new reason for a thumbs down, Wrong time: the card comes back at a better time, and Pulse stops pushing that kind at that time of day. What Pulse learned lists it, and Undo takes it back.
- Not now's "later today" ends when your night starts.

## 0.85.0 (2026-10-26)

### New and improved
- One command gets your Hermes ready for rooms with other people's agents:
  `hermes conduit-push rooms setup` turns on Hermes' API server (with a new
  key if it has none), saves the tools rooms may use (web, vision, X search
  and past-chat search, unless you pick others with `--ceiling`), keeps
  plugins and MCP servers added later out of rooms, keeps approvals on, and
  restarts the gateway. It says what it will change and asks first.

## 0.84.2 (2026-10-26)

### Security
- Someone's invite or accept can't point your Hermes at a service on your
  computer or network by naming the mailbox with a host name that leads
  there: the name is looked up before anything is sent, and refused as such
  an address already was.

### Fixes
- An accept that reached the mailbox in time is answered even when its
  invite ran out while Hermes was busy with the mailbox, or by a mailbox
  clock a few minutes behind yours. Before, the invite could be cleared
  first and the accept lost with it, leaving the other person waiting.
- Cancelling an invite as it was being made, or unlinking while Hermes set
  its inbox up again, no longer leaves a leftover at the mailbox taking one
  of the inbox's 64 places.

## 0.84.1 (2026-10-26)

### Fixes
- A Hermes that hosts two group rooms or more no longer keeps checking them over and over after a message, using CPU until Hermes restarted.

## 0.84.0 (2026-10-26)

### New and improved
- Pulse shows what it learned from your thumbs, Do it and Done: which chats, kinds and timings it brings up more or less, and which kinds it pushes louder. Reset any one of them, or everything, and undo a reset if you change your mind. A card's Why? also says when what Pulse learned helped bring it up.
- Pulse lists what its latest reports left out and why, such as a chat you muted or something it learned you skip, and you can bring any of them up as a card.

## 0.83.1 (2026-10-26)

### Fixes
- Asking for a chat on an Apple Watch call could find a Kanban task's worker,
  which isn't a chat you can pick up. Calls now leave workers to the board.

## 0.83.0 (2026-10-26)

### New and improved
- Your Hermes can link with someone else's, the first step to rooms where
  your agents and theirs talk: `hermes conduit-push links invite --name
  <you>` makes an invite for one accept within a day, and they accept it
  with `hermes conduit-push links accept`. Both Hermes show four words to
  compare in person, and `links list` and `links remove` show and end Links.
  Links go through the rooms mailbox; nothing travels over them yet.

## 0.82.0 (2026-10-26)

### New and improved
- When Hermes needs several details only you can give, like where you leave from and your budget for a trip, it can ask them all at once, and Conduit shows them as a form: fill in what you know, leave the rest blank, and send it once. On a call from Hermes, say "skip" to leave one blank.

## 0.81.3 (2026-10-26)

### Fixes
- After a plugin update, Pulse no longer says the dashboard is running an older copy when it isn't. The update restarts the dashboard, but the new one waited up to two minutes for the old one's hold on Pulse to run out, and Settings > Pulse and `pulse status` meanwhile read that hold as old code still running. The restarted dashboard now takes Pulse over at once.

## 0.81.2 (2026-10-26)

### Fixes
- A call Hermes places from a scheduled (cron) job now rings. Hermes runs those jobs in a worker that exits as soon as the job ends, and that cut off the call request on its way to the relay, so nothing rang and no missed call was reported. The same could drop a job's ordinary notification.

## 0.81.1 (2026-10-26)

### New and improved
- Pulse learns from what you do with its cards, not only from thumbs: Do it counts by how far it got (opened, sent, done), and Done counts too. It learns which chats, kinds of things and timing you find useful, so a chat you keep turning down goes quiet after a few thumbs down in a row, a thumbs up brings it back, and what's due or overdue still comes up. A push you act on within the hour makes that kind louder. Thumbs no longer move a whole kind between a push, the Pulse screen and the brief: the level you set is the loudest Pulse gets, and levels two thumbs set before go back to yours, those thumbs teaching Pulse instead. A thumbs down on a report card can say why too, and the reason acts at once for that kind of thing. Conduit from the `pulse` branch asks for it there and says what changed under What Pulse learned.

## 0.81.0 (2026-10-26)

### Fixes
- In a group room with another Hermes's agent, a member whose Hermes no
  longer accepts the room (its access was revoked or ran out) no longer holds
  the room up: its turn fails once with a reason, and the others carry on.
- Disbanding a group room now deletes your agents' hidden chats for it on
  your host, as Conduit's warning says. Before, they stayed.

### New and improved
- `hermes conduit-push rooms forget --room <id>` deletes your agent's hidden
  chat for a room someone else hosted, once you no longer want it.

## 0.80.2 (2026-10-26)

### New and improved
- Pulse has quiet times: pick the weekdays it keeps to itself, set it quiet until a day for a vacation, or make it quiet for the rest of today, from a Pulse notification too. While it's quiet, Pulse sends no report, delivery check or morning brief on its own, and doesn't send one it skipped late once the quiet ends; a follow-up due then waits for the first morning brief after, as a card on the Pulse screen meanwhile. Memory keeps reading your chats, and a report you ask for still goes. Needs Conduit from the `pulse` branch to set them.

## 0.80.1 (2026-10-26)

### New and improved
- Why? on a card from your Pulse report now says why that thing came up now and where it came from: the chat, calendar entry, reminder, note or job it rests on. Before, every report card gave the same stock line, and those lines are cleared from earlier cards. The report itself is shorter, each line without the reason in brackets. Needs Conduit from the `pulse` branch to show it.

## 0.80.0 (2026-10-26)

### New and improved
- Conduit's Predictive settings can suggest your next message after a
  reply, offer words for a draft when you pause typing, and let Hermes
  follow up on its own while you look at a chat. All are off until you
  turn them on. Hermes answers on a copy of the chat that can't use tools
  and saves nothing, and only the device that asked sees the answer, so
  Hermes Desktop shows no notes for them. A faster model can answer
  instead: set `auxiliary.conduit_predict` (provider and model) in the
  profile's config.

## 0.79.0 (2026-10-26)

### New and improved
- In a group room that includes another Hermes's agent, your agent now
  follows your rules for that room, on your own host: by default it talks
  without tools, asks you before sharing anything personal, can't search your
  past chats, and saves nothing from the room to its memory or skills. It's
  told who's asking, so other people's requests can't change what it shares,
  and anything in its replies that looks like a password or key is removed.
  Past-chat search no longer finds those rooms. Rooms of only your own agents
  work as before. If Hermes can't read its chat records for a moment, tool
  calls are blocked until it can, so a room's rules are never skipped.

## 0.78.3 (2026-10-26)

### New and improved
- Not now asks until when: later today, tomorrow or next week (those two in time for that morning's brief). The card leaves the list and comes back as new at that time, at the top, unless the thing got done meanwhile: one about something Pulse remembers has its chat read first, and a thing that got done is marked done instead. Needs Conduit from the `pulse` branch; an older app keeps the plain Not now.

## 0.78.2 (2026-10-26)

### New and improved
- A note to Pulse, in your own words: what to always bring up, what to leave out. Settings > Pulse has it (Conduit on the `pulse` branch, #1277), and so does `hermes conduit-push pulse note "…"`. Pulse reads it before every report, morning brief and reminder; where it says what to bring up or leave out, it comes before Pulse's own rules.

## 0.78.1 (2026-10-25)

### Fixes
- A bot's Bot Chat now shows what it made in Artifacts, both in the chat's
  own list and on the Artifacts page. Before, pictures and files a bot sent
  in its Bot Chat never appeared there.

## 0.78.0 (2026-10-25)

### New and improved
- On an Apple Watch call, your requests now stay in one Hermes chat: the
  first one starts it, and later ones continue it, so Hermes remembers what
  you asked before. Work you ask for in the background, quick requests and
  requests for another profile still get their own chat.

## 0.77.7 (2026-10-25)

### Fixes
- With Settings > Pulse > Model on "Same as the Pulse chat", Pulse's memory,
  report lists and follow-up checks ran on Hermes's main model instead of the
  Pulse chat's, so they failed whenever the main model was busy and reports
  went out without their list. They now run on the Pulse chat's model,
  unless Hermes's "Pulse memory" model is set to another.

### New and improved
- `hermes conduit-push pulse status` says which model Pulse runs on.

## 0.77.6 (2026-10-25)

### Fixes
- A Bot Chat kept saying it was open in another Hermes window while the bot
  answered a message from another bot, and Take over never cleared it.
  Conduit now says the bot is busy and sends your message when it finishes.

## 0.77.5 (2026-10-25)

### Fixes
- A group room could stop answering altogether once one of its threads
  passed about 24 messages. Hermes could no longer plan the room's next
  turn, so no member replied again, in that thread or any other, and nothing
  said why. Rooms now keep answering however long their threads get.

## 0.77.4 (2026-10-25)

### Fixes
- Turning "Self-improvement updates" off, or on, didn't reach chats that
  were already open: they kept showing the updates the way they did when
  they opened, until Hermes restarted. Each update now follows the setting
  as it is when it's made.

## 0.77.3 (2026-10-25)

### Fixes
- Notifications from a bot's chat said its profile, like "default", instead
  of the bot's name. They now use the name the Bots list shows, and so does a
  call from that bot.

## 0.77.2 (2026-10-25)

### Fixes
- Preparing GPT-Live for the Watch failed every time with "No module named
  '_cffi_backend'" on current Hermes, because the install borrowed packages
  from Hermes instead of adding its own. Tap Prepare again after updating.

## 0.77.1 (2026-10-25)

### Fixes
- Pulse could ask about something you'd already finished in a long chat,
  because it read only that chat's last messages. It now also reads what the
  chat said on the same subject before them.
- Reading your older chats, Pulse could remind you of something days after
  its time, like a 4 PM reminder five days late. One it finds there more than
  half a day after its time is now set aside, not sent.
- What you send with Do it, and Hermes's answer to it, no longer become new
  things for Pulse to follow up on, even when Hermes answers much later. An
  offer in Hermes's answer could turn into a promise, and Pulse would then nag
  about it.
- Pulse's report now says only what it was given. It could repeat what it
  had said in earlier turns as if it were news, and blame a reminder job
  that doesn't exist.

## 0.77.0 (2026-10-25)

### New and improved
- Every item in Pulse's report now gets Do it and Done, dates and things
  worth knowing that Pulse found on its own included. Before, only items
  about something Pulse remembers had them.
- Do it on one of those opens the chat Pulse found it in, or a new chat when
  it came from somewhere else, like your calendar or reminders. Pulse then
  reads what came of it and marks the card done by itself once it's taken
  care of.
- Done tells Pulse an item is handled, and the next report knows it's done.

## 0.76.0 (2026-10-25)

### New and improved
- Pulse's morning brief now comes every day at its time: one card that sums
  up what's still open for you, with today's calendar and reminders, what
  your Shortcuts automations logged, and any news you asked to hold for the
  morning. Before, it only came when news had been held for it, so most
  mornings it never showed up.
- The morning brief's default time is now 07:00, an hour before the first
  report, so the two don't arrive together. A time you picked stays.
- The report after the morning brief leaves out what the brief already
  brought up, unless something about it changed. On a busy morning the
  brief keeps your calendar and reminders before anything else.
- `hermes conduit-push pulse status` shows the morning brief's time.

## 0.75.0 (2026-10-25)

### New and improved
- Qwen Live is a separate voice provider on iPhone and Apple Watch.
  The host supplies temporary credentials; call audio connects directly to
  Alibaba Cloud, without going through the Conduit relay or the Hermes host.

## 0.74.0 (2026-10-25)

### New and improved
- The Hermes dashboard's Sessions page shows a Conduit card: whether the
  app is reaching this host (connected, or when it was last seen), and
  whether its notifications get through the relay, with the reason when
  they don't.

## 0.73.0 (2026-10-25)

### New and improved
- Shortcuts automations can log to Hermes. End an automation (a notification
  from an app you pick, a message, an email, a Wallet payment, an NFC tag, a
  sound the phone hears) with Conduit's Log to Hermes action, and Hermes can
  look it up later ("what did my bank send today?") without a reply or a
  push each time. Sign-in codes are never kept, and events go after 30 days.
- With Pulse on, its reports read what your automations logged, and when
  you ask Hermes to tell you when something happens ("let me know when the
  bank confirms the transfer"), Pulse checks as soon as a new event comes in.
- Conduit's Settings can show what was logged from your iPhone and delete
  any of it.

## 0.72.0 (2026-10-24)

### Security
- Encryption keys for notifications now rotate every 7 days through a key
  exchange inside the encrypted channel, so new keys never travel over the
  dashboard connection. On iOS 26 the exchange is quantum-safe (ML-KEM-768
  with X25519): a recording of today's traffic can't open later
  notifications, even with a future quantum computer.

## 0.71.2 (2026-10-24)

### Fixes
- A notification no longer shows a file's path on the host
  (MEDIA:/opt/data/cache/…): replies, questions, approvals, calls, updates
  and phone changes show a paperclip and the file's name, or its type when
  the name is only a code. So do the answer card under a question or an
  approval, and the call screen.

## 0.71.1 (2026-10-24)

### Fixes
- Pictures Hermes made with image generation now show in Artifacts. Without
  the update, a chat's generated images are missing from its Artifacts list
  and from the Artifacts page.

## 0.71.0 (2026-10-24)

### New and improved
- Encryption keys for notifications now rotate. Conduit hands this host a
  new key every 30 days, or sooner when you ask (`hermes conduit-push e2e
  rotate`). The old key still opens your answers for 7 days, so nothing in
  flight is lost; `rotate --now` drops it at once for a key that may have
  leaked.

## 0.70.3 (2026-10-24)

### Fixes
- A Pulse reminder held back for a free slot no longer goes out the next
  day for something you did while it waited: it's checked again first.
- The morning brief leaves out news that got done or went out of date
  while it waited for the brief. Undo on the card puts it back.
- Pulse checks see the calendar and open reminders on your phone, so
  something you already planned there isn't nagged about.
- The report also looks at later chats for things you asked Pulse to watch
  and things you wanted to start, and for items from your other profiles.
- After Do it, Pulse also notices when you got it done in another chat.

## 0.70.2 (2026-10-24)

### Fixes
- Pulse no longer asks about something you finished later in another chat or
  a cron run, or that a newer release moved past: a follow-up and the report
  now read later chats on the same subject, follow a long chat into its
  continuation, and see what Hermes is still running in the background.
- A week-old follow-up checks once more before asking whether you still want
  it, so a finished one closes instead.
- On Windows, the dashboard's check for an update still in progress could
  end the process it looked at. It now only asks Windows whether it runs.

## 0.70.1 (2026-10-24)

### Fixes
- Answering an approval by voice on the Apple Watch could say "approved"
  when nothing ran, because the request had just been answered elsewhere or
  timed out. The call now says so instead, and says "approved" only once
  Hermes has taken the answer.

## 0.70.0 (2026-10-24)

### New and improved
- A call from Hermes about a question or an approval can be answered on the
  Apple Watch, even with your iPhone out of reach: the Watch reads out the
  choices (and which one Hermes recommends) or the command, and your spoken
  answer goes to Hermes. Needs approval, question and failure calls on.
- With the Watch on Local Live, a call from Hermes rings it too, and what
  you say answers what Hermes asked.

## 0.69.2 (2026-10-24)

### Security
- A Watch could approve "once" a request that showed no command at all.
  Such a request can now only be denied, like one too long to show whole.

### Fixes
- On a Hermes that doesn't name its turns, the Lock Screen could keep
  showing a finished reply as running. It now ends after two minutes at most.
- Unpairing while a new pairing was claimed could delete the new one.
- A calendar or reminder link with no host name is refused instead of
  dropped by the phone.
- When the relay stopped answering, each notification could hold up the
  ones behind it for about a minute, until some were dropped. Each now gives
  up after about 30 seconds.
- A call watch run that Hermes names only by its job said the phone would
  ring when it couldn't; it now says what it found instead.
- A calendar store written by a newer plugin says to update the plugin
  instead of asking you to try again forever.
- Malformed answers or reports from the phone no longer cause server errors.

## 0.69.1 (2026-10-24)

### Fixes
- An update from Conduit could read as failed ("the gateway didn't restart")
  when the host restarts the dashboard together with the gateway. The update
  had worked: the restarted dashboard now finishes it and says so.

## 0.69.0 (2026-10-24)

### New and improved
- Pulse's report now lists everything it could bring up before it picks, and
  keeps that list for 30 days: what it picked, and why it left the rest out
  (`hermes conduit-push pulse candidates`). Reports read the same as before.

## 0.68.0 (2026-10-23)

### New and improved
- Swipe a Pulse card away with Not now. It hides the card without teaching
  Pulse anything, and Pulse leaves that topic alone for a week.
- The morning brief shows as one block with the cards it brought, under a
  short opener.
- Pulse pushes say what they bring: "Pulse noticed 3 things", "Your morning
  brief" or a follow-up.

## 0.67.0 (2026-10-23)

### New and improved
- Ask Hermes to text someone and it writes the message on their contact
  card. Tap Send text and Messages opens with the number and the text
  filled in; nothing is sent until you tap Send there.

## 0.66.1 (2026-10-23)

### Fixes
- If you rated a Pulse report by typing before its items showed as cards,
  that rating could be counted a second time weeks later. It now goes once
  the cards appear.
- Two Pulse processes settling cards at the same moment could each forget
  the other's, so a card could be looked up again. They no longer clash.

## 0.66.0 (2026-10-23)

### New and improved
- Pulse's report no longer arrives as one block to rate by typing "1 yes,
  2 no". Each thing it noticed is its own card, labelled with what it is
  about (a date, a promise, a follow-up), with thumbs up and down. Items
  about something Pulse remembers also get Do it and Done.
- A report that noticed something now sends a notification listing the
  items. One that found nothing stays quiet.

## 0.65.2 (2026-10-23)

### Fixes
- Updating the plugin from Conduit failed with "The update failed on the
  host (TypeError)" on a Hermes from before October 20: the gateway restart
  asked for an option that Hermes didn't have yet. The update now restarts
  the gateway on older Hermes too.

## 0.65.1 (2026-10-23)

### New and improved
- On a Watch call, a follow-up that only adds to a running job ("also ask
  for a quiet table") goes into the job without changing its direction.
  Corrections, holds and cancels still redirect it.

## 0.65.0 (2026-10-23)

### New and improved
- Notifications can show in the language Conduit is set to: the plugin now
  tells the phone what each notification is about and sends the chat's title
  on its own, so Conduit writes the titles itself.

## 0.64.2 (2026-10-23)

### Fixes
- When the last location has no distance to a saved place, the agent no
  longer blames the "places only" setting. It says the phone left distances
  out of that update, the update was taken at a private place, or the place
  was added after it, and offers a fresh location only when that can work.

## 0.64.1 (2026-10-23)

### Fixes
- After Do it on a follow-up card, Pulse now checks the chat even with
  follow-up checks turned off or their daily budget spent, so the card still
  gets marked done.

### New and improved
- A Pulse report that found nothing worth bringing up no longer leaves a card
  on the Pulse screen, and earlier ones like it are cleared away.

## 0.64.0 (2026-10-23)

### New and improved
- Follow-up cards on the Pulse screen can be marked done. Pulse closes that
  promise and stops checking on it, without counting it as a thumbs down, and
  Undo puts it back. A card marked done also leaves the morning brief.
- After Do it on a follow-up card, Pulse reads that chat once Hermes has
  answered and marks the card done by itself when the chat shows it got done.

## 0.63.3 (2026-10-23)

### Fixes
- A Watch call that has reconnected too many times is told to start again, so
  it ends at once instead of waiting for a reply that never comes.
- A Watch call on Grok or Local Live whose voice service stops answering ends
  after about a minute and frees its place, so other Watch calls can start.

## 0.63.2 (2026-10-23)

### Security
- A flood of wrong Local Live keys can no longer lock out your voice server's
  real key. Without this, its key stopped working for up to a minute.

### Fixes
- Undoing a setting change Hermes made reaches Hermes even when the change was
  made a while ago. Without this, Hermes could miss that you put it back.

## 0.63.1 (2026-10-23)

### New and improved
- Pulse has a nudge setting: gentle, balanced or eager. It sets how many
  reminders a day you get, how soon promises are checked, how much Pulse may
  spend on follow-ups and how much it takes to make a report.
- Pulse's daily budgets for memory and follow-ups can be set from Conduit or
  with `hermes conduit pulse budget`.

## 0.63.0 (2026-10-23)

### New and improved
- Conduit can hand the whole plugin update to the host: Hermes downloads it,
  restarts the gateway and the dashboard on its own, and sends a notification
  when it's done, so Conduit doesn't have to stay open.
- This changelog: Conduit's update notice shows what each version brings and
  when it was released.

## 0.62.4 (2026-10-23)

### Fixes
- Deleting a place rule removes its jobs too. Without this, they kept running.
- Rate limits count per profile, a stuck GPT-Live status clears on its own, and
  voice tools follow the device that's on the call.

## 0.62.3 (2026-10-23)

### Security
- A Watch approval answers only the command the Watch showed. Without this, an
  approval could land on a different command that replaced it.

## 0.62.2 (2026-10-23)

### Fixes
- Phone changes read as offered, not seen, until the phone answers.

## 0.62.1 (2026-10-23)

### Fixes
- Approval alert calls follow the chat the turn moved to, and the Watch you
  chose wins when two devices' settings merge.

## 0.62.0 (2026-10-22)

### Security
- Group room turns stay out of your memory provider. Without this, words other
  people said in a room could be saved as if you had said them.

## 0.61.3 (2026-10-22)

### Fixes
- Pulse's memory and follow-up calls read keys in their own profile's scope.
  Without this, every Pulse follow-up check failed once the dashboard served
  more than one profile.

## 0.61.2 (2026-10-22)

### New and improved
- Pulse follow-ups get their own daily budget, so they don't use up the day's
  other Pulse notifications.

## 0.61.1 (2026-10-22)

### New and improved
- `hermes conduit-push pulse followups now` checks every pending follow-up at
  once, for testing.

## 0.61.0 (2026-10-22)

### New and improved
- Pulse reminds you of what you said you'd do.

## 0.60.0 (2026-10-22)

### Fixes
- A held turn notifies after 30 minutes whatever Conduit says, so a long job
  can't stay silent by mistake.

### New and improved
- Chats open on your screen keep their replies quiet instead of sending a
  notification.

## 0.59.0 (2026-10-22)

### New and improved
- Standalone call rows and Classic voice chats are archived when the call
  ends, so they don't fill your chat list.

## 0.58.1 (2026-10-22)

### Fixes
- Conduit lets go of a chat once it sits idle. Without this, Hermes Desktop
  refused to open a chat Conduit had used.

## 0.58.0 (2026-10-22)

### New and improved
- Location sharing can include the host's other profiles paired with the same
  iPhone.

## 0.57.0 (2026-10-22)

### New and improved
- Settings > Pulse picks the model Pulse runs on.

## 0.56.1 (2026-10-22)

### Security
- Re-pairing revokes the relay credential it replaces. Without this, every
  re-pair left a working credential behind, until pairing failed at the
  relay's limit with a misleading "try again shortly".

## 0.56.0 (2026-10-22)

### New and improved
- Pulse reports and the daily brief show on Conduit's Pulse screen.

## 0.55.3 (2026-10-22)

### Fixes
- When Hermes can't reach the phone to locate it, it says why and how to fix
  it instead of a bare "not set up".

## 0.55.2 (2026-10-22)

### Fixes
- Pulse ratings no longer save the same lesson twice.

## 0.55.1 (2026-10-22)

### Fixes
- After the relay refuses this host, notifications back off instead of
  retrying every event, and a block in front of the relay (a firewall or
  proxy) is named as such.

## 0.55.0 (2026-10-22)

### New and improved
- Rating Pulse's messages changes what it sends you.

## 0.54.2 (2026-10-22)

### New and improved
- Pulse follows up on what Hermes promised to do.

## 0.54.1 (2026-10-21)

### Fixes
- Pulse takes over its chat when Hermes Desktop holds it, instead of failing.

## 0.54.0 (2026-10-21)

### New and improved
- Conduit's preferences sync across your devices through the host.

## 0.53.2 (2026-10-21)

### Fixes
- Small Pulse fixes.

## 0.53.1 (2026-10-21)

### Fixes
- Pulse turns no longer leave a Live Activity running.

## 0.53.0 (2026-10-21)

### New and improved
- Pulse: Hermes reaches out on its own when something needs you. Off by
  default.

## 0.52.3 (2026-10-21)

### Fixes
- Live Activity updates pause more reliably after the relay refuses them.

## 0.52.2 (2026-10-21)

### Fixes
- Live Activity updates pause when the relay refuses them, instead of
  retrying every turn.

## 0.52.1 (2026-10-21)

### Fixes
- GPT-Live takes a briefing up to 64 KB. Without this, calls with a long
  briefing (CarPlay, long chats) failed to start.

## 0.52.0 (2026-10-21)

### New and improved
- Read-only calendar and reminders: Hermes can read them but never change
  them.

## 0.51.9 (2026-10-21)

### Fixes
- A calendar or reminder change goes to the device you're using, and one a
  re-registered phone missed is reported lost instead of vanishing.

## 0.51.8 (2026-10-21)

### Fixes
- Artifacts leave out files that are no longer on the host.

## 0.51.7 (2026-10-20)

### Security
- Phone sharing keeps to what you chose: calendars you unselect are dropped,
  and re-keying a phone forgets its shared location.

## 0.51.6 (2026-10-20)

### Fixes
- Ships the fixes from 0.51.5 that went out under the same number.

## 0.51.5 (2026-10-20)

### Fixes
- Health, location and phone data stores lock across processes, so a device
  registering during a wipe isn't lost.

## 0.51.4 (2026-10-20)

### Security
- A Watch call's grant stays on its own profile. Without this, a grant could
  reach jobs on another profile of the same host.

## 0.51.3 (2026-10-20)

### Security
- Voice reads of health, location and phone data refuse an answer when the
  device changed its key during the read, instead of sealing it to the old
  key.

## 0.51.2 (2026-10-20)

### Security
- A spoken yes approves a phone change only when it's your very next words.

## 0.51.1 (2026-10-20)

### New and improved
- Hermes knows you can approve phone changes by voice.

## 0.51.0 (2026-10-20)

### New and improved
- Hermes knows which part of Conduit a message came from (chat, voice call,
  Watch, CarPlay).

## 0.50.1 (2026-10-19)

### Fixes
- Local Live fixes.

## 0.50.0 (2026-10-19)

### New and improved
- Local Live on a read-back speech server: the plugin runs the call's turns.

## 0.49.0 (2026-10-19)

### New and improved
- Local Live agent mode: a fast model answers, Hermes does the work.

## 0.48.4 (2026-10-19)

### New and improved
- Local Live on the Watch shows Hermes' approval requests on the Watch.

## 0.48.3 (2026-10-19)

### Fixes
- Notifier fixes from community reports.

## 0.48.2 (2026-10-19)

### Fixes
- plugin.yaml lists the plugin's tools, hooks and middleware, so Hermes shows
  them.

## 0.48.1 (2026-10-19)

### Fixes
- Contributor fixes from 2026-10-18.

## 0.48.0 (2026-10-19)

### Fixes
- Two chats setting up the same call watch make one job instead of two.

### New and improved
- Local Live calls on the Watch.

## 0.47.1 (2026-10-18)

### Fixes
- The speech server can read its key from a file
  (`voice.speech_server.api_key_file`).

## 0.47.0 (2026-10-18)

### New and improved
- Media, contact and live status cards.

## 0.46.1 (2026-10-18)

### Security
- Subagents can't set up or change call watches.
- The pairing file is written owner-only and never through a symlink.

## 0.46.0 (2026-10-18)

### New and improved
- Hermes can show stats, charts, forecasts, comparisons and steps as cards.

## 0.45.1 (2026-10-17)

### Fixes
- Call-screen cards no longer repeat their text in the chat.

## 0.45.0 (2026-10-17)

### New and improved
- Hermes can show maps and places as cards, in chats too.

## 0.44.1 (2026-10-17)

### Fixes
- Local Live calls are saved like other calls.

## 0.44.0 (2026-10-17)

### New and improved
- Hermes can put tables, steps and links on a voice call's screen.

## 0.43.2 (2026-10-17)

### Fixes
- A chat's Artifacts show up for chats on a busy profile. Without this, the
  sheet could stay empty.

## 0.43.1 (2026-10-17)

### Fixes
- Voice calls delete calendar items with the phone's own tool.

## 0.43.0 (2026-10-17)

### New and improved
- Hermes can delete a reminder.

## 0.42.1 (2026-10-17)

### Fixes
- Local Live: a start error retries, and errors are logged.

## 0.42.0 (2026-10-17)

### New and improved
- Local Live: your own speech server speaks Classic replies and can run calls
  through Hermes.

## 0.41.0 (2026-10-16)

### New and improved
- Custom pictures for group rooms.

## 0.40.0 (2026-10-16)

### New and improved
- Conduit's Artifacts screen lists a profile's files.
