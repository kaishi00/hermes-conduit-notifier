### Fixes

- In a film that lives on your Hermes host, a sound under the Cut could start a
  fraction of a frame early. It now starts exactly where it was placed.
- In such a film, a sound changed while the Cut was being made is always the one
  you hear, and a bot looking at a trimmed scene is told the length it really has.

### New and improved

- Films that live on your Hermes host prepare each clip once, however many scenes
  show it, so a Cut made of several stretches of the same footage is ready much
  sooner.
