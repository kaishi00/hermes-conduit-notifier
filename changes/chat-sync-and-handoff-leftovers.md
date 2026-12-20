### Fixes

- A draft at the host's chat-sync size limit is now refused instead of being
  accepted and then dropped, and a sync that changes nothing clears expired
  cleared-draft markers from the file.
- The chat-sync snapshot now names the device that sent each draft and star
  (`by_name`) instead of discarding the device name.
- A handoff that the recipient's bot acknowledged is no longer marked
  uncertain when the sender's wake call times out afterwards.
