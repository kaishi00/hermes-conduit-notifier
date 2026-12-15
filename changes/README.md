# Change notes

A pull request never edits the plugin version: not `plugin.yaml`'s
`version:`, not `dashboard/manifest.json`'s `"version"`, and no new entry in
`CHANGELOG.md`. CI fails one that does. It adds a note here instead, one file
per PR, named for the change (`changes/studio-reply-action.md`), directly in
this folder: CI refuses anything else here (a subfolder, a `.txt`), since it
would never ship. After it
merges, `.github/workflows/release.yml` takes every note on main, picks the
next version, writes the notes as that version's entry on top of
`CHANGELOG.md`, sets the number in `plugin.yaml` and the manifest, and
removes the notes. Separate files never conflict, so PRs in flight together
never fight over the next number.

A note reads like a `CHANGELOG.md` entry without its heading:

```markdown
### Fixes

- A Bot Chat's reply no longer arrives twice after the dashboard restarts.

### New and improved

- In Conduit Studio, a bot can answer a note right on the change it's about.
```

- Sections, in this order: `### Security`, `### Fixes`, `### New and improved`.
  Leave out a section with nothing in it.
- One line per change, starting with `- `; a long one may wrap onto lines
  indented two spaces. No indented `- ` sub-points: Conduit can't show them,
  so make each its own change. Fixes say what goes wrong without the update. Plain
  words: Conduit shows these on a phone as the update notice.
- A note with a New and improved line makes a minor version (0.262.0 to
  0.263.0); Fixes and Security alone make a patch (0.262.0 to 0.262.1).
  Notes that reach main together go out as one version.

A change nobody running the plugin would notice (tests, CI, docs, the relay
or the mailbox, a refactor that changes no behavior) needs no note; it goes
out with the next version. `python3 scripts/release_notes.py check --base
origin/main` runs CI's check locally.
