### Fixes

- A finished workstream no longer says its bot still has to check it because several background jobs ended close together,
  or because Hermes restarted while one of its steps ran. A card already stuck on such a step is put right when Hermes starts.
- A workstream from before the new way of working is reminded to say when it's done, and its bot is told to put finished work away.
