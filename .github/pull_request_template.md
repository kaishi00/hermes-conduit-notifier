## Summary

## Siblings
<!-- From docs/FEATURE_MAP.md in hermes-conduit and CONTRIBUTING.md here:
     name the entry, or the hermes-conduit PR that adds or updates it, then
     one line per sibling: done, not needed (and why), or a gap left open. A
     sibling an earlier change missed goes in the entry too. "No mapped
     feature" is only for a change with no siblings in the app. A refactor
     that changes no behavior and no user-facing or model-facing text (tool
     descriptions and results included) has none and needs no new entry; if
     it moves a file the map lists, update that path in hermes-conduit. -->

## Desktop
<!-- Does Conduit for desktop (hermes-conduit-desktop) need this change? CI
     fails the PR until this says one of:
     Done: desktop#58 (the desktop PR).
     Not needed: why (the desktop doesn't draw it, a relay or mailbox change,
     CI or docs only).
     Follow-up: the desktop issue or PR, or the feature map entry whose
     Desktop app line records the gap. -->

## Discovery
<!-- For something new people can do, or a new way to start it: how do they
     find it and get to a first success? One of:
     None: why (a fix, a refactor, internal, or people already have it).
     Hint, Showcase or Guided: hermes-conduit's docs/guides/<id>.json it uses or adds,
     and which app has it now and which is only planned.
     Use the lightest that works. CI only hints here: a fix needs no guide. -->

## Change note
<!-- Never edit the plugin version (plugin.yaml, dashboard/manifest.json) or
     add a CHANGELOG.md entry: CI fails it. A change people running the
     plugin should hear about adds changes/<topic>.md (changes/README.md has
     the format), and the version follows on its own after the merge. Say
     which note this PR adds, or why it needs none (tests, CI, docs, relay
     or mailbox only, a refactor with no behavior change). -->

## Testing
<!-- Three short answers, about what a person or an agent would notice, each
     with the test or the steps that showed it, and what you couldn't run. A
     change to no behavior (docs, CI, a refactor) says that instead. -->

**What failed before?**

**What works after?**

**What existing behavior did you check still works?**
<!-- Something next to the change that already worked and could have broken.
     An entry's Must preserve lines in the feature map are a place to start. -->
