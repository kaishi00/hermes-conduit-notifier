### Fixes

- An update no longer says it's done while a second Hermes dashboard on the host still runs the old plugin (a
  gateway with the Webapp on and a `hermes dashboard` beside it, as in Hermes' Docker image). It restarts that
  dashboard too and waits until both run the new version. The update that brings this fix can't do it yet: if a
  second dashboard is left, it says so, and you restart that one by hand once.
