### Fixes

- A workstream whose background job finished without its notice arriving no longer sits there marked blocked. It's told
  once and goes on, also when a Hermes restart ended the job while its card said the bot still had to check it.
- A workstream that says how things stand while its background job still runs shows as waiting, not as something the bot
  has to check. The bot still hears what it said.
- Giving a workstream a new title no longer gets its next waits refused.
- A bot no longer starts more workstreams than its limit because some that wait on their own jobs weren't counted.

### New and improved

- Conduit can show how much more a bot can take on: how many workstreams are working, how many wait and go on by
  themselves, and how many more it could start now, by the same count that lets one start. Conduit apps that show it say
  so in the Work panel; bots see it too.
