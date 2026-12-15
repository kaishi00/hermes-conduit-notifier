### Fixes

- An answer from another bot reaches a busy workstream in the turn it's in, instead of sitting unread until that turn ends; while the workstream waits on you, it queues and the asking bot hears so.
- Answering an ask with a workstream's report no longer sends what it said to a later background-process notice in place of the report.
