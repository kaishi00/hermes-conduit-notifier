### Fixes

- An answer or close from your other Hermes no longer gets lost when this Hermes can't read its Links file for a
  few seconds: it waits for the next pass instead of being dropped after three tries.
- A bot's answer to your other Hermes, sent again while the old one was being reported as undelivered, now goes
  out instead of being removed with the old one, and the other Hermes no longer hears that the old one was lost.
