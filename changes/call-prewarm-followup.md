### Fixes
- A call's speech-server warm-up through a proxy now refuses a name this host resolves to a cloud metadata address, as the live voice does, and the log says when the server answered with a redirect it didn't follow.
