"""Session registry for tracking active Claude Code sessions."""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional

from config import SESSION_TIMEOUT

# A bridge long-polls about every 25 s; three missed polls means it's gone.
BRIDGE_TIMEOUT = 90.0


def make_room_name(session_id: str) -> str:
    """Derive a LiveKit room name from a session ID (hash of CWD).

    Using session_id (a deterministic hash) guarantees each directory
    gets its own LiveKit room, even when display names collide
    (e.g. git worktrees of the same repo).
    """
    return f"vmux_{session_id}"


@dataclass
class Session:
    session_id: str
    name: str
    cwd: str
    dir_name: str
    ws: Optional[object] = None  # Reserved for future use
    created_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    connected_clients: dict[str, str] = field(default_factory=dict)  # client_id → device_name
    # True when vmuxd spawned the session in tmux (kill/restart/terminal
    # work); False for a Claude started by hand that the bridge plugin
    # connected.
    managed: bool = True
    # Live bridge plugin for this session (see bridge.py), or None for a
    # session only the daemon knows about.
    bridge_id: Optional[str] = None
    bridge_seen_at: float = 0.0
    # Latest facts the bridge reported: model, model options, usage.
    info: dict = field(default_factory=dict)

    @property
    def room_name(self) -> str:
        return make_room_name(self.session_id)

    @property
    def is_stale(self) -> bool:
        return time.time() - self.last_heartbeat > SESSION_TIMEOUT

    @property
    def has_bridge(self) -> bool:
        return self.bridge_id is not None and time.time() - self.bridge_seen_at < BRIDGE_TIMEOUT

    @property
    def capabilities(self) -> list[str]:
        """What this session can do, so clients show only working actions.

        Actions through the bridge need the plugin connected; the rest need
        the tmux pane vmuxd owns.
        """
        caps: list[str] = []
        if self.has_bridge:
            caps += ["prompt", "interrupt", "model", "effort", "compact", "clear", "answer"]
        if self.managed:
            caps += ["kill", "restart", "hard_interrupt", "terminal"]
            if not self.has_bridge:
                # Pre-bridge sessions still take the daemon's tmux paths.
                caps += ["prompt", "interrupt", "model", "effort", "compact", "clear", "answer"]
        return sorted(set(caps))

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "name": self.name,
            "cwd": self.cwd,
            "dir_name": self.dir_name,
            "room_name": self.room_name,
            "connected_clients": [
                {"client_id": cid, "device_name": dname}
                for cid, dname in self.connected_clients.items()
            ],
            "created_at": self.created_at,
            "last_heartbeat": self.last_heartbeat,
            "managed": self.managed,
            "bridge": self.has_bridge,
            "capabilities": self.capabilities,
        }


class SessionRegistry:
    def __init__(self):
        self._sessions: dict[str, Session] = {}
        self._lock = asyncio.Lock()

    async def register(self, session_id: str, name: str, cwd: str, dir_name: str, ws=None, managed: bool = True) -> tuple[Session, bool]:
        """Register a session. Returns (session, is_reconnect).

        If a session with this ID already exists, the old WebSocket is replaced
        and timestamps are reset — the session identity is preserved.
        """
        async with self._lock:
            old = self._sessions.get(session_id)
            is_reconnect = old is not None

            # Close the old WebSocket if it's still open
            if old and old.ws:
                try:
                    await old.ws.close()
                except Exception:
                    pass

            session = Session(
                session_id=session_id,
                name=name,
                cwd=cwd,
                dir_name=dir_name,
                ws=ws,
                managed=managed,
            )
            # Preserve connected clients and the bridge on reconnect
            if old:
                session.connected_clients = old.connected_clients
                session.bridge_id = old.bridge_id
                session.bridge_seen_at = old.bridge_seen_at
                session.info = old.info
            self._sessions[session_id] = session
            return session, is_reconnect

    async def unregister(self, session_id: str):
        async with self._lock:
            session = self._sessions.pop(session_id, None)
            if session:
                session.connected_clients.clear()

    async def heartbeat(self, session_id: str):
        async with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id].last_heartbeat = time.time()

    async def get(self, session_id: str) -> Optional[Session]:
        return self._sessions.get(session_id)

    async def rename(self, session_id: str, name: str) -> bool:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session:
                session.name = name
                return True
            return False

    async def list_sessions(self) -> list[dict]:
        await self._prune_stale()
        return [s.to_dict() for s in self._sessions.values()]

    async def connect_client(self, session_id: str, client_id: str, device_name: str = "Unknown") -> bool:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session:
                session.connected_clients[client_id] = device_name
                return True
            return False

    async def disconnect_client(self, session_id: str, client_id: Optional[str] = None):
        async with self._lock:
            session = self._sessions.get(session_id)
            if session:
                if client_id:
                    session.connected_clients.pop(client_id, None)
                else:
                    session.connected_clients.clear()

    async def _prune_stale(self):
        async with self._lock:
            stale = [sid for sid, s in self._sessions.items() if s.is_stale and not s.has_bridge]
            for sid in stale:
                session = self._sessions.pop(sid, None)
                if session:
                    session.connected_clients.clear()
