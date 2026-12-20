### Fixes

- A guest fetching a file no longer waits for its timeout and resends when the host can't read its guest records: it is refused as unavailable instead.
