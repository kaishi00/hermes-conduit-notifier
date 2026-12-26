### Fixes

- After a Hermes restart, workstreams that were cut off or waiting on a background job carry on by themselves again.
  Conduit asked Hermes to continue them a few seconds before it could take messages, so each stayed interrupted and
  the Bot Chat wasn't told either.
- A workstream started by a background job's late notice is no longer told at the same time that none will come.
