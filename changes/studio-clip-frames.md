### Fixes

- Conduit Studio: bots could name a clip's frames at the Cut's rate or counted from 1, so the frame they meant wasn't the one the user saw in Studio's Shelf. The `conduit_studio` tool now says a clip's frames count from 0 at its own rate, and that `find` gives that rate.
