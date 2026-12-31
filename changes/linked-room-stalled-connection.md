### Fixes

- Seating a group chat's member from another machine, or deleting that group
  chat, no longer fails because one connection to the machine stalled: it's
  tried again. If the machine still can't be reached, the error says what
  stopped (the sign-in, the address, the live connection or the request) and
  after how long, instead of only "unreachable". Needs Hermes v1.1.2 or later.
