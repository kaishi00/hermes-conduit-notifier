### Fixes

- Finish Update asked from a bot other than the one the dashboard started
  with now restarts the dashboard and tells that bot how it went. Before, the
  update ran in that bot's plugin host, which restarts nothing, so after
  Hermes 1.0.4's nightly plugin update the dashboard kept running the old
  plugin until it was restarted by hand.
- On Hermes 1.0.4, Finish Update no longer reads as failed halfway through
  (with a push saying so) when Hermes loads the new plugin into the running
  dashboard; the update carries on to the end.
- After Hermes 1.0.4 loads an updated plugin into the running dashboard,
  Studio's video engine and the Desktop chats watch move to the new version
  instead of the old one running on beside it.
