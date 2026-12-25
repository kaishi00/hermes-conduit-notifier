"""What waits in a busy Hermes gets its turn sooner.

Python runs one thread at a time, and a thread that wants a turn waits until the running one stops, or for
Python's switch interval, 5 ms unless a program changes it. SQLite gives its turn up at every query and every
row it reads, so while another thread computes (an agent being built, a tool's big answer parsed), a chat's page of
120 rows waits more than a hundred times: a read of 15 ms took 3.3 s beside one busy thread, 0.6 s at 1 ms
(2026-12-25). The chats, the lists and the sockets the apps wait on are all made of such reads.

Python hands over that much more often only while threads compete, which costs the busy ones a few percent. Hermes
does the same around its own MCP discovery (hermes_cli/mcp_startup.py, at 0.5 ms), and puts back the interval it
found: one that began before the plugin loaded brings the 5 ms back, so Conduit's requests set it again.

It stays when the plugin unloads: other profiles' loads share the process, and it changes nothing but who waits.
"""

from __future__ import annotations

import sys

INTERVAL_S = 0.001


def shorten() -> None:
    """Never lengthens an interval someone set shorter still."""
    if sys.getswitchinterval() > INTERVAL_S:
        sys.setswitchinterval(INTERVAL_S)
