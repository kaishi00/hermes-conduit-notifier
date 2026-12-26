### Fixes

- A Watch call on Nous credits that has to connect a second way counts as one of the day's calls, not two, and so does a call whose start timed out.
- A Watch call on Nous credits can no longer open again for a moment when its time limit runs out while it reconnects.
- A guest's Live call left open by a crash is closed at OpenAI even when the bot's voice has moved to another service since.
- A guest's Live call that OpenAI made but that couldn't start is closed at once, not left to run out.
- When a guest's request reaches a Live call late, the voice says it is running after all, before it reads the answer.
