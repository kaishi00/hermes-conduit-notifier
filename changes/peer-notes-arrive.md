### Fixes

- When one workstream reports to several others, all of them now hear what
  matters to them. Without this, three or four reports could use up the hour,
  and a later warning, even an urgent one, was dropped.
- A workstream's note to one other workstream now goes out together with the
  rest of its report, and says why if it can't. Without this it was refused, and
  often sent to all of them instead.
- A bot's updates about its workstreams list each finding once. Without this,
  a finding passed to five workstreams appeared six times and pushed others out.
- A busy workstream sees every note waiting for it, not only the newest eight.
