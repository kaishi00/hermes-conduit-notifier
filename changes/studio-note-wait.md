### Fixes

- Conduit Studio: a Bot Chat note from Studio could hold the request for as long as a running turn took, and a Hermes that can't look up its Bot Chat answered with an error page. It now waits at most 10 seconds, and any failure answers briefly so Studio tries again later.
