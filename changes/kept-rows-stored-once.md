### Fixes

- With a context engine such as LCM-X, each compaction stored another copy of every message it kept, so a busy Bot Chat could take 20 seconds to open. A kept message now gets one stored copy, not one per compaction. Copies already stored stay, so a chat that is already slow doesn't get faster by itself.
