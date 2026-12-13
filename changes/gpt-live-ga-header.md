### Fixes

- GPT-Live's fallback to Codex's GA endpoint no longer sends the `OpenAI-Alpha` header, which GA rejects with a 400. An account that GA serves is no longer told that ChatGPT doesn't offer GPT-Live.
