### Fixes

- In Conduit Studio, approving reference stills or a finished master no longer counts them as footage to insert into the Cut; shelf slots take an editorial role (reference, source, overlay, audio, review, master) and bots can classify an existing slot without changing its approval.
- Start here names a shelf slot and its version instead of a hash filename, and the Shelf's Waiting count no longer treats technical inputs (sources, overlays, sounds) as review requests.

### New and improved

- In Conduit Studio, a bot can link Board beats to source-range scenes in one transaction with a dry-run difference, read the Stage's selected scene with `stage_state`, and look at scene-local frames with `frames scene=… frame=…`.
- In Conduit Studio, when footage exists and no Cut is made yet, bots are told to offer "Build editable draft" or "Shelf comparison only" instead of deriving a timeline from every approved file.
