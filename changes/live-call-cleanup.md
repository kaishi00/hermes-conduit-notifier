### Fixes

- A guest's Live call that Hermes couldn't hold on to is closed with the key it was made with, also when the bot's key was changed right after.
- On a Live call, a bot's reply is no longer left unread when it's worded like the "couldn't start" notice, and a request that got through is no longer corrected when nothing had said it failed.
- A Watch call on Nous credits that reconnects just as its time limit runs out no longer counts as another of the day's calls.
- A Watch call's second try to connect is no longer refused at the day's limit because the first try was still being closed.
