### Fixes

- Opening a chat or a workstream no longer waits seconds behind the Work list
  while Hermes is busy: the list is read in a fraction of the time, and a
  workstream's chat is read again only once it changed.
