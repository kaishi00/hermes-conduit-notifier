### Fixes

- A computer ringing for a call asks the relay how it settled once, and only
  while the call can still be answered: a relay that refuses or limits the
  read isn't asked again on every check for rings.
