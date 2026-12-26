### Security

- When the plugin's check of a past-chat search takes too long, the search now fails instead of reaching the bot
  unchecked, where a guest's private chats or a shared room could show up in it.

### Fixes

- One slow moment in the plugin no longer slows every step a bot takes for the next minute, or notes steps and
  questions that Hermes had already turned away. A check at the start of a turn can no longer hold it for good.
