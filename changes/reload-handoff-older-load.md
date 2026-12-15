### Fixes

- When Hermes 1.0.4 loads this update into the running dashboard, the update
  no longer reads as failed halfway through, even though the version running
  it is older. Plugin 0.281.2 still did that on the update that brought it.
- An update whose download stalled can no longer come back to life and restart
  Hermes beside a newer update started after Hermes loaded the plugin in place.
