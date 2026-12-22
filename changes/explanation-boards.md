### Fixes

- A Conduit chat Hermes runs as a local session with the default `cli`
  source lost its board rule and Conduit reply-source classification; the
  Conduit turn-surface report now outranks the `cli` label.

### New and improved

- `conduit_show`, the drawing-boards skill and the board rule now tell
  Hermes to draw a board proactively when a visual helps explain
  architecture, workflows or UI states, keeping the substantive explanation
  in the reply alongside the board.
