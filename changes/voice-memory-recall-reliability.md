### Fixes

- GPT-Live voice memory recalls no longer miss their 750 ms deadline by default with a remote Hindsight reranker: the deadline is now configurable up to 2,000 ms (`voice_recall_timeout_ms`), late results are kept for the next turn of the same call, and a concurrent Hermes turn recall waits briefly so both no longer contend for the reranker.
