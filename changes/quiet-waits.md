### Fixes

- A workstream that has just started waiting on a job no longer shows "The model returned only a silence marker for a
  message that needed a reply" because another bot's message arrived, or its chat was condensed, during that turn.
  Something you wrote that got no answer still shows it, also when a bot's message came after yours.
- A workstream you write to now ends with a line to you when it goes on to wait, instead of nothing.
- A condensed workstream's own brief is no longer read as something you wrote, which could leave work that was only
  waiting marked "Bot will check", and two messages a compaction joined no longer show there twice.
