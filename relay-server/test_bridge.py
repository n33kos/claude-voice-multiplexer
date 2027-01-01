"""BridgeHub command queues and session capabilities."""
import asyncio
import time

import pytest

from bridge import BridgeHub
from registry import Session


def run(coro):
    return asyncio.run(coro)


def test_commands_arrive_in_order_and_are_not_repeated():
    async def go():
        hub = BridgeHub()
        assert hub.attach("s", "b1") is True
        hub.send("s", {"type": "prompt", "text": "one"})
        hub.send("s", {"type": "prompt", "text": "two"})
        first = await hub.poll("s", "b1", after=0, timeout=0.1)
        assert [c["text"] for c in first["commands"]] == ["one", "two"]
        last = first["commands"][-1]["seq"]
        again = await hub.poll("s", "b1", after=last, timeout=0.1)
        assert again["commands"] == []
    run(go())


def test_poll_wakes_when_a_command_is_sent():
    async def go():
        hub = BridgeHub()
        hub.attach("s", "b1")
        waiter = asyncio.create_task(hub.poll("s", "b1", after=0, timeout=5))
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        hub.send("s", {"type": "abort"})
        result = await waiter
        assert result["commands"][0]["type"] == "abort"
        assert time.monotonic() - t0 < 1
    run(go())


def test_a_new_bridge_supersedes_the_old_one():
    async def go():
        hub = BridgeHub()
        hub.attach("s", "old")
        hub.send("s", {"type": "prompt", "text": "for old"})
        assert hub.attach("s", "new") is True
        assert (await hub.poll("s", "old", after=0, timeout=0.1))["superseded"] is True
        # Commands meant for the old process don't replay into the new one.
        assert (await hub.poll("s", "new", after=0, timeout=0.1))["commands"] == []
    run(go())


def test_reattaching_the_same_bridge_keeps_its_queue():
    async def go():
        hub = BridgeHub()
        hub.attach("s", "b1")
        hub.send("s", {"type": "prompt", "text": "keep"})
        assert hub.attach("s", "b1") is False
        assert len((await hub.poll("s", "b1", after=0, timeout=0.1))["commands"]) == 1
    run(go())


def test_unknown_session_asks_the_bridge_to_reregister():
    result = run(BridgeHub().poll("s", "b1", after=0, timeout=0.1))
    assert result.get("reregister") is True
    assert result["superseded"] is False


def test_send_without_a_bridge_fails():
    assert BridgeHub().send("s", {"type": "abort"}) is False


def _session(**kw):
    return Session(session_id="s", name="n", cwd="/x", dir_name="x", **kw)


def test_capabilities_managed_without_bridge_use_daemon_paths():
    caps = _session(managed=True).capabilities
    assert {"kill", "restart", "terminal", "prompt", "model"} <= set(caps)


def test_capabilities_unmanaged_bridge_has_no_tmux_actions():
    s = _session(managed=False)
    s.bridge_id = "b"
    s.bridge_seen_at = time.time()
    caps = set(s.capabilities)
    assert {"prompt", "interrupt", "model", "effort", "answer"} <= caps
    assert not caps & {"kill", "restart", "terminal", "hard_interrupt"}


def test_a_silent_bridge_stops_counting():
    s = _session(managed=False)
    s.bridge_id = "b"
    s.bridge_seen_at = time.time() - 3600
    assert s.has_bridge is False
