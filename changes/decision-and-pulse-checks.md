### Fixes

- A workstream asked for news while a background job runs, and that started a second job it can't be sure of, now
  tells its Bot Chat which one is in doubt instead of only "Still working."
- A decision whose choices were shortened is always shown to the Bot Chat in full.
- Where Pulse can't run because plugins are isolated, the plugin checks its settings every ten minutes instead of
  every tick.
