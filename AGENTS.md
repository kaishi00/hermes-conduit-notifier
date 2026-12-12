# Agents working on hermes-conduit-notifier

Read [CONTRIBUTING.md](CONTRIBUTING.md) before you change anything: its rules
are for agents and people alike (CLAUDE.md points there too).

- Never bump the plugin version. Leave `plugin.yaml`'s `version:`,
  `dashboard/manifest.json`'s `"version"` and `CHANGELOG.md`'s entries alone;
  CI fails a PR that changes them. Add a change note in `changes/` instead
  ([changes/README.md](changes/README.md)), and the version follows after the
  merge.
- Fill in the PR template's Siblings, Desktop and Change note sections.
