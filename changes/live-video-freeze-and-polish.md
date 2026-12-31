### Fixes

- Local Live fast-model requests now retry once after 300 ms on transient HTTP `502` responses, log redacted `400` error snippets when falling back from reasoning/multimodal/tools, and canonicalize JSON key order when deduplicating repeated tool calls within a turn.
