### Fixes

- A finished workstream's card no longer says its bot still has to check it because several background jobs ended close
  together, or because Hermes restarted while one of its steps ran. A card already stuck on such a step is put right when
  Hermes starts.
- A workstream from before the new way of working no longer keeps saying its bot still has to check it after its report. It's
  reminded to say when it's done, and its bot to put finished work away.
