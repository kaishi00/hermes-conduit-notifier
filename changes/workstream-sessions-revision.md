### Fixes

- The Work panel's reads no longer send the id of every workstream chat the
  bot ever started each time: once Conduit holds the list, it comes again
  only when it changed, so a busy bot's reads stay small.
