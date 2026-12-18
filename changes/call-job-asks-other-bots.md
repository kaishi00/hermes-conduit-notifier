### Fixes

- A call from a long Bot Chat that asks another bot for help no longer goes nowhere: its side chat was told
  its coordinator would ask for it, but no coordinator hears from it. It now does the work itself, asks you
  when it needs to, and reaches other bots with message_agent, as the bot's other chats do (issue 1701).
