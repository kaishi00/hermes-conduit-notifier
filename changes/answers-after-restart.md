### Fixes

- When Hermes stopped just as one bot answered another, the request could show as done while the work waiting on it never
  got the answer. The answer now arrives after the restart, once. The same goes for a request that was closed or refused.
