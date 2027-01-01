"""Command queues for the in-session bridge plugin (hooks/bridge/).

Each Claude session running the voice-multiplexer plugin has a bridge: a
hooks module inside Claude Code that posts what happens in the session to
/api/bridge/{id}/events and long-polls /api/bridge/{id}/commands for what the
relay wants done there (a prompt, a slash command, an answer to a question).

This module holds the relay→plugin side: one ordered queue per session,
numbered so a poll that races a reconnect never loses or repeats a command.
The plugin passes back the last number it ran as `after`.
"""

import asyncio
import time
from dataclasses import dataclass, field

# Commands older than this are dropped even if no poll acknowledged them, so
# a bridge that went away can't leave a backlog that replays days later.
COMMAND_TTL_S = 120.0
# How long one poll waits for a command before answering empty.
POLL_TIMEOUT_S = 25.0


@dataclass
class _Queue:
    bridge_id: str
    next_seq: int = 1
    items: list[tuple[int, float, dict]] = field(default_factory=list)
    wake: asyncio.Event = field(default_factory=asyncio.Event)


class BridgeHub:
    def __init__(self):
        self._queues: dict[str, _Queue] = {}

    def attach(self, session_id: str, bridge_id: str) -> bool:
        """Bind a session's queue to a bridge. Returns True if the queue is new
        (numbering starts over), False if this bridge already had it.

        A new bridge (Claude restarted, or a second Claude in the same folder
        took over) starts a fresh queue: commands meant for the old process
        are not replayed into the new one.
        """
        old = self._queues.get(session_id)
        if old and old.bridge_id == bridge_id:
            return False
        if old:
            old.items.clear()
            old.wake.set()  # end the old bridge's poll; it will see it's superseded
        self._queues[session_id] = _Queue(bridge_id=bridge_id)
        return True

    def detach(self, session_id: str, bridge_id: str) -> None:
        q = self._queues.get(session_id)
        if q and q.bridge_id == bridge_id:
            self._queues.pop(session_id, None)
            q.wake.set()

    def bridge_id(self, session_id: str) -> str | None:
        q = self._queues.get(session_id)
        return q.bridge_id if q else None

    def send(self, session_id: str, command: dict) -> bool:
        """Queue a command for the session's bridge. False when none is attached."""
        q = self._queues.get(session_id)
        if q is None:
            return False
        q.items.append((q.next_seq, time.time(), command))
        q.next_seq += 1
        q.wake.set()
        return True

    async def poll(self, session_id: str, bridge_id: str, after: int,
                   timeout: float = POLL_TIMEOUT_S) -> dict:
        """Wait for commands numbered above `after`.

        Returns {"commands": [{seq, ...command}], "superseded": bool,
        "reregister": bool}.  `reregister` means the relay doesn't know this
        bridge (it restarted); `superseded` means another bridge took over.
        """
        deadline = time.monotonic() + timeout
        while True:
            q = self._queues.get(session_id)
            if q is None:
                return {"commands": [], "superseded": False, "reregister": True}
            if q.bridge_id != bridge_id:
                return {"commands": [], "superseded": True}
            now = time.time()
            # Acknowledged or expired commands go.
            q.items = [(s, t, c) for (s, t, c) in q.items if s > after and now - t < COMMAND_TTL_S]
            if q.items:
                return {
                    "commands": [{"seq": s, **c} for (s, _t, c) in q.items],
                    "superseded": False,
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"commands": [], "superseded": False}
            q.wake.clear()
            try:
                await asyncio.wait_for(q.wake.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return {"commands": [], "superseded": False}
