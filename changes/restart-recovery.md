### Fixes

- After Hermes restarted, a workstream that was waiting for a background job could wait forever, because the job had ended with the old Hermes and nobody told it. It now goes on by itself, checks where things stand and starts again only what's still needed.
- Restart Now in Conduit no longer leaves running workstreams stopped as if you had stopped them. They continue after the restart, or ask first when a step may have been cut off halfway.
- Jobs that Hermes ends while it shuts down are no longer reported as failed, and an update caught by the shutdown is sent afterwards.
