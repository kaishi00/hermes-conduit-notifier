### Security

- A guest's limits now hold while Hermes reloads its plugins. For about a second after a start, or when a plugin was added, updated or turned on, nothing checked a guest's tool calls, so one could run a command you hadn't allowed them.
- Only the guest can answer an approval in their reply. Before, anyone with the chat open could.

### Fixes

- A Shared guest can reply in a chat you started: on Hermes 1.0 and later they could read it, but every reply failed. Their messages keep their own limits there, never yours: only the tools you chose for guests, and approvals go to them alone.
