# Contributing to hermes-conduit-notifier

This repo is the Conduit plugin for Hermes (`conduit_push`), the push relay
(`relay/`) and the rooms mailbox (`mailbox/`). The iPhone app is
[hermes-conduit](https://github.com/kaishi00/hermes-conduit).

## Connected features

Most features here have siblings in the app: a tool here and the voice modes
that call it there, a route here and the screen that reads it there. They are
listed in hermes-conduit's
[docs/FEATURE_MAP.md](https://github.com/kaishi00/hermes-conduit/blob/main/docs/FEATURE_MAP.md).
Nobody tends the map separately: each PR that changes a feature keeps its
entry current.

- Before changing a feature, find its entry there and put every sibling on
  your plan, the app's included, before writing code.
- Follow the entry's rulings. Changing a ruling is the maintainer's call;
  record their decision in the entry.
- In the PR, fill in Siblings: name the entry, or the hermes-conduit PR that
  adds or updates it, then for each sibling say done, not needed (and why),
  or a gap left open. "No mapped feature" is only for a change with no
  siblings in the app. A refactor that changes no behavior and no
  user-facing or model-facing text (tool descriptions and results included)
  has none and needs no new entry; if it moves a file the map lists, update
  that path in hermes-conduit.
- When the change alters an entry, update it in hermes-conduit. A feature
  with siblings in the app and no entry gets one there, and a fix that brings
  a sibling in line with an earlier change it missed adds that sibling to the
  entry.
- Text that describes a behavior is one of its siblings: tool descriptions and
  results the models read, README.md, and the app's briefings and Settings text.
- Conduit for desktop
  ([hermes-conduit-desktop](https://github.com/kaishi00/hermes-conduit-desktop))
  reads the same routes and tools the phone does. Each map entry's Desktop app
  line says whether it has the feature, and the PR's Desktop section says Done
  (the desktop PR), Not needed (why) or Follow-up (the desktop issue or PR, or
  the entry whose Desktop app line records the gap); CI fails a PR without
  one (`.github/workflows/pr-desktop.yml`). Keep the desktop compatible where
  it's cheap, but never hold or narrow a Conduit feature for it.

CI lists the entries a PR likely touches, picked from its changed paths, in the
summary of the `Desktop section` check, with their **Must preserve** lines:
behavior a change broke, or nearly broke, before. It's a hint: it can name an
entry your change doesn't touch and miss one, and it never fails a PR. With
hermes-conduit checked out beside this repo, you can see it before you push:

    git diff --no-renames --name-only origin/main... | python3 ../hermes-conduit/scripts/affected-features.py --prefix notifier/

A PR that adds something people can do says in its **Discovery** section how
they find it and get to a first success: None and why (a fix, a refactor,
internal work, or what people already have), or Hint, Showcase or Guided and
its guide. The guides are in hermes-conduit's
[docs/guides/](https://github.com/kaishi00/hermes-conduit/blob/main/docs/guides/README.md),
one for both apps: use one that exists, or add it there. A guide for a
plugin feature says which plugin version it needs.
CI only hints here, and a fix needs no tutorial.

## Dashboard routes

Hermes loads `dashboard/plugin_api.py` by path (`dashboard/manifest.json`'s
`api`). It only loads `dashboard/api/`, one module per feature, and lists
them: the routes and the code behind them are in the modules
(notifier#443). `tests/test_api_layout.py` holds these rules.

- A route goes in its feature's module. A new feature gets a module of its
  own: add it to `MODULES` in `dashboard/api/__init__.py` and to
  plugin_api.py's list, in the same place.
- A module takes another's names through the module: `from . import core` at
  the top, then `core.TokenError`, never `from .core import TokenError`. So a
  test that replaces `api.core._calls_home` replaces it for every module.
- Every module is created before the first one runs, then they run in
  `MODULES` order. A module's top-level statements (a base class, a default, a
  constant made from another module's) may use only the modules above it; its
  functions may use any of them.
- Every route is on core's router (`router = core.router`), behind
  `core._note_conduit_request`; no module makes a router of its own. No two
  routes answer the same request, so the order never decides one.
- What three or more features use goes in `core`.
- A module stays under 150 KB, small enough for an agent or a reviewer to
  read whole. Past that, give part of it a module of its own.
- Tests and probes reach a name through its module:
  `api.watch_jobs.WATCH_JOB_TOOLS`, `monkeypatch.setattr(api.core, "_calls_home", ...)`,
  a probe's `hasattr(module.watch_audio, "_WatchAudioBridge")`.

A branch that still has the single file runs `git fetch origin`, merges main
from just before the split (f68d017), and takes the script from the split
itself, since f68d017 doesn't have it:
`git checkout 824948f -- scripts/split_plugin_api.py`. Then it runs
`python3 scripts/split_plugin_api.py write`, commits, merges the split
(824948f), where only its own changes conflict, and then merges main.
Merging main straight after the write would show main's later changes to
the modules as conflicts too.

## Plugin version

A PR never bumps the plugin version, whoever writes it, person or agent: it
leaves `plugin.yaml`'s `version:`, `dashboard/manifest.json`'s `"version"`
and `CHANGELOG.md`'s entries alone, and CI fails one that changes them. A
change people running the plugin should hear about adds a note in
`changes/` instead, one file per PR (`changes/README.md` has the format: the
sections and lines of a `CHANGELOG.md` entry, without its heading). After the
merge, `.github/workflows/release.yml` makes the next version from the notes
on main (`scripts/release_notes.py`): a New and improved line makes a minor,
Fixes and Security alone a patch. It writes the number to `plugin.yaml` and
the manifest and the notes as that version's entry on top of `CHANGELOG.md`
(Conduit shows it as the update notice), then removes the notes. Tests, CI,
docs, the relay, the mailbox and a refactor that changes no behavior need no
note: they go out with the next version.

So a PR doesn't know its version until it merges. A hermes-conduit or
desktop PR that needs this one's version (a README's "plugin 0.263+", a
feature map line) reads it from main once this one merges, as it already
merges second.

## Tests

CI (`.github/workflows/tests.yml`) runs all three suites on every PR and every
push to main, the plugin's in parallel. The Pulse persona suite
(`tests/test_pulse_personas.py`, about 8 minutes of simulations) runs in a job
of its own, on a change to a `pulse*.py`, a Pulse test, `tests/conftest.py`,
the test requirements or the workflow, and daily (Eric, 2026-11-02). To run
them locally:

    pip install -r tests/requirements.txt
    python -m pytest --rootdir=tests tests -n auto --dist worksteal
    (cd relay && npm test)
    (cd mailbox && npm test)

## Upstream contract

`upstream/` runs the plugin against a real Hermes dashboard, so a Hermes change
that breaks us shows up from Hermes' canary rather than from users
(`.github/workflows/upstream-contract.yml`; it runs on every PR, and every 4
hours on the newest canary and release, opening one `upstream-break` issue
per failure). Every PR, because Hermes' install scan reads every file the
plugin ships: `upstream/test_install_scan.py` fails on a finding that would
hold the update, a README example included.

- `upstream/contract.yml` lists the Hermes modules and names the plugin imports
  and the routes it serves. That part is generated: after adding a Hermes
  import or a route, run `python3 upstream/contract.py write` and commit it
  (the plugin suite fails until you do). Say what a new integration point
  feeds in `notes`.
- A test of upstream behavior checks the behavior we need, never the broken
  one. When upstream breaks it and we work around it, list it under
  `known_failures` with its signature: it reports as a known failure until
  upstream fixes it, then fails so the workaround gets another look.
- Tests check where a request landed (which profile's settings it used), not
  only that it was answered.
- `upstream/acceptance_coordination.py` is not a test: it runs the
  coordination cases (a Bot Chat keeping its workstreams in step) against a
  host's real models, in a throwaway Hermes home, and writes what happened
  for a person to read. Run it on a test host after changing the watch, the
  board or the coordination rules; its docstring has the command.

To run them locally (Linux or macOS, about a minute):

    upstream/install-hermes.sh v0.22.5 /tmp/hermes
    HERMES_BIN=/tmp/hermes/.venv/bin/hermes /tmp/hermes/.venv/bin/python -m pytest --rootdir=upstream upstream

## Fork PRs

Open a PR from a fork as a draft, and mark it ready when you've finished
pushing. The opencode reviews run on a trusted contributor's PR (the list in
`.github/workflows/opencode-review.yml`) once it's ready and on every push
after that, never while it's a draft. Anyone else's fork PR is reviewed after
a maintainer adds the `run-review` label. CI builds every push, once GitHub
no longer asks a maintainer to approve a first-time contributor's runs.

## Review labels

A PR labeled `waiting on contributor` is waiting on its author. Push or comment
on the PR when you've answered it, and a workflow swaps the label for
`waiting on Eric`, so the maintainer knows it's his turn again. Putting
`waiting on contributor` back on takes `waiting on Eric` off. A reply inside a
review thread doesn't count, so also comment on the PR itself or push.
