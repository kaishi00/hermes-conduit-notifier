### Fixes

- With a context engine such as LCM-X, each compaction stored another copy of every message it kept, so a busy Bot Chat could take 20 seconds to open. Kept messages are now stored once. Copies already stored stay, so a chat that is already slow doesn't get faster by itself.
