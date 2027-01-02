### Fixes

- In Local Live calls, interrupting an answer mid-stream no longer reorders conversation history, leaks a cancelled turn's transcription into the next turn, or replays stale MiniCPM audio deltas after barge-in, and clearing the audio buffer now discards buffered audio before the next turn.

### New and improved

- Local Live video frames now accept optional annotation flags and captions so frozen or marked frames carry a focused cue into multimodal turns, history, and MiniCPM sessions.
- Local Live now keeps a bounded, redacted visual memory rollup of pinned and annotated frames in the call's context, cleared immediately when live video is revoked.
