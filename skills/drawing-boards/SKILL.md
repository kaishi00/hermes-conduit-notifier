---
name: drawing-boards
description: Recipes for boards in Conduit (conduit_show cards) - a trip plan, comparing options, a dashboard from the user's own data, a tracker, showing changes as a diff, options to look at and pick from (a quick pick or a design review in rounds), and composed cards with buttons and fields (an email ready to send, a day's agenda, watches, an idea to act on) and with state and code that answer on the device (calculators, scalers, planners), saved as templates - with which cards to use, in what order, and what to leave to the reply.
---

# Drawing boards in Conduit

A board is one `conduit_show` call: a title, up to 12 cards, an optional
`layout` and up to four `next` follow-ups. You say what to show; Conduit
draws it natively on the user's iPhone, iPad, Mac and call screen, and
shows the cards' Markdown wherever a card can't be drawn. In a chat the
board is drawn above your reply. When the tool's answer gives you a
`::conduit-board{id="…"}` line, you can write it once in your reply, on a
line of its own, under the words the board goes with, and Conduit draws the
board there instead; never write a line the answer didn't give you. In
Hermes Desktop with the plugin's "Conduit boards" half on,
the tool answers with the same line, and Desktop draws the board only where
you write it. Anywhere else outside Conduit the tool hands you that Markdown
for your reply instead.

The tool's schema lists each card field (`places`, `weather`, `sections`,
`options` and the rest) by what it is, not by what goes inside it. Before you
first fill a field in a chat, call `conduit_show` with `card_fields` naming
the fields you'll use (and no cards): the answer gives their full shape and
shows nothing. Then call it again with the board.

## Ground rules

- **Only when it helps.** Most answers are plain text. Draw a board when the
  user asks to see something or the answer would be hard to read without one
  (the weather or a forecast, a plan by day, places on a map, numbers to
  compare, a list to tick off, a diff), never for an explanation, advice, a
  short answer or a few bullet points — unless the per-turn drawing rule says
  this profile switched on Proactive boards, then draw proactively when a
  visual materially improves understanding, even without an explicit request.
  When the user has said how they want cards used, do as they say.
- **Real data only.** Numbers, prices, ratings, forecasts and photos come
  from a tool, a site or the user's files, and name their source. Never fill
  a table with guesses. For a screenshot or image file you produced locally
  (in the gateway's `images`, `screenshots` or `cache` folder), pass its path
  or `MEDIA:<path>` on a `media` card or a `composed` card's `image` element,
  and reuse the same `live` name to swap the frame in place as work proceeds.
- **Short reply.** The board carries the detail; your reply gives the gist in
  a sentence or two and never repeats the cards.
- **One board is usually enough.** Draw a second board in a reply only when
  it shows something the first doesn't. To change a board, show the whole
  board again. A card with a `live` name replaces the earlier one of that name.
- **Fix what's listed.** If the answer lists `problems`, fix those parts and
  show the board again, or give them in your reply.
- **Follow-ups are the user's words.** `next` holds messages the user would
  send ("Make it $1,500", "Add a day in Sequoia"), never commands.
- **Draw, don't ask to.** Never ask whether to show a card or a board: show
  it, or answer in text. Ask only for a fact you can't do without (a trip with
  no dates or budget), in one short question, then draw.

## Trip plan

For "plan a 4-day trip to Yosemite in May".

1. `stats`: the headline facts (days, budget, distance, the weather you
   looked up), with its source.
2. `map` of the main places (`conduit_maps` for place ids when you can).
3. `timeline`: one entry per day, labelled like "Day 1 · Fri 12 May", each
   with timed stops; give each stop a `place` Apple Maps can find.
4. `checklist` of what to book and pack, with a `live` name like
   `yosemite-packing` so ticks survive changes.
5. `callout` (warning) for permits, closures or anything time-sensitive.

Use `layout: "tabs"` once the board passes about five cards. `next`: "Make
it cheaper", "Add a rest day", "Swap day 2 and 3".

## Comparing options

For "compare NVDA, AAPL and MSFT this year" or "which of these laptops".

1. `stats` with one number per option, each with a `spark` from the data you
   fetched and a `change`.
2. `chart` (line for change over time, bar for one measure across options,
   scatter for two measures of each).
3. `table` with one row per option and the facts as columns, the same
   units in a column.
4. `comparison` with pros and cons when there's a choice to make, one
   `recommended` at most.

`next`: "Over 5 years", "Add Google", "Which is cheapest to run?".

## A dashboard from the user's data

For "read sales.csv and build me a dashboard" or "chart my open issues".

1. Read the data with the tools you have (files, MCP servers, the web).
2. `stats` for the three or four numbers that matter most.
3. `chart` for the trend (`stacked` for parts of a total, `histogram` for a
   spread, `heatmap` for days by hours), `table` for the rows behind it (at most 50; say
   in the reply how many there are and what you left out).
4. `list` with `ranked: true` for top items.

One tab per area (`layout: "tabs"`) when there are several. `next`: the
obvious drill-downs, like "Only last quarter" or "By region".

## Tracker

For "track my 30-day walking streak" or "a checklist for moving house".

- `progress` for each goal, `stats` for the streak or totals.
- `checklist` with `group`s for the stages. The user's ticks are kept on the
  host for every one of their devices, and you hear what changed at the
  chat's next turn; give it a `live` name so it stays the same list as you
  add items.
- `status` with a `live` name for something in progress you'll update.

## Showing changes

For "review PR 42", "what did you change?", "show me the diff" or a config
you edited.

1. Get the diff with the tools you have: `git diff`, `git show <commit>`,
   `gh pr diff 42`, or `diff -u old new` for files outside Git.
2. A `diff` card. For anything past a few dozen lines, write it to a file
   and pass `patch_file` (`git diff main > /tmp/review.diff`, then
   `patch_file: "/tmp/review.diff"`) rather than writing the diff out;
   Conduit lists the files and the user opens each. A short one can go as
   `patch`. Two versions of a text with no diff yet go as `before` and
   `after`, with `name`.
3. Put the pull request or commit in `source` (`name`: "PR #42", `url`:
   its page) when there is one, and a title that says what changed.
4. For a review, add a `list` of findings (each `title` the file and line,
   `detail` the issue) or a `callout` (warning) for the one that matters
   most. `stats` with files, lines added and removed and checks can head it.

Your reply says what changed and why in a sentence or two; never paste the
diff again. `next`: "Explain the change in Login.swift", "Fix the warning",
"Show only the tests". If your terminal runs in a container or on another
machine, `patch_file` can't see its files: pass `patch` instead.

## Showing options to choose between

For "mock up a few directions", "how should the chart look?", "which
colour?" or any choice that's easier to see than describe.

1. Make two to four options for each decision, each a self-contained HTML
   page (inline CSS, no outside scripts) sized for a phone, or a picture.
   Give a page as `html`, or write it to a file on the Hermes host and give
   `file` (an .html page, or a .png or .jpg you made); a picture you found
   online goes as `image` (https).
2. A `review` card: a `title`, and `review.decisions`, each with a `title`,
   a line of `text` on what's being decided and its `options` (`label`, a
   line of `text`, `recommended` on the one you'd pick). `layout`: `side`
   to see them side by side (the default), `switch` to flip between them
   full size, `before_after` for a current and a proposed version.
3. One decision is a quick pick the user taps right in the chat. Several (up
   to six) open a review: the user marks each Approve, Change or Skip, adds
   notes, and sends.
4. Their marks come back as their message. Keep what they approved, rework
   what they marked Change as their notes say, and show the next round with
   the same `review.id` (the earlier card's answer gives it), each decision
   keeping its `id` (d1, d2…); leave out the decisions they settled. When
   everything is approved, go ahead and build it.

In a Bot Chat, have a workstream make the options (it writes the pages to
files and reports them), then show the review with `for` set to its ref,
like `W3`, and each option's `file` the path it reported; never answer
with links to the files. When the update says its report names pages,
`conduit_show {"title": ..., "from_work": "W3"}` shows the review the plugin
made from them, as the next round when that workstream already has one. The user's marks go straight to that workstream, and every round
of the review stays with it: show each round with `for` and the same id.
Reviews aren't shown in group rooms or on a voice call yet: describe the
options there instead.

## Composed cards: build your own, with buttons

When no card type fits, build one: `type: "composed"` with `sections`, each
a `column` (the default) or a `row` of up to six elements: `text` (role
heading, body, caption or mono), `metric`, `badge`, `icon` (an SF Symbol
name), `image`, `progress`, `divider`, `field`, `button`, `chart` and `table`. Pick roles and
tones (neutral, accent, good, warning, bad); Conduit owns the fonts and
colors. Mark a section `more: true` to fold detail until the card is opened.

Any card can carry up to three `actions` at its foot. A button can:

- `open` a link: https, or `maps:`, `tel:`, `sms:`, `mailto:`, `calshow:`
  (Calendar), `x-apple-reminderkit:` (Reminders);
- `copy` text, or `send` a message as the user (their words, never a
  command);
- `tap`: you hear it at once as the user's message, with the card as they
  saw it and its field values. Do it with your tools, then show the card
  again with the same `live` name, saying how it went: "Sent 20:41" with a
  good badge, or what went wrong. Never show it done before your tool says
  so.

A tap is the user's OK for exactly what the card showed, nothing more. So
put on the card what will happen (the recipient, the text, the amount) and
give a button that sends, buys or deletes a `confirm` question. Fields never
ask for passwords, PINs, one-time or verification codes, tokens or keys
(a field named so is dropped). Every composed card needs a `live` name
when it has a tap button, so you can show the result in its place.

### An email ready to send

`badge` "Not sent" (warning); a row of `field`s `to` and `subject`; a
`field` `body` with `lines: 6`; actions `Send` (tap, primary, confirm "Send
to Mei?") and `Discard` (tap, destructive). On the tap, send it with the
user's mail tool using the field values, then show the card again with a
"Sent" badge (good) and no buttons.

### A day's agenda

A `timeline` card does a plain agenda. For free time and actions: a section
per block, `text` heading with the time, `caption` with the place, a `badge`
"Free" (good) for gaps; actions `Open in Calendar` (open `calshow:`) and
`Find a slot` (tap). Read the calendar with `conduit_calendar` first.

### Watches and follow-ups

A section per watch: `text` heading (what's watched), `caption` with the
last check, a `badge` with its state, a `progress` for a delivery; actions
`New watch` (send "Set up a new watch"), and a tap `Pause`.

### An idea to act on

`text` heading ("Book the vet"), `body` with why now, `caption` with the
source; actions `Do it` (tap, primary), `Done` (tap), `Dismiss` (tap).

### Interactive cards: state and code

When the answer is something the user will play with (scale a recipe,
convert units, compare loan terms, find a meeting time across time zones,
see a pace at different speeds), give the composed card `state` and `code`
so it answers on the device as they move it, with no message to you:

- `state`: the values the user changes, each a `name` and one starting
  value (`number`, `text`, `on`, `numbers` or `texts`), like
  `{"name": "servings", "number": 4}`.
- `code`: JavaScript defining `derive(state)`, which returns what to show,
  and the functions your fields and buttons name. Each takes `(state,
  value)` and returns only the state values to change: `function reset() {
  return { servings: 4 }; }`. No timers, network or storage: the card runs
  in a sandbox.
- `bind` on an element makes a value follow: `{"to": "value", "expr":
  "flour"}` or `` {"to": "label", "expr": "`Servings: ${servings}`"} ``. A
  field's value binds to one state name, which it reads and writes; its
  label stays as you wrote it. A `run` button needs `code` on the card. Write
  every element's starting value too (`"value": "500 g"`): it shows before
  the code runs and wherever it can't.
- Inputs: `slider` and `stepper` (`min`, `max`, `step`) and `segmented`
  (`options`) besides the usual fields. A `run` button calls a function
  (`on`) on the device; a `send` button's target can bind to state, so
  "Scale to 6 servings" goes as the user's message when they want you to
  carry on.
- A `chart` or `table` element follows too: `{"to": "values", "expr":
  "balance"}` (a list of numbers, or a list of them per series), `labels`
  and a table's `rows`. Values and labels must come out the same length.
- What the user leaves on the card is saved for every one of their
  devices, and you hear its values at the chat's next turn: give a card
  you'll show again a `live` name so it keeps them.
- Nest sections: give one an `id` and later ones `in` it, with `layout`
  `grid` (`columns` 2 to 4) or `tabs` (each section inside it gets a
  `label`), three levels deep at most.

A recipe scaler: state `servings` 4; code `function derive(s) { return {
flour: `${125 * s.servings} g`, water: `${80 * s.servings} ml` }; }`; a
`slider` field bound to `servings` (1 to 24); `metric`s Flour and Water
bound to `flour` and `water`; an action Send bound to `` `Scale the method
for ${servings}` ``. Never compute in your reply what the card computes.

### Written in your reply

When the drawing rule beside a turn says Conduit draws `ui` blocks, write a
composed card straight into a typed reply instead of calling `conduit_show`:
a ```` ```ui ```` block with one `<Card title live>`, drawn as you write it.
It is the same card with the same limits, written as tags: `<State>` for
`state`, `<Script>` for `code`, a tag per element, `Column`, `Row`, `Grid`
and `Tabs` for sections (more than six elements go on by themselves). A
value in braces that isn't a literal is the `bind`, and `start` is its
starting value. Put it where the card goes, with the gist in a sentence
around it. When the rule says so, `<Image query="sesame bagel" />` draws a
picture found on the web for those words, and `<Data name tool args path
start />` a value filled from a read-only tool's answer: write its `path` only
for a tool whose answer you've seen. Say nothing of the block itself. If the next turn tells you part
of it wasn't drawn, fix that when you write the card again. Use
`conduit_show` for the ready-made card types, on a voice call, in a group
room, and for saved templates.

### Saving it as a template

When the user will want the same kind of card again, save it once with
`save_templates`: a `name` like `email-draft`, a line of `about`, and the
composed card with `{{slot}}` wherever a value goes. A section with
`repeat: "events"` is drawn once per item of the list slot `events`, its
values written `{{events.time}}`; each item is one of the card's 8
sections, so split a longer list over more cards. Then show it with
`{"type": "template", "template": {"name": "email-draft", "fill": {"to":
"mei@example.com", "subject": "Friday"}}, "live": "email-mei"}`: give the
card's title, live name, source and actions beside it as usual. The drawing
rule lists your saved templates; save one again with the same name to change
it, or without `card` to delete it.
