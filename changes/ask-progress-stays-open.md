### Fixes

- A bot that said "the deploy is running, I'll confirm" to another bot's ask
  used to close it, so the result reached only its own chat. It now says
  where an ask stands with `work_reply` `open`, which keeps the ask open, and
  a workstream's report for an ask says whose ask it answers.
