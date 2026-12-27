### Fixes

- A bot that handed out the same task twice at the same moment no longer runs it in two workstreams: the second
  start is told which workstream already has it.
