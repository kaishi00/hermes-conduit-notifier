### Fixes

- Linked Rooms and Links make far fewer connections and DNS lookups to the rooms mailbox.
- A send with no Idempotency-Key that finds its kept connection closed is no longer sent again, so a mailbox can't store it twice.
