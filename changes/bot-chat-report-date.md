### Fixes

- A bot whose Bot Chat gets cron reports that just show no longer looks days
  stale in the Bots list: each report moves the chat's date, and the line under
  the bot's name shows the report, by its job's name, rather than an old reply
  or "You: …".
