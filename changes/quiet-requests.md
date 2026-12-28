### Fixes

- A bot now notices when work it asked another bot for has gone quiet. After
  half an hour with nothing working on it (four hours when that can't be
  told, as for a bot on your other Hermes), it's woken to find out where the
  work stands, without sending the work again. If that changes nothing, you
  get one notification.
- An answer from another bot that was lost when Hermes stopped at the wrong
  moment now reaches the bot that asked, instead of leaving it waiting for
  good.
