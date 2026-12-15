### Fixes

- A scheduled job that reports back into the chat it was set up in could push twice when Hermes
  reported its run twice.
- A job you asked to be called about could call to say it stopped when Hermes closed its run's chat
  right after it finished.
- A Bot Chat's work update could carry the same line twice when another bot's plugins reloaded as
  that bot handed the line on.
