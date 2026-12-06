"""A WebSocket client that stops reading must not stall the hub.

The hub used to hold its lock while it sent a frame to every client in
turn. One client that stopped reading blocked that send, every later
broadcast (so /api/v1/adjudicate and /api/v1/transition, which await a
broadcast) and every new connection. These tests drive the hub with fake
sockets: one whose send never returns, one whose send fails, and healthy
ones. They need no server and no network.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

R5_ROOT = Path(__file__).resolve().parents[1] / "r5_hardened" / "IRON_OMEGA_R5"
sys.path.insert(0, str(R5_ROOT))
try:
    from r5_websocket.hub import ws_hub
    from r5_websocket.hub.ws_hub import WebSocketHub, build_frame
finally:
    sys.path.remove(str(R5_ROOT))

# Room for the event loop on a slow CI runner, on top of the send timeout.
MARGIN = 0.75


class FakeSocket:
    """Records frames. ``stall_from`` and ``fail_from`` count sends, from 0."""

    def __init__(self, stall_from=None, fail_from=None, stall_close=False, ignore_cancel=0.0):
        self.stall_from = stall_from
        self.fail_from = fail_from
        self.stall_close = stall_close
        self.ignore_cancel = ignore_cancel
        self.send_calls = 0
        self.received = []
        self.closed = []
        self.send_cancelled = False

    async def accept(self, subprotocol=None):
        return None

    async def send_text(self, text):
        index = self.send_calls
        self.send_calls += 1
        if self.stall_from is not None and index >= self.stall_from:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.send_cancelled = True
                if not self.ignore_cancel:
                    raise
                # A send that keeps running for a while after it is cancelled.
                await asyncio.sleep(self.ignore_cancel)
                return
        if self.fail_from is not None and index >= self.fail_from:
            raise ConnectionResetError("peer went away")
        self.received.append(text)

    async def close(self, code=1000, reason=None):
        self.closed.append(code)
        if self.stall_close:
            await asyncio.Event().wait()


def _frame(sequence):
    return build_frame("TEST", {"n": sequence}, sequence)


async def _hub_with(*sockets, send_timeout=None, close_timeout=None):
    hub = WebSocketHub()
    if send_timeout is not None:
        hub.send_timeout = send_timeout
    if close_timeout is not None:
        hub.close_timeout = close_timeout
    for socket in sockets:
        await hub.connect(socket)
    return hub


def test_the_default_send_timeout_is_two_seconds_and_bounds_a_broadcast():
    async def scenario():
        stalled, healthy = FakeSocket(stall_from=1), FakeSocket()
        hub = await _hub_with(stalled, healthy)
        started = time.monotonic()
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=2.0 + MARGIN)
        return time.monotonic() - started, hub, healthy

    elapsed, hub, healthy = asyncio.run(scenario())
    assert elapsed < 2.0 + MARGIN
    assert ws_hub.BROADCAST_SEND_TIMEOUT_SECONDS == 2.0
    assert hub.send_timeout == 2.0
    assert 1.9 <= elapsed
    assert [json.loads(text)["type"] for text in healthy.received] == ["CONNECTED", "TEST"]
    assert hub.connection_count == 1


def test_a_stalled_or_failing_client_is_removed_and_the_healthy_one_gets_the_frame():
    async def scenario():
        stalled, failing, healthy = FakeSocket(stall_from=1), FakeSocket(fail_from=1), FakeSocket()
        hub = await _hub_with(stalled, failing, healthy, send_timeout=0.3)
        started = time.monotonic()
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.3 + MARGIN)
        elapsed = time.monotonic() - started
        calls = (stalled.send_calls, failing.send_calls)
        # The next broadcast goes to the healthy client only, at once.
        started = time.monotonic()
        await asyncio.wait_for(hub.broadcast(_frame(2)), timeout=0.3)
        second = time.monotonic() - started
        await asyncio.sleep(0)
        return elapsed, second, calls, hub, stalled, failing, healthy

    elapsed, second, calls, hub, stalled, failing, healthy = asyncio.run(scenario())
    assert elapsed < 0.3 + MARGIN
    assert second < 0.2
    assert [json.loads(text)["sequence"] for text in healthy.received[1:]] == [1, 2]
    assert hub.connection_count == 1
    assert (stalled.send_calls, failing.send_calls) == calls == (2, 2)
    assert stalled.send_cancelled is True
    assert len(stalled.received) == len(failing.received) == 1


def test_a_new_client_connects_while_a_broadcast_waits_on_a_stalled_client():
    async def scenario():
        stalled, healthy = FakeSocket(stall_from=1), FakeSocket()
        hub = await _hub_with(stalled, healthy, send_timeout=1.0)
        broadcast = asyncio.ensure_future(hub.broadcast(_frame(1)))
        await asyncio.sleep(0.05)
        assert not broadcast.done()
        newcomer = FakeSocket()
        started = time.monotonic()
        try:
            await asyncio.wait_for(hub.connect(newcomer), timeout=0.5)
            connected_after = time.monotonic() - started
        finally:
            if not broadcast.done():
                try:
                    await asyncio.wait_for(broadcast, timeout=1.0 + MARGIN)
                except asyncio.TimeoutError:
                    pass
        return connected_after, hub, newcomer

    connected_after, hub, newcomer = asyncio.run(scenario())
    assert connected_after < 0.2
    assert json.loads(newcomer.received[0])["type"] == "CONNECTED"
    # The broadcast had copied its targets before the newcomer joined.
    assert len(newcomer.received) == 1
    assert hub.connection_count == 2


def test_a_dropped_client_whose_close_also_stalls_is_closed_in_the_background():
    async def scenario():
        stalled = FakeSocket(stall_from=1, stall_close=True)
        healthy = FakeSocket()
        hub = await _hub_with(stalled, healthy, send_timeout=0.2, close_timeout=0.2)
        started = time.monotonic()
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.2 + MARGIN)
        returned_after = time.monotonic() - started
        await asyncio.sleep(0.05)
        close_started = list(stalled.closed)
        # The background close gives up after close_timeout.
        await asyncio.sleep(0.2 + MARGIN)
        pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        return returned_after, close_started, pending, hub

    returned_after, close_started, pending, hub = asyncio.run(scenario())
    assert returned_after < 0.2 + MARGIN
    assert close_started == [ws_hub.DROPPED_CLIENT_CLOSE_CODE] == [1011]
    assert pending == []
    assert hub.connection_count == 1


def test_a_send_that_ignores_cancellation_does_not_hold_the_broadcast():
    async def scenario():
        stubborn = FakeSocket(stall_from=1, ignore_cancel=1.2)
        healthy = FakeSocket()
        hub = await _hub_with(stubborn, healthy, send_timeout=0.2)
        started = time.monotonic()
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.2 + MARGIN)
        returned_after = time.monotonic() - started
        await asyncio.sleep(1.3)
        return returned_after, hub, healthy

    returned_after, hub, healthy = asyncio.run(scenario())
    assert returned_after < 0.2 + MARGIN
    assert len(healthy.received) == 2
    assert hub.connection_count == 1


def test_frames_reach_one_client_in_sequence_order_while_its_socket_is_paused():
    # Guard, not a fix: the hub used to serialize broadcasts under its lock,
    # so this also passes on 7170917. It keeps the order now that sends run
    # outside the lock. The fake waits for "writable" like uvicorn does when
    # the socket buffer is full, then writes.
    async def scenario():
        writable = asyncio.Event()
        received = []

        class PausedSocket(FakeSocket):
            async def send_text(self, text):
                if self.send_calls:
                    await writable.wait()
                self.send_calls += 1
                received.append(json.loads(text)["sequence"])

        hub = await _hub_with(PausedSocket(), send_timeout=1.0)
        received.clear()
        first = asyncio.ensure_future(hub.broadcast(_frame(1)))
        second = asyncio.ensure_future(hub.broadcast(_frame(2)))
        third = asyncio.ensure_future(hub.broadcast(_frame(3)))
        await asyncio.sleep(0.05)
        writable.set()
        await asyncio.wait_for(asyncio.gather(first, second, third), timeout=1.0 + MARGIN)
        return received, hub

    received, hub = asyncio.run(scenario())
    assert received == [1, 2, 3]
    assert hub.connection_count == 1
