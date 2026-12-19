### Fixes

- When nobody answered the allow ask before a bot's first click it was told to confirm, the bot was told it
  wasn't known whether the click ran, and captured to check, which asked again. It's now told to have you
  allow it, as for any first action, and an allow ask turned down on the phone is a no, not another ask.
