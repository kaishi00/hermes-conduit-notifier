### Fixes

- A workstream waiting on a background job no longer reports itself finished when it's asked something meanwhile
  and answers that it's still working. Its Bot Chat hears once, when the job is done.
- An interactive card that fails with an enormous error no longer copies all of it out of the card, which could stop
  the other cards in the app too.
