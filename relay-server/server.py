#!/usr/bin/env python3
"""Claude Voice Multiplexer - Relay Server

Bridges web clients (phone/browser) with Claude Code sessions via:
- SSE/MCP for Claude Code session registration and tool relay
- WebSocket for web client events and session switching
- REST API for session listing and LiveKit token generation
- LiveKit agent for audio I/O with Whisper STT and Kokoro TTS
"""

import asyncio
import gc
import hashlib
import json
import os
import resource
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

# Raise file descriptor limit — launchd defaults to 256 which is too low
# for a server managing multiple SSE connections and LiveKit rooms.
try:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = min(hard, 65536) if hard != resource.RLIM_INFINITY else 65536
    if soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
except (ValueError, OSError):
    pass

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Response, Cookie, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config import RELAY_HOST, RELAY_PORT, LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, AUTH_ENABLED, WHISPER_URL, KOKORO_URL, DAEMON_SECRET, ANTHROPIC_API_KEY, ANTHROPIC_API_URL
import auth
from registry import SessionRegistry
from bridge import BridgeHub
from livekit_agent import RelayAgent
import media
from metadata_store import MetadataStore
import mcp_tools
from transcript_buffer import MAX_TRANSCRIPT_BUFFER, buffer_entry
from origin_check import OriginCheckMiddleware, parse_allowed_origins
import log_redact
from phonemes import phonemizer
from config import ALLOWED_ORIGINS

registry = SessionRegistry()
metadata_store = MetadataStore()

# Tune GC thresholds for a long-running process with heavy numpy usage.
# Default (700, 10, 10) means gen2 runs rarely — circular refs from LiveKit
# rooms and numpy arrays accumulate.  Lower gen2 threshold = more frequent
# full collections = less memory bloat over time.
gc.set_threshold(700, 10, 5)

# --- Shared HTTP client ---
# Single httpx.AsyncClient reused for ALL outbound HTTP requests in the relay
# server process. This prevents fd leaks from per-request connection pool churn.
# Initialized in lifespan(), closed on shutdown.
import httpx as _httpx

_http_client: Optional[_httpx.AsyncClient] = None


def get_http_client() -> _httpx.AsyncClient:
    """Get the shared httpx client. Raises if called before lifespan init."""
    if _http_client is None:
        raise RuntimeError("HTTP client not initialized (server not started)")
    return _http_client


# --- Dynamic Kokoro voice loading ---
# Fetches available voices from Kokoro's API and derives metadata (name, language,
# gender) from the voice ID prefix convention. Cached with a TTL to avoid hitting
# Kokoro on every settings request.

_VOICE_PREFIX_MAP = {
    "a": ("en-US", {
        "f": "F", "m": "M",
    }),
    "b": ("en-GB", {
        "f": "F", "m": "M",
    }),
    "e": ("es", {
        "f": "F", "m": "M",
    }),
    "f": ("fr", {
        "f": "F",
    }),
    "h": ("hi", {
        "f": "F", "m": "M",
    }),
    "i": ("it", {
        "f": "F", "m": "M",
    }),
    "j": ("ja", {
        "f": "F", "m": "M",
    }),
    "p": ("pt", {
        "f": "F", "m": "M",
    }),
    "z": ("zh", {
        "f": "F", "m": "M",
    }),
}

# Known custom voices that don't follow standard naming — override display names
_CUSTOM_VOICE_NAMES = {
    "af_kate_reading": "Kate Reading",
    "am_michael_kramer": "Michael Kramer",
}

_voices_cache: list[dict] | None = None
_voices_cache_ts: float = 0.0
_VOICES_CACHE_TTL = 300  # 5 minutes


def _parse_voice_id(voice_id: str) -> dict | None:
    """Parse a Kokoro voice ID into a structured dict.

    Voice IDs follow the convention: {lang_prefix}{gender_prefix}_{name}
    e.g. af_bella → American English, Female, "Bella"

    Returns None for unrecognized or legacy (v0) voices.
    """
    # Skip legacy v0 voices
    if "_v0" in voice_id:
        return None

    if len(voice_id) < 3 or voice_id[2] != "_":
        return None

    lang_char = voice_id[0]
    gender_char = voice_id[1]
    raw_name = voice_id[3:]

    lang_info = _VOICE_PREFIX_MAP.get(lang_char)
    if not lang_info:
        return None

    lang, genders = lang_info
    gender = genders.get(gender_char)
    if not gender:
        return None

    # Use custom display name if available, otherwise derive from ID
    if voice_id in _CUSTOM_VOICE_NAMES:
        display_name = _CUSTOM_VOICE_NAMES[voice_id]
    else:
        display_name = raw_name.replace("_", " ").title()

    return {"id": voice_id, "name": display_name, "lang": lang, "gender": gender}


async def _fetch_kokoro_voices() -> list[dict]:
    """Fetch and parse available voices from Kokoro's API with caching."""
    global _voices_cache, _voices_cache_ts

    now = time.time()
    if _voices_cache is not None and (now - _voices_cache_ts) < _VOICES_CACHE_TTL:
        return _voices_cache

    try:
        client = get_http_client()
        resp = await client.get(f"{KOKORO_URL}/audio/voices", timeout=5.0)
        resp.raise_for_status()
        raw_ids = resp.json().get("voices", [])
    except Exception as e:
        print(f"[server] Failed to fetch Kokoro voices: {e}")
        # Return cached data if available, even if stale
        if _voices_cache is not None:
            return _voices_cache
        return []

    voices = []
    for vid in raw_ids:
        parsed = _parse_voice_id(vid)
        if parsed:
            voices.append(parsed)

    _voices_cache = voices
    _voices_cache_ts = now
    print(f"[server] Loaded {len(voices)} voices from Kokoro (filtered from {len(raw_ids)} total)")
    return voices

# Track connected web clients
_clients: dict[str, WebSocket] = {}
# Clients that asked for binary TTS audio frames ({type: "audio_subscribe"}).
_audio_subscribers: set[str] = set()

# LiveKit agent (initialized on startup)
_agent: Optional[RelayAgent] = None

# Background task set — prevents fire-and-forget tasks from being GC'd before
# completion and ensures exceptions are logged rather than silently swallowed.
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> asyncio.Task:
    """Create a background task that self-removes on completion and logs exceptions."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _done_callback(t: asyncio.Task):
        _background_tasks.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc:
                print(f"[background-task] Exception: {exc}")

    task.add_done_callback(_done_callback)
    return task

# Transcript buffer per session (keyed by session_id)
# Holds the last N entries so reconnecting clients can catch up.
_transcript_buffers: dict[str, list[dict]] = {}  # session_id → [entry, ...]
_transcript_seq: dict[str, int] = {}  # session_id → next sequence number

# Per-session task lists (Claude's TaskCreate/TaskUpdate tool state mirrored
# via the TaskCreated / TaskUpdate hooks).  Keyed by session_id then task_id.
# Each entry: {task_id, subject, description, status, teammate, created_at,
# updated_at}.  Status is one of "pending" / "in_progress" / "completed".
_task_lists: dict[str, dict[str, dict]] = {}

# Per-session PR lists captured by the PostToolUse hook from Bash output.
# Keyed by session_id then pr_number (int).  Each entry:
# {pr_number, url, title, created_at}.  Detect-only: no CI status, no polling.
_pr_lists: dict[str, dict[int, dict]] = {}


# --- Auth helpers ---

def _is_daemon_request(request: Request) -> bool:
    """Check if request is from the vmux daemon (X-Daemon-Secret header)."""
    if not DAEMON_SECRET:
        return False
    return request.headers.get("X-Daemon-Secret") == DAEMON_SECRET


def _get_device(request: Request) -> Optional[dict]:
    """Extract and validate device from JWT.

    Checks (in order):
    1. Daemon secret header — grants full access, no device record needed
    2. Authorization: Bearer <jwt> header
    3. vmux_token cookie (legacy / WebSocket upgrade fallback)
    """
    if not AUTH_ENABLED:
        return {"device_id": "anonymous", "device_name": "anonymous"}
    if _is_daemon_request(request):
        return {"device_id": "daemon", "device_name": "vmuxd"}
    # Bearer header
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token:
            payload = auth.validate_token(token)
            if payload:
                return payload
    # Cookie fallback (backwards compat)
    token = request.cookies.get(auth.COOKIE_NAME)
    if not token:
        return None
    return auth.validate_token(token)


def _require_auth(request: Request, scope: str = auth.FULL_SCOPE) -> dict:
    """FastAPI-style auth check.  401 if not authenticated, 403 if the
    device's scope doesn't cover `scope` (default: full control, so anything
    not explicitly marked stays locked to full-access devices)."""
    device = _get_device(request)
    if not device:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not auth.scope_allows(device.get("scope"), scope):
        raise HTTPException(status_code=403, detail=f"Requires {scope} scope")
    if device["device_id"] not in ("anonymous", "daemon"):
        auth.update_last_seen(device["device_id"])
    return device


_TOKEN_SUBPROTOCOL_PREFIX = "vmux-token."


def _offered_token_protocol(ws: WebSocket) -> Optional[str]:
    """The `vmux-token.<jwt>` subprotocol the client offered, if any.

    Browsers can't set headers on a WebSocket, so SDK clients carry their
    token as a subprotocol.  The server must accept with that same protocol
    echoed back, or the browser drops the connection.
    """
    for proto in ws.headers.get("sec-websocket-protocol", "").split(","):
        proto = proto.strip()
        if proto.startswith(_TOKEN_SUBPROTOCOL_PREFIX):
            return proto
    return None


def _get_ws_device(ws: WebSocket) -> Optional[dict]:
    """Extract device from WebSocket upgrade.

    Checks (in order):
    1. `vmux-token.<jwt>` subprotocol (explicit token: SDK clients).  When one
       is offered it alone decides; an invalid one is rejected rather than
       falling back to a cookie for some other identity.
    2. vmux_token cookie (browser auto-sends cookies on WS upgrade)
    """
    if not AUTH_ENABLED:
        return {"device_id": "anonymous", "device_name": "anonymous"}
    proto = _offered_token_protocol(ws)
    if proto:
        return auth.validate_token(proto[len(_TOKEN_SUBPROTOCOL_PREFIX):])
    token = ws.cookies.get(auth.COOKIE_NAME)
    if token:
        return auth.validate_token(token)
    return None


async def _notify_client_status(session_id: str, state: str, activity: Optional[str] = None, *, disable_auto_listen: bool = False, agent_id: str = "", agent_type: str = "", tool_use_id: str = "", tool_name: str = ""):
    """Send agent status update to all web clients connected to a session."""
    session = await registry.get(session_id)
    if session and session.connected_clients:
        payload: dict = {
            "type": "agent_status",
            "state": state,
            "activity": activity,
            "timestamp": time.time(),
        }
        if disable_auto_listen:
            payload["disable_auto_listen"] = True
        if agent_id:
            payload["agent_id"] = agent_id
        if agent_type:
            payload["agent_type"] = agent_type
        if tool_use_id:
            payload["tool_use_id"] = tool_use_id
        if tool_name:
            payload["tool_name"] = tool_name
        msg = json.dumps(payload)
        for client_id in list(session.connected_clients):
            client_ws = _clients.get(client_id)
            if client_ws:
                try:
                    await client_ws.send_text(msg)
                except Exception:
                    pass


async def _notify_client_event(session_id: str, payload: dict):
    """Broadcast a generic JSON event to all web clients connected to a session.

    Used for ad-hoc messages from voice commands (e.g. session-switch
    requests) that don't fit the agent_status / transcript shapes.
    """
    session = await registry.get(session_id)
    if not session or not session.connected_clients:
        return
    msg = json.dumps(payload)
    for client_id in list(session.connected_clients):
        client_ws = _clients.get(client_id)
        if client_ws:
            try:
                await client_ws.send_text(msg)
            except Exception:
                pass


async def _notify_client_audio(session_id: str, frame: bytes):
    """Send a binary TTS audio frame to subscribed clients connected to a session."""
    session = await registry.get(session_id)
    if not session or not session.connected_clients:
        return
    for client_id in list(session.connected_clients):
        if client_id not in _audio_subscribers:
            continue
        client_ws = _clients.get(client_id)
        if client_ws:
            try:
                await client_ws.send_bytes(frame)
            except Exception:
                pass


async def _notify_client_transcript(session_id: str, speaker: str, text: str, **extra):
    """Send a transcript entry to all connected web clients.

    Transcripts are broadcast so clients can persist them even when
    they're viewing a different session.  Each entry is also buffered
    (up to MAX_TRANSCRIPT_BUFFER) so reconnecting clients can catch up.
    """
    session = await registry.get(session_id)
    if not session:
        return

    # Assign a sequence number and buffer the entry
    seq = _transcript_seq.get(session_id, 0)
    _transcript_seq[session_id] = seq + 1

    entry = {
        "type": "transcript",
        "speaker": speaker,
        "text": text,
        "session_id": session_id,
        "session_name": session.name,
        "seq": seq,
        "ts": time.time(),
        **extra,
    }

    # Don't buffer image entries — base64 data is large and images
    # don't need to be replayed to reconnecting clients.
    # Streamed deltas (same message_id) merge into one buffered entry; the
    # broadcast below still carries just the delta.
    if speaker != "image":
        _transcript_buffers[session_id] = buffer_entry(
            _transcript_buffers.setdefault(session_id, []), entry
        )

    msg = json.dumps(entry)
    if extra.get("agent_id") or extra.get("kind") or speaker == "activity":
        print(f"[DEBUG-bcast] speaker={speaker} agent_id={extra.get('agent_id')!r} kind={extra.get('kind')!r} text={text[:80]!r}", flush=True)
    for client_ws in list(_clients.values()):
        try:
            await client_ws.send_text(msg)
        except Exception:
            pass


async def _warmup_kokoro():
    """Send a tiny TTS request to Kokoro to prime the model, reducing first-response latency."""
    try:
        import audio as audio_pipeline
        await audio_pipeline.synthesize("ready", response_format="pcm")
        print("[server] Kokoro TTS warm-up complete")
    except Exception as e:
        print(f"[server] Kokoro TTS warm-up failed (non-fatal): {e}")


async def _periodic_session_resync():
    """Refresh the registry from the daemon on a schedule.

    Idle Claude Code sessions have nothing that naturally heartbeats
    them on the relay side — no MCP tool calls, no Stop hook firing —
    so `_prune_stale` removes them after SESSION_TIMEOUT (10 min).
    Re-running the sync every couple minutes keeps them alive as long
    as their tmux pane exists in the daemon's view.
    """
    while True:
        try:
            await asyncio.sleep(120)  # 2 minutes — well under SESSION_TIMEOUT
            result = await _daemon_ipc({"cmd": "list"})
            if not result.get("ok"):
                continue
            sessions = [
                s for s in (result.get("sessions") or [])
                if s.get("cwd") and s.get("status") != "spawning"
            ]
            for s in sessions:
                cwd = s["cwd"]
                session_id = s.get("relay_session_id") or hashlib.sha256(cwd.encode()).hexdigest()[:12]
                existing = await registry.get(session_id)
                if existing and existing.cwd == cwd:
                    # Already known — just refresh heartbeat.
                    await registry.heartbeat(session_id)
                    continue
                # Missing (pruned) or mismatched — re-register.
                name = s.get("session_name") or Path(cwd).name
                session, _is_reconnect = await registry.register(
                    session_id=session_id, name=name, cwd=cwd, dir_name=Path(cwd).name,
                )
                if _agent:
                    try:
                        await _agent.add_session(session_id, session.room_name)
                    except Exception:
                        pass
            # Broadcast so the web UI reflects the resync.
            await _broadcast_sessions()
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[server] periodic session resync error: {e}")


async def _sync_sessions_from_daemon():
    """Repopulate the in-memory registry from the daemon's known sessions.

    The daemon is the source of truth for which tmux sessions exist.
    The relay's registry is in-memory and wiped on restart — without
    this sync, a relay restart leaves the Stop/SessionStart hooks
    unable to find the session and voice breaks silently.

    Retries with backoff until the daemon is reachable AND reports at
    least one session.  The relay may start before the daemon, and the
    daemon takes a couple seconds to enumerate existing tmux sessions
    after it comes up.  This loop ends on first successful populate.
    """
    delays = [1.0, 2.0, 3.0, 5.0, 10.0, 10.0, 15.0, 30.0, 60.0]
    attempt = 0
    while True:
        attempt += 1
        # Wait before the next attempt — delay[0] gives the daemon a
        # head start on its initial tmux scan before the first try.
        await asyncio.sleep(delays[min(attempt - 1, len(delays) - 1)])

        result = await _daemon_ipc({"cmd": "list"})
        if not result.get("ok"):
            if attempt <= 3:
                print(f"[server] session sync attempt {attempt}: daemon unreachable, will retry")
            continue

        sessions = [
            s for s in (result.get("sessions") or [])
            if s.get("cwd") and s.get("status") != "spawning"
        ]
        if not sessions:
            if attempt <= 3:
                print(f"[server] session sync attempt {attempt}: no sessions yet, will retry")
            continue

        registered = 0
        for s in sessions:
            cwd = s["cwd"]
            session_id = s.get("relay_session_id") or hashlib.sha256(cwd.encode()).hexdigest()[:12]
            name = s.get("session_name") or Path(cwd).name
            dir_name = Path(cwd).name
            try:
                session, _is_reconnect = await registry.register(
                    session_id=session_id, name=name, cwd=cwd, dir_name=dir_name,
                )
                if _agent:
                    try:
                        await _agent.add_session(session_id, session.room_name)
                    except Exception as e:
                        print(f"[server] session sync: add_session failed for {session_id}: {e}")
                registered += 1
            except Exception as e:
                print(f"[server] session sync: register failed for {session_id}: {e}")

        print(f"[server] session sync: registered {registered} session(s) from daemon (attempt {attempt})")
        await _broadcast_sessions()
        return


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _agent, _http_client

    # uvicorn has configured its loggers by now; mask tokens in logged URLs.
    log_redact.install()

    # Initialize shared HTTP client — reused for ALL outbound requests.
    # Limits: 20 connections per host, 100 total. Keepalive reuses connections
    # instead of creating new TCP sockets per request.
    _http_client = _httpx.AsyncClient(
        timeout=_httpx.Timeout(10.0, connect=5.0),
        limits=_httpx.Limits(max_connections=100, max_keepalive_connections=20),
    )
    print("[server] Shared HTTP client initialized")

    # Share the client with the audio pipeline
    import audio as _audio_mod
    _audio_mod.set_http_client(_http_client)

    _agent = RelayAgent(registry, _broadcast_sessions, _notify_client_status, _notify_client_transcript, _notify_client_event, metadata_store=metadata_store, notify_client_audio_fn=_notify_client_audio, deliver_text_fn=_deliver_text)
    print("[server] Agent manager initialized (rooms created per session)")

    # Initialize MCP tools with relay server dependencies
    mcp_tools.init(
        registry=registry,
        get_agent=lambda: _agent,
        notify_transcript=_notify_client_transcript,
        notify_status=_notify_client_status,
        broadcast_sessions=_broadcast_sessions,
        mark_tts=lambda sid, txt: _last_tts.__setitem__(sid, (time.time(), txt)),
    )
    print("[server] MCP tools initialized (SSE endpoint at /mcp)")

    # Eagerly initialize metadata store DB connection at startup
    metadata_store._ensure_db()
    print("[server] Metadata store initialized")

    if AUTH_ENABLED:
        print("[server] Authentication enabled")
    else:
        print("[server] Authentication disabled (no AUTH_SECRET set)")

    # Start FD monitoring task
    _fd_monitor_task = asyncio.create_task(_fd_monitor_loop())

    # Start periodic memory cleanup task
    _mem_cleanup_task = asyncio.create_task(_memory_cleanup_loop())

    # Warm up Kokoro TTS in the background (non-blocking)
    _spawn_background(_warmup_kokoro())
    # Phonemes for speech events (optional; loads in the background).
    await phonemizer.start()

    # Resilience: repopulate the session registry from the daemon's known
    # sessions.  Runs once at boot to close the startup gap, then again
    # periodically so idle sessions don't get pruned while their tmux
    # pane still exists.  SESSION_TIMEOUT is 10 minutes, so re-syncing
    # every 2 minutes keeps the heartbeat fresh with headroom.
    _spawn_background(_sync_sessions_from_daemon())
    _spawn_background(_periodic_session_resync())

    yield
    _fd_monitor_task.cancel()
    _mem_cleanup_task.cancel()
    await phonemizer.stop()
    if _agent:
        await _agent.stop()
    await metadata_store.close()
    if _http_client:
        await _http_client.aclose()
        _http_client = None
        print("[server] Shared HTTP client closed")


def _get_open_fd_count() -> int:
    """Return the number of currently open file descriptors for this process."""
    try:
        return len(os.listdir(f"/dev/fd"))
    except OSError:
        # Fallback for systems without /dev/fd
        try:
            import subprocess
            result = subprocess.run(["lsof", "-p", str(os.getpid())], capture_output=True)
            return result.stdout.count(b"\n") - 1  # subtract header
        except Exception:
            return -1


async def _fd_monitor_loop():
    """Periodically log the open fd count so leaks are visible before they crash the process."""
    while True:
        try:
            await asyncio.sleep(60)
            fd_count = _get_open_fd_count()
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            print(f"[fd-monitor] open={fd_count} limit={soft}/{hard}")
            if fd_count > soft * 0.8:
                print(f"[fd-monitor] WARNING: fd usage at {fd_count}/{soft} ({fd_count/soft*100:.0f}%)")
        except asyncio.CancelledError:
            break
        except Exception:
            pass


async def _memory_cleanup_loop():
    """Periodically clean up stale data structures to prevent memory leaks.

    Runs every 2 minutes and:
    - Removes transcript buffers for sessions that no longer exist
    - Cleans up stale MCP connection mappings
    - Prunes stale auth rate-limit entries
    - Forces a full garbage collection (all generations) to reclaim circular refs
    - Logs RSS so memory growth is visible in logs
    """
    while True:
        try:
            await asyncio.sleep(120)  # 2 minutes (was 5m — tighter loop catches leaks faster)

            # Log current RSS for memory trending
            # Note: ru_maxrss on macOS reports PEAK RSS, not current.
            # Use ps to get actual current RSS.
            try:
                import subprocess as _sp
                _ps = _sp.run(
                    ["ps", "-o", "rss=", "-p", str(os.getpid())],
                    capture_output=True, text=True, timeout=5,
                )
                if _ps.returncode == 0 and _ps.stdout.strip():
                    rss_mb = int(_ps.stdout.strip()) / 1024
                    print(f"[mem-cleanup] RSS={rss_mb:.0f}MB (current)")
            except Exception:
                pass

            # Clean up transcript buffers and seq counters for dead sessions
            active_session_ids = {s["session_id"] for s in await registry.list_sessions()}

            stale_transcript_ids = [
                sid for sid in _transcript_buffers
                if sid not in active_session_ids
            ]
            for sid in stale_transcript_ids:
                _transcript_buffers.pop(sid, None)
                _transcript_seq.pop(sid, None)

            stale_task_ids = [
                sid for sid in _task_lists
                if sid not in active_session_ids
            ]
            for sid in stale_task_ids:
                _task_lists.pop(sid, None)

            stale_pr_ids = [
                sid for sid in _pr_lists
                if sid not in active_session_ids
            ]
            for sid in stale_pr_ids:
                _pr_lists.pop(sid, None)

            if stale_transcript_ids:
                print(f"[mem-cleanup] Removed {len(stale_transcript_ids)} stale transcript buffer(s)")

            # Clean up stale MCP connection maps
            stale_mcp = mcp_tools.cleanup_stale_connections(active_session_ids)
            if stale_mcp > 0:
                print(f"[mem-cleanup] Removed {stale_mcp} stale MCP connection mapping(s)")

            # Prune empty auth rate-limit entries
            auth.cleanup_stale_rate_limits()

            # Clean up stale LiveKit rooms that don't correspond to active sessions
            if _agent:
                stale_rooms = [
                    sid for sid in list(_agent._rooms.keys())
                    if sid not in active_session_ids
                ]
                for sid in stale_rooms:
                    try:
                        await _agent.remove_session(sid)
                        print(f"[mem-cleanup] Removed stale LiveKit room for session {sid}")
                    except Exception as e:
                        print(f"[mem-cleanup] Error removing stale room {sid}: {e}")

            # Force a FULL garbage collection (all 3 generations) to reclaim:
            # - Circular references from LiveKit Room <-> SessionRoom callbacks
            # - numpy array fragments
            # - Unreachable asyncio Task objects with retained frame chains
            gc.collect(0)
            gc.collect(1)
            collected = gc.collect(2)
            if collected > 50:
                print(f"[mem-cleanup] GC gen2 collected {collected} objects")

        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[mem-cleanup] Error: {e}")


app = FastAPI(title="Claude Voice Multiplexer", lifespan=lifespan)


# --- ASGI error resilience for fastmcp SSE disconnects ---
# Known fastmcp issue (jlowin/fastmcp#671): when an MCP SSE client
# disconnects, fastmcp/starlette may try to send a new HTTP response on a
# connection that already has SSE headers in flight.  This triggers a
# RuntimeError ("Expected ASGI message 'http.response.body', but got
# 'http.response.start'") which, if uncaught, crashes the entire uvicorn
# process.
#
# We defend in TWO layers:
# 1. _ASGIErrorGuard wraps sub-apps (e.g. the MCP mount) and catches errors
#    from within the app's own call tree.
# 2. _TopLevelASGIGuard wraps the ENTIRE FastAPI app so that any errors that
#    escape layer 1 (e.g. from starlette middleware cleanup or send-callback
#    chains) are still caught before reaching uvicorn.

import logging as _logging
_asgi_logger = _logging.getLogger("relay.asgi")


def _is_disconnect_error(exc: BaseException) -> bool:
    """Return True if *exc* is a benign MCP/SSE client disconnect."""
    try:
        from anyio import ClosedResourceError
    except ImportError:
        ClosedResourceError = None  # type: ignore[misc]

    if isinstance(exc, RuntimeError):
        msg = str(exc)
        if "Expected ASGI message" in msg or "Unexpected ASGI message" in msg:
            return True
    if ClosedResourceError and isinstance(exc, ClosedResourceError):
        return True
    return False


def _all_disconnect(group: BaseException) -> bool:
    """Return True if every leaf exception in *group* is a disconnect error."""
    if isinstance(group, BaseExceptionGroup):
        return all(_all_disconnect(e) for e in group.exceptions)
    return _is_disconnect_error(group)


class _ASGIErrorGuard:
    """ASGI middleware that catches errors from fastmcp SSE disconnects."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        try:
            await self._app(scope, receive, send)
        except BaseExceptionGroup as eg:
            if _all_disconnect(eg):
                _asgi_logger.warning(
                    "Suppressed MCP SSE disconnect ExceptionGroup (%d sub-exceptions)",
                    len(eg.exceptions),
                )
            else:
                raise
        except (RuntimeError, Exception) as e:
            if _is_disconnect_error(e):
                _asgi_logger.warning("Suppressed SSE disconnect error: %s", e)
            else:
                raise


class _TopLevelASGIGuard:
    """Outermost ASGI wrapper — catches any disconnect errors that escape
    the sub-app guard or starlette's own middleware cleanup.

    This is the last line of defense before uvicorn, which would otherwise
    treat uncaught RuntimeErrors as fatal and shut down the server process.
    """

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        try:
            await self._app(scope, receive, send)
        except BaseExceptionGroup as eg:
            if _all_disconnect(eg):
                _asgi_logger.warning(
                    "Top-level guard caught ExceptionGroup (%d sub-exceptions)",
                    len(eg.exceptions),
                )
            else:
                raise
        except (RuntimeError, Exception) as e:
            if _is_disconnect_error(e):
                _asgi_logger.warning("Top-level guard caught: %s", e)
            else:
                raise


app.mount("/mcp", _ASGIErrorGuard(mcp_tools.create_mcp_app()))


# --- Auth API ---

@app.get("/api/auth/status")
async def auth_status(request: Request):
    """Check if the current client is authenticated."""
    device = _get_device(request)
    return JSONResponse({
        "authenticated": device is not None,
        "auth_enabled": AUTH_ENABLED,
        "device": device,
    })


@app.post("/api/auth/pair")
async def pair_device(request: Request):
    """Pair a new device using a one-time code."""
    if not AUTH_ENABLED:
        return JSONResponse({"error": "Authentication is not enabled"}, status_code=400)

    client_ip = request.client.host if request.client else "unknown"
    if not auth.check_pair_rate_limit(client_ip):
        return JSONResponse({"error": "Too many pairing attempts. Try again later."}, status_code=429)

    body = await request.json()
    code = body.get("code", "").strip()
    device_name = body.get("device_name", "Unknown Device").strip()
    try:
        # Optional: a client can ask for less than full access ("listen"/"speak").
        scope = auth.normalize_scope(body.get("scope"))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    if not code:
        return JSONResponse({"error": "Code is required"}, status_code=400)

    if not auth.validate_pair_code(code):
        return JSONResponse({"error": "Invalid or expired code"}, status_code=403)

    device_id = uuid.uuid4().hex
    auth.register_device(device_id, device_name, scope)
    token = auth.issue_token(device_id, device_name, scope)

    # Return token in body so web app can store it for Authorization: Bearer header.
    # Also set cookie for WebSocket handshake auth (browsers auto-send cookies).
    response = JSONResponse({
        "success": True,
        "device_id": device_id,
        "device_name": device_name,
        "scope": scope or auth.FULL_SCOPE,
        "token": token,
    })
    if scope:
        # Limited (SDK) devices authenticate explicitly; never replace the
        # browser's full-access cookie with a narrower one.
        return response
    response.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        max_age=auth.AUTH_TOKEN_TTL_DAYS * 86400,
        httponly=True,
        samesite="lax",
    )
    return response


@app.post("/api/auth/code")
async def generate_code(request: Request):
    """Generate a pairing code (requires existing auth)."""
    _require_auth(request)
    code = auth.generate_pair_code()
    return JSONResponse({"code": code, "expires_in": auth.CODE_TTL_S})


@app.post("/api/auth/session-code")
async def generate_session_code(request: Request):
    """Generate a pairing code for MCP sessions (localhost only).

    Restricted to loopback addresses to prevent remote code generation
    when the relay server is exposed via a tunnel.
    """
    if not AUTH_ENABLED:
        return JSONResponse({"error": "Authentication is not enabled"}, status_code=400)
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Code generation is only available from localhost")
    code = auth.generate_pair_code()
    return JSONResponse({"code": code, "expires_in": auth.CODE_TTL_S})


@app.get("/api/auth/devices")
async def get_devices(request: Request):
    """List all authorized devices."""
    _require_auth(request)
    return JSONResponse({"devices": auth.list_devices()})


@app.delete("/api/auth/devices/{device_id}")
async def delete_device(device_id: str, request: Request):
    """Revoke a device's authorization."""
    _require_auth(request)
    if auth.revoke_device(device_id):
        return JSONResponse({"success": True})
    return JSONResponse({"error": "Device not found"}, status_code=404)


# --- REST API ---

@app.get("/api/health")
async def health_check(request: Request):
    """Check the health of all backend services."""
    _require_auth(request, "listen")

    async def check_service(url: str) -> bool:
        try:
            client = get_http_client()
            resp = await client.get(url, timeout=3.0)
            return resp.status_code < 500
        except Exception:
            return False

    # Derive base URLs from config (strip /v1 suffix)
    whisper_base = WHISPER_URL.rsplit("/v1", 1)[0]
    kokoro_base = KOKORO_URL.rsplit("/v1", 1)[0]
    livekit_http = LIVEKIT_URL.replace("ws://", "http://").replace("wss://", "https://")

    whisper_ok, kokoro_ok, livekit_ok = await asyncio.gather(
        check_service(f"{whisper_base}/"),
        check_service(f"{kokoro_base}/health"),
        check_service(livekit_http),
    )

    version = "unknown"
    version_file = Path(__file__).resolve().parent.parent / "daemon" / "VERSION"
    if version_file.exists():
        version = version_file.read_text().strip()

    return JSONResponse({
        "whisper": {"status": "ok" if whisper_ok else "down", "url": whisper_base},
        "kokoro": {"status": "ok" if kokoro_ok else "down", "url": kokoro_base},
        "livekit": {"status": "ok" if livekit_ok else "down", "url": LIVEKIT_URL},
        "relay": {"status": "ok"},
        "version": version,
    })


@app.get("/api/diagnostics")
async def diagnostics(request: Request):
    """Return process-level resource diagnostics (fd count, memory, connections)."""
    _require_auth(request)
    fd_count = _get_open_fd_count()
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    session_count = len(await registry.list_sessions())
    client_count = len(_clients)
    room_count = len(_agent._rooms) if _agent else 0
    # Safely probe httpx connection pool size
    pool_info = None
    if _http_client:
        try:
            pool = _http_client._transport._pool
            pool_info = {"connections_in_pool": len(pool.connections)}
        except Exception:
            pool_info = {"connections_in_pool": "unknown"}

    # Get current RSS (not peak) via ps
    rss_mb = None
    try:
        import subprocess as _sp
        _ps = _sp.run(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],
            capture_output=True, text=True, timeout=5,
        )
        if _ps.returncode == 0 and _ps.stdout.strip():
            rss_mb = int(_ps.stdout.strip()) / 1024
    except Exception:
        pass

    # Count background tasks
    bg_task_count = len(_background_tasks)

    return JSONResponse({
        "fds": {"open": fd_count, "soft_limit": soft, "hard_limit": hard},
        "rss_mb": rss_mb,
        "sessions": session_count,
        "web_clients": client_count,
        "livekit_rooms": room_count,
        "background_tasks": bg_task_count,
        "http_client_pool": pool_info,
    })


@app.get("/api/settings")
async def get_settings(request: Request):
    """Get current configurable settings."""
    _require_auth(request)
    from config import get_setting
    voices = await _fetch_kokoro_voices()
    return JSONResponse({
        "kokoro_voice": get_setting("kokoro_voice"),
        "kokoro_speed": get_setting("kokoro_speed"),
        "vad_aggressiveness": get_setting("vad_aggressiveness"),
        "silence_threshold_ms": get_setting("silence_threshold_ms"),
        "min_speech_duration_s": get_setting("min_speech_duration_s"),
        "available_voices": voices,
    })


@app.patch("/api/settings")
async def update_settings(request: Request):
    """Update settings. Changes take effect immediately and are persisted to env file."""
    _require_auth(request)
    body = await request.json()
    from config import update_setting, get_setting, _persist_settings

    updated = {}
    if "kokoro_voice" in body:
        update_setting("kokoro_voice", body["kokoro_voice"])
        updated["kokoro_voice"] = body["kokoro_voice"]
    if "kokoro_speed" in body:
        speed = float(body["kokoro_speed"])
        update_setting("kokoro_speed", speed)
        updated["kokoro_speed"] = speed
    if "vad_aggressiveness" in body:
        val = int(body["vad_aggressiveness"])
        val = max(0, min(3, val))  # clamp to 0-3
        update_setting("vad_aggressiveness", val)
        updated["vad_aggressiveness"] = val
    if "silence_threshold_ms" in body:
        val = int(body["silence_threshold_ms"])
        val = max(0, val)
        update_setting("silence_threshold_ms", val)
        updated["silence_threshold_ms"] = val
    if "min_speech_duration_s" in body:
        val = float(body["min_speech_duration_s"])
        val = max(0.0, val)
        update_setting("min_speech_duration_s", val)
        updated["min_speech_duration_s"] = val

    if updated:
        _persist_settings()

    return JSONResponse({"ok": True, "updated": updated})


@app.get("/api/services")
async def list_services(request: Request):
    """List managed services and their status via daemon IPC."""
    _require_auth(request)
    result = await _daemon_ipc({"cmd": "status"})
    return JSONResponse({"services": result.get("services", {})})


@app.post("/api/services/{name}/restart")
async def restart_service(name: str, request: Request):
    """Restart a managed service via daemon IPC."""
    _require_auth(request)
    result = await _daemon_ipc({"cmd": "restart", "service": name})
    if result.get("ok"):
        return JSONResponse({"ok": True})
    return JSONResponse({"error": result.get("error", "Restart failed")}, status_code=500)


# --- Bridge plugin (hooks/bridge/ in the Claude Code plugin) ---
#
# Every Claude session running the voice-multiplexer plugin has a bridge: a
# hooks module inside Claude Code.  It registers here, posts what happens in
# the session to /events, and long-polls /commands for what the relay wants
# done (see bridge.py).  When a session has a live bridge the relay talks to
# Claude through it; otherwise it falls back to the daemon's tmux paths,
# which only pre-bridge sessions still need.

bridge_hub = BridgeHub()

# Which web-client count each bridge was last told, so it's sent on change.
_bridge_client_counts: dict[str, int] = {}

# Model aliases the engine offers → dropdown labels.
_MODEL_ALIAS_LABELS = {
    "default": "Default",
    "best": "Best available",
    "opusplan": "Opus plan mode",
}


def _model_alias_label(alias: str) -> str:
    if alias in _MODEL_ALIAS_LABELS:
        return _MODEL_ALIAS_LABELS[alias]
    base, _, rest = alias.partition("[")
    label = base.capitalize()
    if rest.startswith("1m"):
        label += " (1M context)"
    return label


def _model_display_name(model_id: str) -> str:
    """claude-sonnet-5-6 → Sonnet 5.6; anything else unchanged."""
    import re as _re
    m = _re.match(r"^claude-([a-z]+)-(\d+)(?:-(\d+))?", model_id or "")
    if not m:
        return model_id or ""
    name, major, minor = m.group(1), m.group(2), m.group(3)
    return f"{name.capitalize()} {major}.{minor}" if minor else f"{name.capitalize()} {major}"


def _bridge_usage_payload(session) -> Optional[dict]:
    """The bridge's usage in the ContextUsage shape the web app reads."""
    info = session.info or {}
    usage = info.get("usage")
    if not usage:
        return None
    ctx = usage.get("context") or {}
    window = ctx.get("window") or 0
    used = ctx.get("tokens") or 0
    limits = {r.get("kind"): r for r in (usage.get("rateLimits") or [])}
    five = limits.get("five_hour") or {}
    seven = limits.get("seven_day") or {}
    model = info.get("model") or ""
    return {
        "model": model,
        "model_name": _model_display_name(model),
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "context_window": window,
        "used_tokens": used,
        "percentage": round(used / window * 100, 1) if window else 0,
        "cost_usd": (usage.get("cost") or {}).get("usd"),
        "cost_is_estimate": True,
        "cwd": session.cwd,
        "rate_limit_5h": five.get("percentUsed"),
        "rate_limit_5h_resets_at": five.get("resetsAt"),
        "rate_limit_7d": seven.get("percentUsed"),
        "rate_limit_7d_resets_at": seven.get("resetsAt"),
        "effort": info.get("effort"),
        "source": "bridge",
    }


async def _broadcast_json(payload: dict) -> None:
    msg = json.dumps(payload)
    for client_ws in list(_clients.values()):
        try:
            await client_ws.send_text(msg)
        except Exception:
            pass


def _buffer_entry_raw(session_id: str, entry: dict) -> None:
    buf = _transcript_buffers.setdefault(session_id, [])
    buf.append(entry)
    if len(buf) > MAX_TRANSCRIPT_BUFFER:
        _transcript_buffers[session_id] = buf[-MAX_TRANSCRIPT_BUFFER:]


def _mark_buffered(session_id: str, key: str, match: str, **fields) -> None:
    """Record an outcome on a buffered card (a question answered, a permission
    decided) so a client that reconnects doesn't show it as still open."""
    for entry in _transcript_buffers.get(session_id, []):
        card = entry.get(key)
        if isinstance(card, dict) and match in (card.get("request_id"), card.get("tool_use_id")):
            card.update(fields)


# Permission answers for bridge sessions, by request id.  The bridge's
# tool.check hook long-polls for its answer: a hook waiting on its own promise
# runs out of time within seconds, one waiting on a request can wait minutes.
_permission_answers: dict[str, str] = {}
_permission_events: dict[str, asyncio.Event] = {}
_plan_requests: set[str] = set()  # open prompts that approve a plan


def _answer_permission(request_id: str, choice: str) -> None:
    if not request_id:
        return
    _permission_answers[request_id] = choice
    if len(_permission_answers) > 200:  # answers nobody collected
        for key in list(_permission_answers)[:100]:
            _permission_answers.pop(key, None)
    event = _permission_events.get(request_id)
    if event:
        event.set()


@app.get("/api/bridge/{session_id}/permission/{request_id}")
async def bridge_permission_wait(session_id: str, request_id: str, request: Request):
    """Wait (up to 45 s) for the web app's answer to a held permission prompt.

    Returns {"choice": "allow" | "allow_always" | "deny" | null}; null means
    no answer yet, and the bridge asks again.
    """
    _require_auth(request)
    if request_id not in _permission_answers:
        event = _permission_events.setdefault(request_id, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout=45)
        except asyncio.TimeoutError:
            pass
        finally:
            if _permission_events.get(request_id) is event and not event.is_set():
                _permission_events.pop(request_id, None)
    _permission_events.pop(request_id, None)
    return JSONResponse({"choice": _permission_answers.pop(request_id, None)})


async def _push_bridge_clients(session) -> None:
    """Tell a session's bridge how many web clients watch it, on change.

    The bridge only races permission prompts and questions against the web
    app while someone is there to answer.
    """
    if not session.has_bridge:
        return
    count = len(session.connected_clients)
    if _bridge_client_counts.get(session.session_id) == count:
        return
    _bridge_client_counts[session.session_id] = count
    bridge_hub.send(session.session_id, {"type": "clients", "count": count})


async def _session_action(session_id: str, action: str, **kw) -> dict:
    """Run an action in a Claude session: through its bridge when it has one,
    else through the daemon's tmux paths (sessions started before the bridge).

    Returns {"ok": bool, "error"?: str}.
    """
    session = await registry.get(session_id)
    if session and session.has_bridge:
        command = {
            "prompt": lambda: {"type": "prompt", "text": kw["text"], "source": kw.get("source", "text")},
            "interrupt": lambda: {"type": "abort"},
            "model": lambda: {"type": "config", "key": "model", "value": kw["model"]},
            "effort": lambda: {"type": "command", "name": "effort", "args": kw["level"]},
            "compact": lambda: {"type": "command", "name": "compact", "args": ""},
            "clear": lambda: {"type": "command", "name": "clear", "args": ""},
        }[action]()
        bridge_hub.send(session_id, command)
        return {"ok": True}

    legacy = {
        "prompt": lambda: {"cmd": "inject-text", "session_id": session_id, "text": kw["text"]},
        "interrupt": lambda: {"cmd": "hard-interrupt", "session_id": session_id},
        "model": lambda: {"cmd": "change-model", "session_id": session_id, "model": kw["model"]},
        "effort": lambda: {"cmd": "change-effort", "session_id": session_id, "level": kw["level"]},
        "compact": lambda: {"cmd": "compact", "session_id": session_id},
        "clear": lambda: {"cmd": "clear-context", "session_id": session_id},
    }[action]()
    result = await _daemon_ipc(legacy)
    return {"ok": bool(result.get("ok")), "error": result.get("error", "")}


async def _deliver_text(session_id: str, text: str, source: str = "voice") -> bool:
    """Send the user's words to Claude (voice transcript or typed text)."""
    result = await _session_action(session_id, "prompt", text=text, source=source)
    if not result["ok"]:
        print(f"[deliver] {session_id}: {result.get('error')}")
    return result["ok"]


@app.post("/api/bridge/register")
async def bridge_register(request: Request):
    """A Claude session's bridge plugin announces itself.

    Body: {cwd, bridge_id, name?, managed (the VMUX_MANAGED tmux session
    name, or null), in_tmux, model?, model_options?}.  The relay session id is
    sha256(cwd)[:12], as everywhere else.  A hand-started Claude in a folder
    vmux already manages is refused, so it can't take over that session's
    voice.  A session vmux started before the bridge existed has no
    VMUX_MANAGED; one inside tmux in a folder vmux manages counts as managed.
    """
    _require_auth(request)
    body = await request.json()
    cwd = (body.get("cwd") or "").strip()
    bridge_id = (body.get("bridge_id") or "").strip()
    if not cwd or not bridge_id:
        return JSONResponse({"error": "cwd and bridge_id are required"}, status_code=400)
    managed = bool(body.get("managed"))
    session_id = hashlib.sha256(cwd.encode()).hexdigest()[:12]

    existing = await registry.get(session_id)
    if not managed and body.get("in_tmux") and existing and existing.managed and existing.cwd == cwd:
        managed = True
    if not managed and existing and existing.managed and existing.cwd == cwd:
        return JSONResponse(
            {"error": "vmux already runs a session in this folder", "session_id": session_id},
            status_code=409,
        )

    if existing is None or existing.cwd != cwd:
        name = (body.get("name") or Path(cwd).name).strip()
        session, _ = await registry.register(
            session_id=session_id, name=name, cwd=cwd, dir_name=Path(cwd).name, managed=managed,
        )
        if _agent:
            try:
                await _agent.add_session(session_id, session.room_name)
            except Exception as e:
                print(f"[bridge] Failed to create room for {session_id}: {e}")
    else:
        session = existing
        session.managed = managed or session.managed

    fresh = bridge_hub.attach(session_id, bridge_id)
    session.bridge_id = bridge_id
    session.bridge_seen_at = time.time()
    session.last_heartbeat = time.time()
    for key in ("model", "model_options"):
        if body.get(key) is not None:
            session.info[key] = body[key]
    _bridge_client_counts.pop(session_id, None)
    print(f"[bridge] {session_id} registered (bridge {bridge_id[:8]}, managed={session.managed})")
    await _broadcast_sessions()
    return JSONResponse({
        "ok": True,
        "session_id": session_id,
        "clients": len(session.connected_clients),
        "fresh": fresh,
    })


@app.get("/api/bridge/{session_id}/commands")
async def bridge_commands(session_id: str, request: Request, bridge_id: str = "", after: int = 0):
    """Long-poll for commands (see bridge.BridgeHub.poll).  Doubles as the
    bridge's heartbeat."""
    _require_auth(request)
    session = await registry.get(session_id)
    if session and session.bridge_id == bridge_id:
        session.bridge_seen_at = time.time()
        session.last_heartbeat = time.time()
    result = await bridge_hub.poll(session_id, bridge_id, after)
    if session and session.bridge_id == bridge_id:
        session.bridge_seen_at = time.time()
    return JSONResponse(result)


@app.post("/api/bridge/{session_id}/events")
async def bridge_events(session_id: str, request: Request):
    """Events from a session's bridge, in the order they happened."""
    _require_auth(request)
    body = await request.json()
    session = await registry.get(session_id)
    bridge_id = body.get("bridge_id") or ""
    if not session or not session.bridge_id:
        return JSONResponse({"error": "not registered", "reregister": True}, status_code=409)
    if session.bridge_id != bridge_id:
        return JSONResponse({"error": "another Claude took over this session", "superseded": True}, status_code=409)
    session.bridge_seen_at = time.time()
    session.last_heartbeat = time.time()
    for event in body.get("events") or []:
        try:
            await _bridge_event(session, event)
        except Exception as e:
            print(f"[bridge] {session_id} event {event.get('type')!r} failed: {e}")
    return JSONResponse({"ok": True})


async def _bridge_event(session, ev: dict) -> None:
    sid = session.session_id
    kind = ev.get("type")

    if kind == "turn.start":
        if _agent:
            await _agent.handle_turn_start(sid)

    elif kind == "turn.complete":
        await _finish_turn(sid)

    elif kind == "assistant.text":
        text = ev.get("text") or ""
        if text.strip():
            message_id = ev.get("message_id") or None
            shown = await asyncio.to_thread(media.embed_local_files, text, session.cwd)
            await _notify_client_transcript(sid, "claude", shown, **({"message_id": message_id} if message_id else {}))
            # `spoken` stands in where the text is for reading, such as a plan.
            if _agent:
                await _agent.handle_claude_response(sid, ev.get("spoken") or text, message_id)

    elif kind == "media":
        # Files Claude sent with its own SendUserFile tool.
        items = [await asyncio.to_thread(media.add_file, p) for p in ev.get("paths") or []]
        items = [item for item in items if item]
        if items:
            caption = ev.get("caption") or ""
            await _notify_client_transcript(
                sid, "media", caption or ", ".join(item["name"] for item in items), media=items,
            )
            if _agent and caption:
                await _agent.handle_claude_response(sid, caption)

    elif kind == "user.prompt":
        # A prompt typed in the terminal; ones from vmux are already shown.
        text = (ev.get("text") or "").strip()
        if text:
            await _notify_client_transcript(sid, "user", text)

    elif kind == "tool.start":
        if _agent:
            await _agent.handle_status_update(
                sid, ev.get("activity") or ev.get("tool_name") or "Working",
                agent_id=ev.get("agent_id") or "", agent_type=ev.get("agent_type") or "",
                tool_use_id=ev.get("tool_use_id") or "", tool_name=ev.get("tool_name") or "",
            )

    elif kind == "tool.end":
        images = []
        for image in ev.get("images") or []:
            if image.get("path"):
                item = await asyncio.to_thread(media.add_file, image["path"])
            else:
                item = await asyncio.to_thread(media.add_base64, image.get("data") or "", image.get("mime") or "image/png")
            if item:
                images.append(item)
        await _broadcast_json({
            "type": "tool_result",
            "session_id": sid,
            "tool_use_id": ev.get("tool_use_id") or "",
            "tool_name": ev.get("tool_name") or "",
            "result_text": ev.get("result_text") or "",
            "lines_total": int(ev.get("lines_total") or 0),
            "truncated": bool(ev.get("truncated")),
            **({"media": images} if images else {}),
            "ts": time.time(),
        })

    elif kind == "pr":
        await _record_pr(sid, ev.get("url") or "", ev.get("pr_number"), ev.get("title") or "")

    elif kind == "notify":
        await _post_notice(
            sid, ev.get("message") or "", source=ev.get("source") or "", speak=bool(ev.get("speak")),
            agent_id=ev.get("agent_id") or "", agent_type=ev.get("agent_type") or "", kind=ev.get("kind") or "",
        )

    elif kind == "task.created":
        await _record_task_created(sid, ev)

    elif kind == "task.updated":
        await _record_task_update(sid, ev)

    elif kind == "permission.ask":
        await _post_permission_card(
            sid, ev.get("tool_name") or "tool", ev.get("summary") or "",
            request_id=ev.get("request_id") or "",
        )
        if _agent and ev.get("speak", True):
            await _agent.handle_claude_response(sid, ev.get("spoken") or f"Claude needs permission to use {ev.get('tool_name') or 'a tool'}.")

    elif kind == "permission.resolved":
        request_id = ev.get("request_id") or ""
        _plan_requests.discard(request_id)
        _mark_buffered(sid, "permission", request_id, resolved=ev.get("decision") or "answered")
        await _broadcast_json({
            "type": "permission_resolved", "session_id": sid, "request_id": request_id,
            "decision": ev.get("decision") or "", "by": ev.get("by") or "", "ts": time.time(),
        })

    elif kind == "question.ask":
        questions = ev.get("questions") or []
        tool_use_id = ev.get("tool_use_id") or ""
        if _agent and ev.get("spoken"):
            await _agent.handle_claude_response(sid, ev["spoken"])
        for i, q in enumerate(questions):
            await _post_question_card(sid, q, i, len(questions), tool_use_id=tool_use_id)

    elif kind == "question.resolved":
        tool_use_id = ev.get("tool_use_id") or ""
        _mark_buffered(sid, "question", tool_use_id, resolved=True)
        await _broadcast_json({
            "type": "question_resolved", "session_id": sid, "tool_use_id": tool_use_id,
            "answers": ev.get("answers") or {}, "by": ev.get("by") or "", "ts": time.time(),
        })

    elif kind == "info":
        for key in ("model", "model_options", "effort"):
            if ev.get(key) is not None:
                session.info[key] = ev[key]
        await _broadcast_usage(session)

    elif kind == "usage":
        session.info["usage"] = {k: ev.get(k) for k in ("context", "rateLimits", "cost")}
        await _broadcast_usage(session)

    elif kind == "code":
        await _notify_client_transcript(sid, "code", ev.get("code") or "", filename=ev.get("filename") or "", language=ev.get("language") or "")

    elif kind == "file":
        p = Path(ev.get("path") or "").expanduser()
        content = p.read_text(encoding="utf-8", errors="replace")
        await _notify_client_transcript(sid, "file", content, filename=p.name, language=_LANGUAGE_BY_SUFFIX.get(p.suffix.lower(), ""))
        if ev.get("read_aloud") and _agent:
            await _agent.handle_claude_response(sid, content)

    elif kind == "image":
        import base64
        p = Path(ev.get("path") or "").expanduser()
        mime_type = _IMAGE_MIME_BY_SUFFIX.get(p.suffix.lower())
        if mime_type:
            data = base64.b64encode(p.read_bytes()).decode("ascii")
            await _notify_client_transcript(sid, "image", data, filename=p.name, mime_type=mime_type)

    elif kind == "session.end":
        bridge_hub.detach(sid, session.bridge_id or "")
        session.bridge_id = None
        if not session.managed:
            await registry.unregister(sid)
            if _agent:
                try:
                    await _agent.remove_session(sid)
                except Exception:
                    pass
        await _broadcast_sessions()


_IMAGE_MIME_BY_SUFFIX = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
    ".webp": "image/webp", ".svg": "image/svg+xml", ".bmp": "image/bmp", ".ico": "image/x-icon",
}
_LANGUAGE_BY_SUFFIX = {
    ".py": "python", ".js": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".jsx": "javascript", ".json": "json", ".md": "markdown", ".yaml": "yaml", ".yml": "yaml",
    ".xml": "xml", ".html": "html", ".css": "css", ".java": "java", ".go": "go", ".rs": "rust",
    ".rb": "ruby", ".php": "php", ".sh": "bash", ".c": "c", ".cpp": "cpp", ".sql": "sql",
}


@app.get(media.URL_PREFIX + "{name}")
async def get_media(name: str, request: Request):
    """A file or image Claude showed (see media.py)."""
    _require_auth(request, "listen")
    path = media.resolve(name)
    if not path:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(path, media_type=media.mime_for(name), headers={
        # Claude's HTML runs without this origin's cookies or storage.
        "Content-Security-Policy": "sandbox allow-scripts allow-popups",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=31536000, immutable",
    })


async def _broadcast_usage(session) -> None:
    payload = _bridge_usage_payload(session)
    if payload:
        await _broadcast_json({"type": "usage", "session_id": session.session_id, "usage": payload})


@app.post("/api/auth/bridge-code")
async def bridge_auth_code(request: Request):
    """A pairing code for the plugin's generate_auth_code tool (daemon secret only)."""
    device = _require_auth(request)
    if device.get("device_id") != "daemon":
        raise HTTPException(status_code=403, detail="daemon only")
    if not AUTH_ENABLED:
        return JSONResponse({"code": None, "message": "Auth disabled."})
    code = auth.generate_pair_code()
    return JSONResponse({"code": code, "expires_in": auth.CODE_TTL_S})



@app.get("/api/sessions")
async def list_sessions(request: Request):
    """List all registered Claude Code sessions."""
    _require_auth(request, "listen")
    sessions = await registry.list_sessions()
    return JSONResponse({"sessions": sessions})


async def _daemon_ipc(cmd: dict) -> dict:
    """Send a command to vmuxd via Unix socket. Returns response dict."""
    SOCKET_PATH = "/tmp/vmuxd.sock"
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(SOCKET_PATH), timeout=5.0
        )
        writer.write((json.dumps(cmd) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=10.0)
        return json.loads(line.decode().strip())
    except FileNotFoundError:
        return {"ok": False, "error": "vmuxd is not running"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


@app.post("/api/sessions/spawn")
async def spawn_session(request: Request):
    """Spawn a new Claude session in a given directory (requires daemon)."""
    _require_auth(request)
    body = await request.json()
    cwd = body.get("cwd", "").strip()
    session_name = body.get("session_name", "").strip()
    if not cwd and not session_name:
        return JSONResponse({"error": "cwd or session_name is required"}, status_code=400)
    payload = {"cmd": "spawn", "cwd": cwd}
    if session_name:
        payload["session_name"] = session_name
    result = await _daemon_ipc(payload)
    if result.get("ok"):
        return JSONResponse(result)
    return JSONResponse({"error": result.get("error", "Spawn failed")}, status_code=500)


@app.delete("/api/sessions/{session_id}")
async def kill_session(session_id: str, request: Request):
    """Kill a spawned Claude session (requires daemon)."""
    _require_auth(request)
    result = await _daemon_ipc({"cmd": "kill", "session_id": session_id})
    # Always unregister from the relay registry — even if the daemon
    # doesn't know about the session (e.g. tmux was killed manually,
    # worktree was removed, daemon restarted).  This prevents ghost
    # sessions from lingering in the web UI.
    await registry.unregister(session_id)
    await _broadcast_sessions()
    if result.get("ok"):
        return JSONResponse({"success": True})
    # Return success even if daemon kill failed — the session is
    # cleaned up from the relay side regardless.
    return JSONResponse({"success": True, "note": "Session removed from relay; daemon reported: " + result.get("error", "unknown")})


@app.post("/api/sessions/{session_id}/message")
async def send_message_to_session(session_id: str, request: Request):
    """Send a text message to a session's voice queue (like the web UI text input).

    This enables CLI tools and orchestrators to communicate with sessions
    without going through the web UI.
    """
    device = _require_auth(request, "speak")
    body = await request.json()
    text = body.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text is required"}, status_code=400)

    session = await registry.get(session_id)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    if session.is_stale:
        return JSONResponse({"error": "Session is stale (Claude Code disconnected)"}, status_code=410)

    # Identify the caller
    caller = device.get("device_name", "cli")

    # Same path the LiveKit agent uses for voice transcription.
    result = await _session_action(session_id, "prompt", text=text, source="text")
    if not result["ok"]:
        return JSONResponse({"error": result.get("error") or "delivery failed"}, status_code=500)

    # Set agent to thinking state
    if _agent:
        _spawn_background(_agent.handle_text_message(session_id, text, caller))

    # Broadcast transcript
    await _notify_client_transcript(session_id, "user", text)

    return JSONResponse({"ok": True})


@app.post("/api/sessions/{session_id}/interrupt")
async def interrupt_session(session_id: str, request: Request):
    """Stop the session's running turn (the bridge aborts it; pre-bridge
    sessions get the daemon's Ctrl-C)."""
    _require_auth(request)
    result = await _session_action(session_id, "interrupt")
    if result.get("ok"):
        # The interrupt cancels the current turn, so the Stop hook won't
        # fire.  Manually route through handle_claude_listening + the
        # turn-complete broadcast so the mic re-enables and the UI
        # transitions to idle.
        if _agent:
            _spawn_background(_agent.handle_claude_listening(session_id))
        msg = json.dumps({
            "type": "turn-complete",
            "session_id": session_id,
            "ts": time.time(),
        })
        for client_ws in list(_clients.values()):
            try:
                await client_ws.send_text(msg)
            except Exception:
                pass
        return JSONResponse({"success": True})
    return JSONResponse({"error": result.get("error", "Interrupt failed")}, status_code=500)


@app.post("/api/sessions/{session_id}/register")
async def register_session_from_hook(session_id: str, request: Request):
    """Register a Claude Code session from the SessionStart/Stop hook.

    Fast path: if the session is already registered with the expected cwd
    we return OK without touching anything.  This matters — the Stop hook
    hits this endpoint on every turn for self-healing, and unconditionally
    re-registering would tear down and rebuild the LiveKit room each time,
    dropping audio mid-conversation.

    Gating: only registers when the daemon has a tmux session for this
    cwd.  SessionStart fires for every Claude Code launch, including quick
    one-off Claudes that aren't vmux-managed; without the gate, opening
    a random Claude in a managed cwd would overwrite the real session.
    """
    _require_auth(request)
    body = await request.json()
    cwd = (body.get("cwd") or "").strip()
    if not cwd:
        return JSONResponse({"error": "cwd is required"}, status_code=400)

    # Fast path: already registered with matching cwd.
    existing = await registry.get(session_id)
    if existing and existing.cwd == cwd:
        await registry.heartbeat(session_id)
        return JSONResponse({
            "ok": True, "session_id": session_id, "reconnect": False, "fast_path": True,
        })

    # Gate: verify the daemon knows about a tmux session with this cwd.
    list_result = await _daemon_ipc({"cmd": "list"})
    if not list_result.get("ok"):
        return JSONResponse(
            {"ok": False, "error": "daemon unreachable"},
            status_code=503,
        )
    managed_cwds = {s.get("cwd") for s in (list_result.get("sessions") or [])}
    if cwd not in managed_cwds:
        return JSONResponse(
            {"ok": False, "error": "cwd is not managed by vmuxd (no tmux session)"},
            status_code=404,
        )

    name = (body.get("name") or cwd).strip()
    dir_name = Path(cwd).name

    session, is_reconnect = await registry.register(
        session_id=session_id,
        name=name,
        cwd=cwd,
        dir_name=dir_name,
    )

    # Create the LiveKit room so audio I/O works.
    if _agent:
        try:
            if is_reconnect:
                await _agent.remove_session(session_id)
            await _agent.add_session(session_id, session.room_name)
        except Exception as e:
            print(f"[register] Failed to create room for {session_id}: {e}")

    await _broadcast_sessions()
    return JSONResponse({"ok": True, "session_id": session_id, "reconnect": is_reconnect})


# Per-session dedup of recent TTS text.  Claude may speak the same final
# message via both relay_respond (MCP tool) and the Stop hook (JSONL scrape);
# without this, the user hears every response twice.
_last_tts: dict[str, tuple[float, str]] = {}
_TTS_DEDUP_WINDOW = 30.0  # seconds


def _tts_is_duplicate(session_id: str, text: str) -> bool:
    prev = _last_tts.get(session_id)
    now = time.time()
    if prev and (now - prev[0]) < _TTS_DEDUP_WINDOW and prev[1] == text:
        return True
    _last_tts[session_id] = (now, text)
    return False


# ---- MessageDisplay streaming: per-chunk TTS + per-chunk transcript ----
#
# The MessageDisplay hook forwards each assistant text chunk to /stream as it
# is displayed.  Chunks arrive in index order, keyed by message_id, with
# `final` true on the last chunk of a block.  For each chunk we:
#   - post it as its own "claude" transcript bubble (interleaves with tool
#     calls in the web UI, like native Claude's partial-then-tools flow), and
#   - queue the whole chunk to the TTS FIFO as one utterance, so speech starts
#     on the first chunk and each chunk plays continuously.  Chunks land on
#     natural (paragraph) breaks, so queuing per chunk avoids the inter-item
#     pauses that per-sentence queuing introduced without losing the fast start.

_open_streams: dict[str, set[str]] = {}  # session_id -> message_ids with deltas but no final yet
_deferred_turn_complete: dict[str, asyncio.Task] = {}  # session_id -> pending idle-transition task
_DEFERRED_TURN_COMPLETE_TIMEOUT = 8.0  # seconds; safety net if `final` never lands


async def _finish_turn(session_id: str):
    """Run the end-of-turn idle transition and broadcast turn-complete.

    handle_claude_listening defers the idle state while the TTS queue is
    non-empty, so the mic re-enables only after queued sentences finish.
    """
    if _agent:
        await _agent.handle_claude_listening(session_id)
    msg = json.dumps({
        "type": "turn-complete",
        "session_id": session_id,
        "ts": time.time(),
    })
    for client_ws in list(_clients.values()):
        try:
            await client_ws.send_text(msg)
        except Exception:
            pass


async def _maybe_finish_deferred_turn(session_id: str):
    """Run a deferred turn-complete once every open stream for the session has closed."""
    task = _deferred_turn_complete.get(session_id)
    if task is None:
        return
    if _open_streams.get(session_id):
        return  # streams still open — wait for their final chunks
    _deferred_turn_complete.pop(session_id, None)
    if not task.done():
        task.cancel()
    await _finish_turn(session_id)


async def _deferred_turn_timeout(session_id: str):
    """Safety net: force the turn-complete if a stream's `final` chunk never arrives."""
    try:
        await asyncio.sleep(_DEFERRED_TURN_COMPLETE_TIMEOUT)
    except asyncio.CancelledError:
        return
    _deferred_turn_complete.pop(session_id, None)
    _open_streams.pop(session_id, None)
    await _finish_turn(session_id)


@app.post("/api/sessions/{session_id}/tts")
async def tts_session(session_id: str, request: Request):
    """Play TTS audio for a session.

    Called by the Stop hook (via daemon secret) to speak Claude's last
    assistant message.  Routes through the same LiveKit agent pipeline as
    relay_respond, but does not require a live MCP connection.

    Skipped silently if the same text was just sent via relay_respond — the
    Stop hook re-extracts the same final message from the transcript JSONL.
    """
    _require_auth(request)
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "text is required"}, status_code=400)

    session = await registry.get(session_id)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    if _tts_is_duplicate(session_id, text):
        return JSONResponse({"ok": True, "deduped": True})

    if _agent:
        # Await the queueing so the response_queue is populated before
        # /turn-complete arrives; otherwise handle_claude_listening races
        # and goes idle before TTS starts.
        await _agent.handle_claude_response(session_id, text)

    await _notify_client_transcript(session_id, "claude", text)
    return JSONResponse({"ok": True})


@app.post("/api/sessions/{session_id}/stream")
async def stream_session(session_id: str, request: Request):
    """Receive a streamed assistant text chunk from the MessageDisplay hook.

    Broadcasts the chunk tagged with its message_id (clients append it to that
    message's bubble) and queues complete sentences
    for TTS as they form.  See the streaming helpers above for the model.
    """
    _require_auth(request)
    body = await request.json()
    message_id = (body.get("message_id") or "").strip()
    delta = body.get("delta") or ""
    final = bool(body.get("final"))

    session = await registry.get(session_id)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not message_id:
        return JSONResponse({"error": "message_id is required"}, status_code=400)

    # UI: deltas carry message_id so clients grow one bubble per message.
    # TTS: queue the whole chunk as one utterance so it plays continuously.
    open_streams = _open_streams.setdefault(session_id, set())
    already_open = message_id in open_streams
    open_streams.add(message_id)
    if delta.strip():
        await _notify_client_transcript(session_id, "claude", delta, message_id=message_id)
        if _agent:
            await _agent.handle_claude_response(session_id, delta, message_id)
    elif delta and already_open:
        # Whitespace-only delta mid-message (e.g. a paragraph break): keep it
        # in the bubble so the merged text matches, but don't speak it.
        await _notify_client_transcript(session_id, "claude", delta, message_id=message_id)

    if final:
        _open_streams.get(session_id, set()).discard(message_id)
        await _maybe_finish_deferred_turn(session_id)

    return JSONResponse({"ok": True})


@app.post("/api/sessions/{session_id}/turn-complete")
async def turn_complete_session(session_id: str, request: Request):
    """Signal that Claude has finished an assistant turn.

    Routes through the agent's handle_claude_listening path so the TTS-end
    transition lands on 'idle' (mic re-enables) instead of 'thinking'.  If a
    MessageDisplay stream is still open, the idle transition is deferred until
    the stream's final chunk lands, so the last sentence is queued first.
    """
    _require_auth(request)
    session = await registry.get(session_id)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    # Defer while a message is still streaming in; _maybe_finish_deferred_turn
    # runs it once the final chunk closes the stream.
    if _open_streams.get(session_id):
        prev = _deferred_turn_complete.get(session_id)
        if prev and not prev.done():
            prev.cancel()
        _deferred_turn_complete[session_id] = asyncio.create_task(
            _deferred_turn_timeout(session_id)
        )
        return JSONResponse({"ok": True, "deferred": True})

    await _finish_turn(session_id)
    return JSONResponse({"ok": True})


@app.post("/api/sessions/{session_id}/cancel-tts")
async def cancel_tts_session(session_id: str, request: Request):
    """Cancel any in-progress TTS playback for a session."""
    _require_auth(request, "speak")
    if _agent:
        room = _agent.get_room(session_id)
        if room:
            await room.cancel_tts()
    return JSONResponse({"ok": True})


@app.post("/api/sessions/{session_id}/activity")
async def activity_from_hook(session_id: str, request: Request):
    """Post an activity status update for a session.

    Mirrors the relay_activity MCP tool but is callable from hook scripts
    (and anywhere else with the daemon secret).  Used by the PreToolUse
    hook to surface what Claude is about to do — "Running Bash", "Reading
    file", etc. — as activity badges in the web UI.  Silent (no TTS).

    When agent_id is supplied (tool firing from inside a subagent), the
    activity is also written to the transcript as a speaker="activity"
    entry so the web UI can group it under the subagent bubble. Parent
    tool calls remain status-only (no transcript noise).
    """
    _require_auth(request)
    body = await request.json()
    activity = (body.get("activity") or "").strip()
    if not activity:
        return JSONResponse({"ok": False, "error": "activity required"}, status_code=400)
    agent_id = (body.get("agent_id") or "").strip()
    agent_type = (body.get("agent_type") or "").strip()
    tool_use_id = (body.get("tool_use_id") or "").strip()
    tool_name = (body.get("tool_name") or "").strip()
    if _agent:
        _spawn_background(_agent.handle_status_update(session_id, activity, agent_id=agent_id, agent_type=agent_type, tool_use_id=tool_use_id, tool_name=tool_name))
    return JSONResponse({"ok": True})


@app.post("/api/sessions/{session_id}/tool-result")
async def tool_result_from_hook(session_id: str, request: Request):
    """Receive a captured tool result from the PostToolUse hook.

    Broadcasts a `tool_result` WS event so connected web clients can
    attach the formatted output to the matching activity entry (by
    tool_use_id) and render it as an expandable accordion.
    """
    _require_auth(request)
    body = await request.json()
    tool_use_id = (body.get("tool_use_id") or "").strip()
    if not tool_use_id:
        return JSONResponse({"ok": False, "error": "tool_use_id required"}, status_code=400)
    tool_name = (body.get("tool_name") or "").strip()
    result_text = body.get("result_text") or ""
    lines_total = int(body.get("lines_total") or 0)
    truncated = bool(body.get("truncated") or False)

    session = await registry.get(session_id)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    msg = json.dumps({
        "type": "tool_result",
        "session_id": session_id,
        "tool_use_id": tool_use_id,
        "tool_name": tool_name,
        "result_text": result_text,
        "lines_total": lines_total,
        "truncated": truncated,
        "ts": time.time(),
    })
    for client_ws in list(_clients.values()):
        try:
            await client_ws.send_text(msg)
        except Exception:
            pass
    return JSONResponse({"ok": True})


@app.post("/api/sessions/{session_id}/notify")
async def notify_from_hook(session_id: str, request: Request):
    """Post a system-speaker bubble into the transcript, optionally with TTS.

    Used by the SubagentStart / SubagentStop hooks to surface "Spawning
    research subagent." / "Research complete." callouts.  Mirrors the
    relay_notify MCP tool but is callable from hook scripts via the
    daemon secret.

    Body:
        message: text rendered in the system bubble (required)
        source:  optional agent label (e.g. "Explore") — prefixed if set
        speak:   when true, also TTS the message (default false)
    """
    _require_auth(request)
    body = await request.json()
    message = (body.get("message") or "").strip()
    if not message:
        return JSONResponse({"ok": False, "error": "message required"}, status_code=400)
    source = (body.get("source") or "").strip()
    speak = bool(body.get("speak"))
    agent_id = (body.get("agent_id") or "").strip()
    agent_type = (body.get("agent_type") or "").strip()
    kind = (body.get("kind") or "").strip()

    session = await registry.get(session_id)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    await _post_notice(session_id, message, source=source, speak=speak,
                       agent_id=agent_id, agent_type=agent_type, kind=kind)
    return JSONResponse({"ok": True})


async def _post_notice(session_id: str, message: str, *, source: str = "", speak: bool = False,
                       agent_id: str = "", agent_type: str = "", kind: str = "") -> None:
    """A system bubble in the transcript (subagent start/stop, compaction), optionally spoken."""
    if not message.strip():
        return
    full_message = f"[{source}] {message}" if source else message
    extras = {}
    if agent_id:
        extras["agent_id"] = agent_id
    if agent_type:
        extras["agent_type"] = agent_type
    if kind:
        extras["kind"] = kind
    await _notify_client_transcript(session_id, "system", full_message, **extras)
    if speak and _agent:
        _spawn_background(_agent.handle_claude_response(session_id, message))


def _task_list_snapshot(session_id: str) -> list[dict]:
    """Return tasks for a session as an ordered list (creation order)."""
    tasks = _task_lists.get(session_id) or {}
    return sorted(tasks.values(), key=lambda t: t.get("created_at", 0))


async def _broadcast_task_list(session_id: str) -> None:
    """Broadcast the current task list for a session to all WS clients."""
    msg = json.dumps({
        "type": "task_list",
        "session_id": session_id,
        "tasks": _task_list_snapshot(session_id),
        "ts": time.time(),
    })
    for client_ws in list(_clients.values()):
        try:
            await client_ws.send_text(msg)
        except Exception:
            pass


@app.post("/api/sessions/{session_id}/task-created")
async def task_created_from_hook(session_id: str, request: Request):
    """Record a new task from the TaskCreated hook and broadcast the list.

    Body: { task_id, subject, description, teammate, status }.
    Idempotent on task_id — if the task already exists, this just refreshes
    its subject/description and broadcasts.
    """
    _require_auth(request)
    body = await request.json()
    task_id = (body.get("task_id") or "").strip()
    if not task_id:
        return JSONResponse({"ok": False, "error": "task_id required"}, status_code=400)
    await _record_task_created(session_id, body)
    return JSONResponse({"ok": True})


async def _record_task_created(session_id: str, body: dict) -> None:
    """Add (or refresh) a task row and broadcast the list.  Idempotent on task_id."""
    task_id = (body.get("task_id") or "").strip()
    if not task_id:
        return
    subject = (body.get("subject") or "").strip()
    description = (body.get("description") or "").strip()
    teammate = (body.get("teammate") or "").strip() or None
    status = (body.get("status") or "pending").strip() or "pending"
    if status not in ("pending", "in_progress", "completed"):
        status = "pending"

    now = time.time()
    tasks = _task_lists.setdefault(session_id, {})
    existing = tasks.get(task_id)
    if existing:
        existing.update({
            "subject": subject or existing.get("subject", ""),
            "description": description or existing.get("description", ""),
            "teammate": teammate or existing.get("teammate"),
            "updated_at": now,
        })
    else:
        tasks[task_id] = {
            "task_id": task_id,
            "subject": subject,
            "description": description,
            "teammate": teammate,
            "status": status,
            "created_at": now,
            "updated_at": now,
        }
    await _broadcast_task_list(session_id)


@app.post("/api/sessions/{session_id}/task-update")
async def task_update_from_hook(session_id: str, request: Request):
    """Update a task's status from the TaskUpdate hook and broadcast.

    Body: { task_id, status, subject, teammate }.  Status of "deleted"
    removes the task from the list.
    """
    _require_auth(request)
    body = await request.json()
    task_id = (body.get("task_id") or "").strip()
    if not task_id:
        return JSONResponse({"ok": False, "error": "task_id required"}, status_code=400)
    await _record_task_update(session_id, body)
    return JSONResponse({"ok": True})


async def _record_task_update(session_id: str, body: dict) -> None:
    """Change a task's status ("deleted" removes it) and broadcast the list."""
    task_id = (body.get("task_id") or "").strip()
    if not task_id:
        return
    status = (body.get("status") or "completed").strip() or "completed"
    subject = (body.get("subject") or "").strip()
    teammate = (body.get("teammate") or "").strip() or None

    tasks = _task_lists.setdefault(session_id, {})

    if status == "deleted":
        tasks.pop(task_id, None)
        await _broadcast_task_list(session_id)
        return

    if status not in ("pending", "in_progress", "completed"):
        status = "completed"

    now = time.time()
    existing = tasks.get(task_id)
    if existing:
        existing["status"] = status
        existing["updated_at"] = now
        if subject:
            existing["subject"] = subject
        if teammate:
            existing["teammate"] = teammate
    else:
        # Never saw it created (e.g. a missed event): synthesize a row so
        # the UI still reflects the update.
        tasks[task_id] = {
            "task_id": task_id,
            "subject": subject,
            "description": "",
            "teammate": teammate,
            "status": status,
            "created_at": now,
            "updated_at": now,
        }
    await _broadcast_task_list(session_id)


def _pr_list_snapshot(session_id: str) -> list[dict]:
    """Return PRs for a session as an ordered list (creation order)."""
    prs = _pr_lists.get(session_id) or {}
    return sorted(prs.values(), key=lambda p: p.get("created_at", 0))


async def _broadcast_pr_list(session_id: str) -> None:
    """Broadcast the current PR list for a session to all WS clients."""
    msg = json.dumps({
        "type": "pr_list",
        "session_id": session_id,
        "prs": _pr_list_snapshot(session_id),
        "ts": time.time(),
    })
    for client_ws in list(_clients.values()):
        try:
            await client_ws.send_text(msg)
        except Exception:
            pass


@app.post("/api/sessions/{session_id}/pr-detected")
async def pr_detected_from_hook(session_id: str, request: Request):
    """Record a PR URL captured by the PostToolUse hook and broadcast.

    Body: { url, pr_number, title }.  Idempotent on pr_number — re-posts
    just refresh the title if a non-empty one is supplied.
    """
    _require_auth(request)
    body = await request.json()
    url = (body.get("url") or "").strip()
    raw_number = body.get("pr_number")
    try:
        pr_number = int(raw_number)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "pr_number required"}, status_code=400)
    if not url:
        return JSONResponse({"ok": False, "error": "url required"}, status_code=400)
    title = (body.get("title") or "").strip()
    await _record_pr(session_id, url, pr_number, title)
    return JSONResponse({"ok": True})


async def _record_pr(session_id: str, url: str, pr_number, title: str = "") -> None:
    """Record a PR seen in Bash output and broadcast.  Idempotent on pr_number."""
    try:
        pr_number = int(pr_number)
    except (TypeError, ValueError):
        return
    if not url:
        return
    now = time.time()
    prs = _pr_lists.setdefault(session_id, {})
    existing = prs.get(pr_number)
    if existing:
        if title and not existing.get("title"):
            existing["title"] = title
    else:
        prs[pr_number] = {
            "pr_number": pr_number,
            "url": url,
            "title": title,
            "created_at": now,
        }
    await _broadcast_pr_list(session_id)


@app.post("/api/sessions/{session_id}/permission-request")
async def permission_request_from_hook(session_id: str, request: Request):
    """Broadcast a permission-request card to web clients.

    The web UI renders Approve / Allow-all-this-session / Deny buttons
    that map to the 1 / 2 / Escape sequence Claude Code's permission
    picker expects.
    """
    _require_auth(request)
    body = await request.json()
    tool_name = (body.get("tool_name") or "").strip()
    summary = (body.get("summary") or "").strip()
    if not tool_name:
        return JSONResponse({"ok": False, "error": "tool_name required"}, status_code=400)

    session = await registry.get(session_id)
    if not session:
        return JSONResponse({"ok": False, "error": "Session not found"}, status_code=404)

    await _post_permission_card(session_id, tool_name, summary)
    return JSONResponse({"ok": True})


async def _post_permission_card(session_id: str, tool_name: str, summary: str, request_id: str = "") -> None:
    """A permission card in the transcript (Approve / Allow for session / Deny)."""
    session = await registry.get(session_id)
    if not session:
        return
    is_plan = tool_name == "ExitPlanMode"
    if is_plan and request_id:
        _plan_requests.add(request_id)
    entry = {
        "type": "transcript",
        "speaker": "permission",
        "text": f"Permission requested for {tool_name}",
        "session_id": session_id,
        "session_name": session.name,
        "ts": time.time(),
        "permission": {
            "tool_name": tool_name,
            "summary": summary,
            **({"request_id": request_id} if request_id else {}),
            # A plan can be approved from here only where vmux can reach the terminal.
            **({"choices": ["allow", "deny"] if session.managed else ["deny"]} if is_plan else {}),
        },
    }
    await _broadcast_json(entry)
    _buffer_entry_raw(session_id, entry)


@app.post("/api/sessions/{session_id}/question")
async def question_from_hook(session_id: str, request: Request):
    """Broadcast a structured AskUserQuestion prompt to web clients.

    Called by the PreToolUse hook when Claude is about to invoke the
    AskUserQuestion tool.  The web UI renders a click-to-answer card
    so the user can respond without switching to the terminal.
    """
    _require_auth(request)
    body = await request.json()
    question = (body.get("question") or "").strip()
    options = body.get("options") or []
    if not question or not options:
        return JSONResponse({"ok": False, "error": "question and options required"}, status_code=400)

    session = await registry.get(session_id)
    if not session:
        return JSONResponse({"ok": False, "error": "Session not found"}, status_code=404)

    await _post_question_card(session_id, {
        "question": question,
        "header": body.get("header") or "",
        "multiSelect": bool(body.get("multiSelect")),
        "options": options,
    }, int(body.get("question_index") or 0), int(body.get("question_count") or 1))
    return JSONResponse({"ok": True})


async def _post_question_card(session_id: str, q: dict, index: int, count: int, tool_use_id: str = "") -> None:
    """A click-to-answer card for one AskUserQuestion question."""
    session = await registry.get(session_id)
    if not session:
        return
    options = [{"label": o.get("label", ""), "description": o.get("description", "")}
               for o in (q.get("options") or []) if isinstance(o, dict)]
    entry = {
        "type": "transcript",
        "speaker": "question",
        "text": q.get("question") or "",
        "session_id": session_id,
        "session_name": session.name,
        "ts": time.time(),
        "question": {
            "question": q.get("question") or "",
            "header": q.get("header") or "",
            "multiSelect": bool(q.get("multiSelect")),
            "options": options,
            "question_index": index,
            "question_count": count,
            **({"tool_use_id": tool_use_id} if tool_use_id else {}),
        },
    }
    await _broadcast_json(entry)
    # Buffered so reconnecting clients still see the open question.
    _buffer_entry_raw(session_id, entry)


@app.post("/api/sessions/{session_id}/clear-context")
async def clear_context_session(session_id: str, request: Request):
    """Send /clear to a Claude session to reset conversation context."""
    _require_auth(request)
    result = await _session_action(session_id, "clear")
    if result.get("ok"):
        return JSONResponse({"success": True})
    return JSONResponse({"error": result.get("error", "Clear context failed")}, status_code=500)


@app.post("/api/sessions/{session_id}/compact")
async def compact_session(session_id: str, request: Request):
    """Send /compact to a Claude session to compact conversation context."""
    _require_auth(request)
    result = await _session_action(session_id, "compact")
    if result.get("ok"):
        return JSONResponse({"success": True})
    return JSONResponse({"error": result.get("error", "Compact failed")}, status_code=500)


@app.post("/api/sessions/{session_id}/model")
async def change_model(session_id: str, request: Request):
    """Switch the Claude model in a session (an alias from /api/models)."""
    _require_auth(request)
    body = await request.json()
    model = body.get("model", "")
    if not model:
        return JSONResponse({"error": "model is required"}, status_code=400)
    result = await _session_action(session_id, "model", model=model)
    if result.get("ok"):
        return JSONResponse({"success": True})
    return JSONResponse({"error": result.get("error", "Model change failed")}, status_code=500)


@app.post("/api/sessions/{session_id}/effort")
async def change_effort(session_id: str, request: Request):
    """Switch the Claude Code effort level via /effort <level>."""
    _require_auth(request)
    body = await request.json()
    level = body.get("level", "")
    if level not in ("low", "medium", "high", "max", "xhigh"):
        return JSONResponse({"error": "invalid effort level"}, status_code=400)
    result = await _session_action(session_id, "effort", level=level)
    if result.get("ok"):
        return JSONResponse({"success": True})
    return JSONResponse({"error": result.get("error", "Effort change failed")}, status_code=500)


# Fallback list used when ANTHROPIC_API_KEY is unset or the live call fails.
# Matches Claude Code's current top-of-list options so the selector still works
# offline / unconfigured.
_MODELS_FALLBACK = [
    {"id": "claude-opus-4-7", "display_name": "Opus 4.7"},
    {"id": "claude-opus-4-6", "display_name": "Opus 4.6"},
    {"id": "claude-sonnet-4-6", "display_name": "Sonnet 4.6"},
    {"id": "claude-haiku-4-5", "display_name": "Haiku 4.5"},
]

_models_cache: list[dict] | None = None
_models_cache_ts: float = 0.0
_MODELS_CACHE_TTL = 3600  # 1 hour


def _filter_model_id(model_id: str) -> bool:
    """Drop dated snapshots (e.g. `claude-opus-4-5-20250929`) and retired aliases.

    Keeps canonical model IDs only — the ones a user would actually want to
    select in a dropdown.
    """
    # Dated snapshot — trailing 8-digit date
    import re as _re
    if _re.search(r"-\d{8}$", model_id):
        return False
    # Older 3.x snapshots / retired families
    if model_id.startswith("claude-2") or model_id.startswith("claude-instant"):
        return False
    return True


async def _fetch_anthropic_models() -> list[dict]:
    """Fetch available models from the Anthropic API with caching.

    Returns the fallback list if no API key is configured or the call fails.
    """
    global _models_cache, _models_cache_ts

    now = time.time()
    if _models_cache is not None and (now - _models_cache_ts) < _MODELS_CACHE_TTL:
        return _models_cache

    if not ANTHROPIC_API_KEY:
        return _MODELS_FALLBACK

    try:
        client = get_http_client()
        resp = await client.get(
            f"{ANTHROPIC_API_URL}/models",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
            },
            params={"limit": 1000},
            timeout=10.0,
        )
        resp.raise_for_status()
        raw = resp.json().get("data", [])
    except Exception as e:
        print(f"[server] Failed to fetch Anthropic models: {e}")
        if _models_cache is not None:
            return _models_cache
        return _MODELS_FALLBACK

    models = []
    for m in raw:
        mid = m.get("id", "")
        if not mid or not _filter_model_id(mid):
            continue
        models.append({
            "id": mid,
            "display_name": m.get("display_name") or mid,
        })

    if not models:
        return _MODELS_FALLBACK

    _models_cache = models
    _models_cache_ts = now
    print(f"[server] Loaded {len(models)} models from Anthropic (filtered from {len(raw)} total)")
    return models


@app.get("/api/models")
async def list_models(request: Request):
    """List available Claude models for the model-selector dropdown.

    Sources from the Anthropic API when ANTHROPIC_API_KEY is configured;
    otherwise returns a curated fallback list. Cached for an hour.
    """
    _require_auth(request, "listen")
    # A session's bridge reports the model choices its Claude Code offers,
    # which is always current; the API list is for pre-bridge sessions.
    session_id = request.query_params.get("session_id") or ""
    session = await registry.get(session_id) if session_id else None
    options = (session.info.get("model_options") if session else None) or []
    if options:
        return JSONResponse({
            "models": [{"id": o, "display_name": _model_alias_label(o)} for o in options],
            "source": "session",
        })
    models = await _fetch_anthropic_models()
    return JSONResponse({"models": models})


@app.get("/api/sessions/{session_id}/context")
async def get_context_usage(session_id: str, request: Request):
    """Get context window usage for a Claude session via daemon IPC."""
    _require_auth(request, "listen")
    session = await registry.get(session_id)
    bridged = _bridge_usage_payload(session) if session else None
    if bridged:
        return JSONResponse(bridged)
    result = await _daemon_ipc({"cmd": "context-usage", "session_id": session_id})
    if result.get("ok"):
        # Strip the "ok" key from the response — frontend doesn't need it
        return JSONResponse({k: v for k, v in result.items() if k != "ok"})
    return JSONResponse({"error": result.get("error", "Context usage not available")}, status_code=404)


@app.post("/api/sessions/{session_id}/restart")
async def restart_session_endpoint(session_id: str, request: Request):
    """Kill + respawn a session via daemon."""
    _require_auth(request)
    result = await _daemon_ipc({"cmd": "restart-session", "session_id": session_id})
    if result.get("ok"):
        return JSONResponse(result)
    return JSONResponse({"error": result.get("error", "Restart failed")}, status_code=500)


@app.post("/api/sessions/restart-all")
async def restart_all_sessions_endpoint(request: Request):
    """Kill + respawn every managed session via daemon."""
    _require_auth(request)
    result = await _daemon_ipc({"cmd": "restart-all-sessions"})
    if result.get("ok"):
        return JSONResponse(result)
    return JSONResponse({"error": result.get("error", "Restart-all failed")}, status_code=500)


@app.patch("/api/sessions/{session_id}/name")
async def rename_session(session_id: str, request: Request):
    """Update a session's display name."""
    _require_auth(request)
    body = await request.json()
    name = body.get("name", "").strip()
    if not name:
        return JSONResponse({"error": "name is required"}, status_code=400)
    if await registry.rename(session_id, name):
        await _broadcast_sessions()
        return JSONResponse({"ok": True})
    return JSONResponse({"error": "Session not found"}, status_code=404)

@app.post("/api/sessions/reconnect")
async def reconnect_session_endpoint(request: Request):
    """Send reconnect attempt to a session via daemon.

    Accepts session_id (preferred) or cwd (fallback) to identify the session.
    """
    _require_auth(request)
    body = await request.json()
    session_id = body.get("session_id", "").strip()
    cwd = body.get("cwd", "").strip()
    if not session_id and not cwd:
        return JSONResponse({"error": "session_id or cwd is required"}, status_code=400)
    result = await _daemon_ipc({"cmd": "reconnect-session", "session_id": session_id, "cwd": cwd})
    if result.get("ok"):
        return JSONResponse(result)
    return JSONResponse({"error": result.get("error", "Reconnect failed")}, status_code=500)

async def _broadcast_metadata_update(metadata: dict):
    """Broadcast a session_metadata_updated message to all connected web clients."""
    msg = json.dumps({"type": "session_metadata_updated", "metadata": metadata})
    for client_ws in list(_clients.values()):
        try:
            await client_ws.send_text(msg)
        except Exception:
            pass


@app.get("/api/session-metadata")
async def get_all_session_metadata(request: Request):
    """Return all server-side session metadata (display names, color/voice overrides)."""
    _require_auth(request, "listen")
    metadata = await metadata_store.get_all()
    return JSONResponse({"metadata": metadata})


@app.put("/api/session-metadata/{session_id}")
async def upsert_session_metadata(session_id: str, request: Request):
    """Create or update session metadata (display_name, hue_override, voice_override)."""
    _require_auth(request)
    body = await request.json()

    display_name = body.get("display_name")
    hue_override = body.get("hue_override")

    # Allow explicitly clearing values by passing null
    if display_name is not None and not isinstance(display_name, str):
        return JSONResponse({"error": "display_name must be a string"}, status_code=400)
    if hue_override is not None and not isinstance(hue_override, (int, float)):
        return JSONResponse({"error": "hue_override must be a number"}, status_code=400)

    extra = {}
    if "voice_override" in body:
        voice = body["voice_override"]
        if voice is not None and not isinstance(voice, str):
            return JSONResponse({"error": "voice_override must be a string"}, status_code=400)
        extra["voice_override"] = voice or None  # null or "" clears it

    hue_int = int(hue_override) if hue_override is not None else None
    updated = await metadata_store.set(session_id, display_name=display_name, hue_override=hue_int, **extra)
    await _broadcast_metadata_update(updated)
    return JSONResponse({"ok": True, "metadata": updated})


@app.delete("/api/session-metadata/{session_id}")
async def delete_session_metadata(session_id: str, request: Request):
    """Delete session metadata for a given session."""
    _require_auth(request)
    deleted = await metadata_store.delete(session_id)
    if not deleted:
        return JSONResponse({"error": "Metadata not found"}, status_code=404)
    # Broadcast removal to clients
    await _broadcast_metadata_update({"session_id": session_id, "display_name": None, "hue_override": None, "voice_override": None, "updated_at": None})
    return JSONResponse({"ok": True})


@app.get("/api/token")
async def get_token(request: Request, room: str = "multiplexer", identity: str = ""):
    """Generate a LiveKit JWT for client connection.

    Listen-scope devices get a subscribe-only grant (no mic).  Clients may not
    take the relay agent's identity: UIs play that participant's audio as
    Claude's voice, so a spoofed one could speak as Claude.
    """
    device = _require_auth(request, "listen")
    if identity.startswith("relay-agent"):
        return JSONResponse({"error": "identity is reserved"}, status_code=400)
    can_publish = auth.scope_allows(device.get("scope"), "speak")

    try:
        from livekit.api import AccessToken, VideoGrants
    except ImportError:
        return JSONResponse(
            {"error": "livekit-api not installed"},
            status_code=500,
        )

    if not identity:
        identity = f"client-{uuid.uuid4().hex[:6]}"

    jwt_token = (
        AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_grants(VideoGrants(room_join=True, room=room, can_publish=can_publish, can_publish_data=can_publish))
        .to_jwt()
    )

    # Return the relay server's own URL as the LiveKit endpoint.
    # The relay proxies /livekit/* to the local LiveKit server, so remote
    # clients (phones, ngrok tunnels) reach LiveKit through a single port.
    host = request.headers.get("host", f"localhost:{RELAY_PORT}")
    # Use wss when behind a TLS-terminating proxy (e.g. ngrok)
    scheme = "wss" if request.headers.get("x-forwarded-proto") == "https" else "ws"
    livekit_url = f"{scheme}://{host}/livekit"

    return JSONResponse({
        "token": jwt_token,
        "url": livekit_url,
        "room": room,
        "identity": identity,
    })


# --- WebSocket: Web Clients ---

# Scope each /ws/client message needs (auth.py).  Unknown types need full control.
_WS_MESSAGE_SCOPES = {
    "pong": "listen",
    "connect_session": "listen",
    "disconnect_session": "listen",
    "audio_subscribe": "listen",
    "text_message": "speak",
    "interrupt": "speak",
    "answer_question": "speak",
    "answer_permission": "control",
    "capture_terminal": "control",
    "terminal_input": "control",
    "terminal_resize": "control",
    "terminal_stream_start": "control",
    "terminal_stream_stop": "control",
}


@app.websocket("/ws/client")
async def client_ws(ws: WebSocket):
    """WebSocket endpoint for web client connections.

    Protocol:
    - Client sends: {type: "connect_session", session_id}
    - Client sends: {type: "disconnect_session"}
    - Server sends: {type: "sessions", sessions: [...]}
    - Server sends: {type: "transcript", speaker, text, session_id}
    - Server sends: {type: "agent_status", state, activity, timestamp}
    """
    # Auth check on WebSocket handshake
    device = _get_ws_device(ws)
    if not device:
        await ws.close(code=4001, reason="Authentication required")
        return

    await ws.accept(subprotocol=_offered_token_protocol(ws))
    client_id = f"client-{uuid.uuid4().hex[:6]}"
    device_name = device.get("device_name", "Unknown")
    _clients[client_id] = ws
    connected_session_id = None
    terminal_stream_task: Optional[asyncio.Task] = None

    try:
        # Send current session list on connect
        sessions = await registry.list_sessions()
        await ws.send_text(json.dumps({"type": "sessions", "sessions": sessions}))

        while True:
            try:
                raw = await asyncio.wait_for(ws.receive_text(), timeout=30.0)
            except asyncio.TimeoutError:
                # No message for 30s — send keepalive ping to prevent
                # NAT/mobile idle timeout from silently killing connection
                try:
                    await ws.send_text(json.dumps({"type": "ping"}))
                except Exception:
                    break  # Connection dead
                continue

            data = json.loads(raw)
            msg_type = data.get("type")

            needed = _WS_MESSAGE_SCOPES.get(msg_type, auth.FULL_SCOPE)
            if not auth.scope_allows(device.get("scope"), needed):
                await ws.send_text(json.dumps({
                    "type": "error",
                    "message": f"{msg_type} requires {needed} scope",
                }))
                continue

            if msg_type == "pong":
                continue  # Keepalive response from client

            if msg_type == "connect_session":
                # Disconnect this client from its current session if any
                if connected_session_id:
                    await registry.disconnect_client(connected_session_id, client_id)

                session_id = data["session_id"]
                success = await registry.connect_client(session_id, client_id, device_name)
                connected_session_id = session_id if success else None

                session_data = await registry.get(session_id) if success else None
                msg = {
                    "type": "session_connected" if success else "session_not_found",
                    "session_id": session_id,
                }
                if session_data:
                    msg["session_name"] = session_data.name
                await ws.send_text(json.dumps(msg))
                # Send current agent status so new clients see the real state
                if success and _agent:
                    status = _agent.get_current_status(session_id)
                    await ws.send_text(json.dumps({
                        "type": "agent_status",
                        "state": status.get("state", "idle"),
                        "activity": status.get("activity"),
                        "timestamp": time.time(),
                    }))

                # Send current task list snapshot so reconnecting clients
                # see what Claude is currently working on.
                if success and _task_lists.get(session_id):
                    await ws.send_text(json.dumps({
                        "type": "task_list",
                        "session_id": session_id,
                        "tasks": _task_list_snapshot(session_id),
                        "ts": time.time(),
                    }))

                # Send current PR list snapshot so reconnecting clients see
                # PRs opened earlier in the session.
                if success and _pr_lists.get(session_id):
                    await ws.send_text(json.dumps({
                        "type": "pr_list",
                        "session_id": session_id,
                        "prs": _pr_list_snapshot(session_id),
                        "ts": time.time(),
                    }))

                # Send buffered transcripts so reconnecting clients can catch up
                if success and session_id in _transcript_buffers:
                    buf = _transcript_buffers[session_id]
                    if buf:
                        await ws.send_text(json.dumps({
                            "type": "transcript_sync",
                            "session_id": session_id,
                            "session_name": session_data.name if session_data else session_id,
                            "entries": buf,
                        }))
                await _broadcast_sessions()

            elif msg_type == "text_message":
                # User typed a text message — forward to session via voice queue
                text = data.get("text", "").strip()
                if text and connected_session_id:
                    session = await registry.get(connected_session_id)
                    if session:
                        # Check if session is stale (Claude Code disconnected)
                        if session.is_stale:
                            # Session has gone stale — Claude Code must reconnect
                            await ws.send_text(json.dumps({
                                "type": "session_disconnected",
                                "session_id": connected_session_id,
                                "reason": "Claude Code session idle timeout",
                            }))
                            await registry.disconnect_client(connected_session_id, client_id)
                            connected_session_id = None
                        else:
                            try:
                                if not await _deliver_text(connected_session_id, text, source="text"):
                                    continue
                                # Set agent to thinking state
                                if _agent:
                                    _spawn_background(_agent.handle_text_message(connected_session_id, text, client_id))
                                # Broadcast transcript
                                await _notify_client_transcript(connected_session_id, "user", text)
                            except Exception as e:
                                print(f"Failed to inject text for session {connected_session_id}: {e}")
                                await ws.send_text(json.dumps({
                                    "type": "session_disconnected",
                                    "session_id": connected_session_id,
                                    "reason": "Failed to send message",
                                }))
                                await registry.disconnect_client(connected_session_id, client_id)
                                connected_session_id = None

            elif msg_type == "interrupt":
                # User pressed interrupt (mic tap during speaking or thinking,
                # or the dedicated interrupt control). Cancel any in-flight
                # TTS AND force the agent state back toward idle so the user
                # isn't stuck waiting for a Stop hook that may never fire.
                if connected_session_id and _agent:
                    room = _agent.get_room(connected_session_id)
                    if room:
                        _spawn_background(room.cancel_tts())
                    _spawn_background(_agent.handle_claude_listening(connected_session_id))

            elif msg_type == "answer_permission":
                # User clicked Approve / Allow-always / Deny on a
                # permission card.  Claude Code's permission picker is:
                #   1 = Allow once
                #   2 = Allow & don't ask again this session
                #   Esc or "3" = Deny
                bridged = connected_session_id and await registry.get(connected_session_id)
                if bridged and bridged.has_bridge:
                    # The bridge holds the ask open and applies the answer.
                    request_id = data.get("request_id") or ""
                    choice = (data.get("choice") or "").strip()
                    approves_plan = request_id in _plan_requests and choice != "deny"
                    _plan_requests.discard(request_id)
                    if approves_plan:
                        # Claude Code takes a plan's approval only from its own
                        # dialog, so let go of the ask and press the dialog's "Yes".
                        choice = "terminal"
                    _answer_permission(request_id, choice)
                    bridge_hub.send(connected_session_id, {
                        "type": "permission.answer", "request_id": request_id, "choice": choice,
                    })
                    if approves_plan:
                        await asyncio.sleep(0.3)
                        await _daemon_ipc({"cmd": "send-keys", "session_id": connected_session_id, "keys": "1"})
                elif connected_session_id:
                    choice = (data.get("choice") or "").strip()
                    if choice in ("allow", "allow_always"):
                        keys = "1" if choice == "allow" else "2"
                        await _daemon_ipc({
                            "cmd": "send-keys",
                            "session_id": connected_session_id,
                            "keys": keys,
                        })
                        await asyncio.sleep(0.2)
                        await _daemon_ipc({
                            "cmd": "send-keys",
                            "session_id": connected_session_id,
                            "special_key": "Enter",
                        })
                    elif choice == "deny":
                        # Escape dismisses the picker and sends Claude
                        # the "no, tell me what to do differently" path.
                        await _daemon_ipc({
                            "cmd": "send-keys",
                            "session_id": connected_session_id,
                            "special_key": "Escape",
                        })

            elif msg_type == "answer_question":
                # User clicked an option on an AskUserQuestion card.
                # Claude Code's picker auto-confirms on the number keypress —
                # do NOT send a trailing Enter on intermediate questions, or
                # it leaks into the next picker and auto-confirms its default.
                # On the FINAL question, Claude Code shows a "Submit (1) /
                # Cancel (2)" prompt and waits for Enter — `submit_after`
                # tells us to press Enter after a short delay.
                bridged = connected_session_id and await registry.get(connected_session_id)
                if bridged and bridged.has_bridge:
                    bridge_hub.send(connected_session_id, {
                        "type": "question.answer",
                        "tool_use_id": data.get("tool_use_id") or "",
                        "question_index": int(data.get("question_index") or 0),
                        "label": data.get("label") or "",
                    })
                elif connected_session_id:
                    try:
                        option_index = int(data.get("option_index"))
                    except (TypeError, ValueError):
                        option_index = -1
                    if option_index >= 0:
                        selection = str(option_index + 1)
                        await _daemon_ipc({
                            "cmd": "send-keys",
                            "session_id": connected_session_id,
                            "keys": selection,
                        })
                        if data.get("submit_after"):
                            await asyncio.sleep(0.3)
                            await _daemon_ipc({
                                "cmd": "send-keys",
                                "session_id": connected_session_id,
                                "special_key": "Enter",
                            })

            elif msg_type == "terminal_input":
                # Send keystrokes to the connected session's tmux pane
                if connected_session_id:
                    keys = data.get("keys", "")
                    special_key = data.get("special_key", "")
                    result = await _daemon_ipc({
                        "cmd": "send-keys",
                        "session_id": connected_session_id,
                        "keys": keys,
                        "special_key": special_key,
                    })
                    # Immediately capture terminal so UI updates fast
                    if result.get("ok"):
                        await asyncio.sleep(0.1)  # Tiny delay for output to render
                        capture = await _daemon_ipc({
                            "cmd": "capture-terminal",
                            "session_id": connected_session_id,
                            "lines": 50,
                        })
                        if capture.get("ok"):
                            await ws.send_text(json.dumps({
                                "type": "terminal_snapshot",
                                "session_id": connected_session_id,
                                "content": capture["output"],
                                "timestamp": time.time(),
                            }))

            elif msg_type == "terminal_resize":
                # Resize the tmux pane to match the web terminal's new
                # xterm dimensions after a refit.  Keeps the shell from
                # wrapping at the old column width.
                if connected_session_id:
                    try:
                        cols = int(data.get("cols") or 0)
                        rows = int(data.get("rows") or 0)
                    except (TypeError, ValueError):
                        cols = rows = 0
                    if cols > 0 and rows > 0:
                        await _daemon_ipc({
                            "cmd": "resize-pane",
                            "session_id": connected_session_id,
                            "cols": cols,
                            "rows": rows,
                        })

            elif msg_type == "capture_terminal":
                # Capture terminal snapshot from daemon — bypasses Claude entirely
                if connected_session_id:
                    lines = int(data.get("lines", 50))
                    result = await _daemon_ipc({
                        "cmd": "capture-terminal",
                        "session_id": connected_session_id,
                        "lines": lines,
                    })
                    if result.get("ok"):
                        await ws.send_text(json.dumps({
                            "type": "terminal_snapshot",
                            "session_id": connected_session_id,
                            "content": result["output"],
                            "timestamp": time.time(),
                        }))
                    else:
                        await ws.send_text(json.dumps({
                            "type": "terminal_snapshot",
                            "session_id": connected_session_id,
                            "content": None,
                            "error": result.get("error", "Capture failed"),
                            "timestamp": time.time(),
                        }))

            elif msg_type == "terminal_stream_start":
                # Start streaming terminal output with ANSI escapes
                if connected_session_id:
                    # Cancel any existing stream task for this client
                    if terminal_stream_task and not terminal_stream_task.done():
                        terminal_stream_task.cancel()
                        try:
                            await terminal_stream_task
                        except (asyncio.CancelledError, Exception):
                            pass

                    async def _stream_terminal(sid: str, target_ws: WebSocket):
                        """Background task: poll tmux with ANSI and send terminal_data."""
                        prev_content = ""
                        try:
                            while True:
                                # Lines of history above the visible pane: how far back the
                                # live terminal can scroll (the client holds only the latest).
                                result = await _daemon_ipc({
                                    "cmd": "capture-terminal-ansi",
                                    "session_id": sid,
                                    "lines": 150,
                                })
                                content = result.get("content", "")
                                if content and content != prev_content:
                                    prev_content = content
                                    await target_ws.send_text(json.dumps({
                                        "type": "terminal_data",
                                        "data": content,
                                    }))
                                await asyncio.sleep(0.15)
                        except (asyncio.CancelledError, WebSocketDisconnect):
                            pass
                        except Exception as e:
                            print(f"[terminal_stream] error: {e}")

                    terminal_stream_task = asyncio.create_task(
                        _stream_terminal(connected_session_id, ws)
                    )

            elif msg_type == "terminal_stream_stop":
                # Stop streaming terminal output
                if terminal_stream_task and not terminal_stream_task.done():
                    terminal_stream_task.cancel()
                    try:
                        await terminal_stream_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    terminal_stream_task = None

            elif msg_type == "audio_subscribe":
                # Opt in/out of binary TTS audio frames (speech_stream.py).
                if data.get("enabled", True):
                    _audio_subscribers.add(client_id)
                else:
                    _audio_subscribers.discard(client_id)

            elif msg_type == "disconnect_session":
                if connected_session_id:
                    await registry.disconnect_client(connected_session_id, client_id)
                    connected_session_id = None
                    await _broadcast_sessions()

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"Client WebSocket error: {e}")
    finally:
        # Clean up terminal stream task
        if terminal_stream_task and not terminal_stream_task.done():
            terminal_stream_task.cancel()
            try:
                await terminal_stream_task
            except (asyncio.CancelledError, Exception):
                pass
        if connected_session_id:
            await registry.disconnect_client(connected_session_id, client_id)
        _clients.pop(client_id, None)
        _audio_subscribers.discard(client_id)
        await _broadcast_sessions()


_daemon_health_cache: dict[str, str] = {}
_daemon_health_cache_ts: float = 0.0
_DAEMON_HEALTH_CACHE_TTL = 8.0  # seconds


async def _get_daemon_session_health() -> dict[str, str]:
    """Fetch session health info from the daemon (cached, 8s TTL). Returns {relay_session_id: health_status}."""
    global _daemon_health_cache, _daemon_health_cache_ts
    now = time.time()
    if _daemon_health_cache and (now - _daemon_health_cache_ts) < _DAEMON_HEALTH_CACHE_TTL:
        return _daemon_health_cache
    try:
        result = await _daemon_ipc({"cmd": "list"})
        if result.get("ok"):
            _daemon_health_cache = {
                s["relay_session_id"]: s["status"]
                for s in result.get("sessions", [])
                if s.get("relay_session_id")
            }
            _daemon_health_cache_ts = now
            return _daemon_health_cache
    except Exception:
        pass
    # Return stale cache if available
    return _daemon_health_cache


async def _broadcast_sessions():
    """Send updated session list to all connected web clients."""
    sessions = await registry.list_sessions()
    # Augment with daemon health info if available
    try:
        health_map = await _get_daemon_session_health()
        if health_map:
            for s in sessions:
                sid = s.get("session_id")
                if sid in health_map:
                    s["health"] = health_map[sid]
                    s["daemon_managed"] = True
    except Exception:
        pass
    msg = json.dumps({"type": "sessions", "sessions": sessions})
    for client_ws in list(_clients.values()):
        try:
            await client_ws.send_text(msg)
        except Exception:
            pass
    for s in sessions:
        session = await registry.get(s["session_id"])
        if session:
            await _push_bridge_clients(session)


# --- LiveKit proxy ---
# Proxies WebSocket and HTTP requests from /livekit/* to the local LiveKit
# server so that remote clients (phones, ngrok) can reach LiveKit through the
# relay server's single port.

from urllib.parse import urlparse as _urlparse

_lk_parsed = _urlparse(LIVEKIT_URL)
_LK_HOST = _lk_parsed.hostname or "127.0.0.1"
_LK_PORT = _lk_parsed.port or 7880


@app.websocket("/livekit/{path:path}")
async def livekit_ws_proxy(ws: WebSocket, path: str):
    """Proxy WebSocket connections to the local LiveKit server."""
    await ws.accept()

    import websockets

    # Build target URL with query string
    query = str(ws.scope.get("query_string", b""), "utf-8")
    target = f"ws://{_LK_HOST}:{_LK_PORT}/{path}"
    if query:
        target += f"?{query}"

    lk_ws = None
    try:
        async with websockets.connect(target) as lk_ws:
            async def client_to_lk():
                try:
                    while True:
                        data = await ws.receive()
                        if "text" in data:
                            await lk_ws.send(data["text"])
                        elif "bytes" in data:
                            await lk_ws.send(data["bytes"])
                except Exception:
                    pass

            async def lk_to_client():
                try:
                    async for msg in lk_ws:
                        if isinstance(msg, bytes):
                            await ws.send_bytes(msg)
                        else:
                            await ws.send_text(msg)
                except Exception:
                    pass

            try:
                await asyncio.gather(client_to_lk(), lk_to_client())
            except Exception:
                pass
    except Exception:
        pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass


@app.api_route("/livekit/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def livekit_http_proxy(request: Request, path: str):
    """Proxy HTTP requests (e.g. /validate) to the local LiveKit server."""
    target = f"http://{_LK_HOST}:{_LK_PORT}/{path}"
    query = str(request.url.query)
    if query:
        target += f"?{query}"

    try:
        client = get_http_client()
        resp = await client.request(
            method=request.method,
            url=target,
            content=await request.body(),
            headers={k: v for k, v in request.headers.items() if k.lower() not in ("host", "transfer-encoding")},
            timeout=10.0,
        )
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=dict(resp.headers),
            media_type=resp.headers.get("content-type")
        )
    except Exception as e:
        return Response(content=str(e), status_code=502)


# --- Static file serving (React web app) ---

# Semaphore to limit concurrent static file requests and prevent FD exhaustion
_static_file_semaphore = asyncio.Semaphore(16)

class LimitedStaticFiles(StaticFiles):
    """StaticFiles with concurrency limiting and cache control headers."""

    async def __call__(self, scope, receive, send):
        async def send_with_cache(message):
            if message.get("type") == "http.response.start":
                path = scope.get("path", "")
                headers = dict(message.get("headers", []))
                # Hashed assets (e.g. /assets/index-abc123.js) can be cached forever
                if "/assets/" in path:
                    message["headers"] = list(message.get("headers", [])) + [
                        (b"cache-control", b"public, max-age=31536000, immutable"),
                    ]
                else:
                    # HTML and other files: always revalidate
                    message["headers"] = list(message.get("headers", [])) + [
                        (b"cache-control", b"no-cache"),
                    ]
            await send(message)

        async with _static_file_semaphore:
            await super().__call__(scope, receive, send_with_cache)

# VMUX_WEB_DIST lets the daemon point to a managed path that auto-updates can replace.
# Falls back to the path relative to this file (dev / source-tree installs).
_web_dist_env = os.environ.get("VMUX_WEB_DIST", "")
web_dist = Path(_web_dist_env) if _web_dist_env else Path(__file__).parent.parent / "web" / "dist"
if web_dist.exists():
    app.mount("/", LimitedStaticFiles(directory=str(web_dist), html=True), name="web")
else:
    @app.get("/")
    async def index():
        return JSONResponse({
            "status": "running",
            "message": "Claude Voice Multiplexer relay server. Web app not built yet — run 'npm run build' in web/.",
        })


# Wrap the entire ASGI app in a top-level error guard.
# This is the last line of defense: any SSE disconnect RuntimeErrors that
# escape the sub-app _ASGIErrorGuard (e.g. from starlette middleware cleanup
# or send-callback chains) are caught here before reaching uvicorn.
app = _TopLevelASGIGuard(
    OriginCheckMiddleware(app, parse_allowed_origins(ALLOWED_ORIGINS))
)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=RELAY_HOST, port=RELAY_PORT)
