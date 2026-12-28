### Fixes

- A call watch's allowed hours follow your phone's time zone instead of your
  Hermes host's, so a watch still calls at the right hours when you travel.
  Watches that wait for a time are told your phone's time too.
- New call watches and place rules on Hermes 1.x get the tools their runs need.
  Before, a run could have no way to check or to call, so it stayed quiet. If a
  watch or rule never called, ask your bot to set it again.
- Setting up a call watch or place rule no longer fails on a host whose guard
  plugin refuses tool calls that belong to no turn.
