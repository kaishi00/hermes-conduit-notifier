### Fixes

- A guest's Allow or Deny reaches the bot again: on current Hermes every answer was refused, and the guest's reply hung until it timed out.
- In a Shared chat, a guest's message waiting behind your turn no longer blocks your bot's tools or hides your own approval alert, and the bot no longer carries out your message again in the guest's reply.
- A gateway restart during a guest's reply no longer blocks that chat until you discard the lost turn: the guest can retry, and the next message goes through.
