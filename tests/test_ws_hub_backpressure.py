"""A WebSocket client that stops reading must not stall the hub.

The hub used to hold its lock while it sent a frame to every client in
turn. One client that stopped reading blocked that send, every later
broadcast (so /api/v1/adjudicate and /api/v1/transition, which await a
broadcast) and every new connection. These tests drive the hub with fake
sockets: one whose send never returns, one whose send fails, one that models
uvicorn's socket for a client that stops reading (BufferedSocket), and
healthy ones. They need no server and no network.

The behaviour on a real uvicorn server is not run here: a manual script with
a raw client that stops reading shows it (see the CHANGELOG).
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
    from r5_websocket.hub.ws_hub import WebSocketHub, build_frame, handle_client
finally:
    sys.path.remove(str(R5_ROOT))

# Room for the event loop on a slow CI runner, on top of the send timeout.
MARGIN = 0.75


class FakeSocket:
    """Records frames. ``stall_from`` and ``fail_from`` count sends, from 0."""

    def __init__(self, stall_from=None, fail_from=None, ignore_cancel=0.0):
        self.stall_from = stall_from
        self.fail_from = fail_from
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


class BufferedSocket(FakeSocket):
    """uvicorn's socket (websockets-sansio) for a client that stops reading.

    After ``pause()`` the socket buffers are full: every send, and the close,
    waits until the client reads again (``resume()``), as uvicorn's send
    awaits its ``writable`` event before it writes anything. So a close that
    is cancelled while it waits writes no close frame. ``lose()`` is the
    connection going away: uvicorn sets ``writable``, the waiting send or
    close fails, and ``receive`` returns a disconnect.
    """

    def __init__(self):
        super().__init__()
        self.writable = asyncio.Event()
        self.writable.set()
        self.lost = False
        self.close_written = []
        self.close_cancelled = False
        self.inbox = asyncio.Queue()
        self.receive_calls = 0
        self.receive_cancelled = False

    def pause(self):
        self.writable.clear()

    def resume(self):
        self.writable.set()

    def lose(self):
        self.lost = True
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": 1006})
        self.writable.set()

    async def send_text(self, text):
        self.send_calls += 1
        await self.writable.wait()
        if self.lost:
            raise ConnectionResetError("peer went away")
        self.received.append(text)

    async def close(self, code=1000, reason=None):
        self.closed.append(code)
        try:
            await self.writable.wait()
        except asyncio.CancelledError:
            self.close_cancelled = True
            raise
        if self.lost:
            raise ConnectionResetError("peer went away")
        self.close_written.append(code)

    async def receive(self):
        self.receive_calls += 1
        try:
            return await self.inbox.get()
        except asyncio.CancelledError:
            self.receive_cancelled = True
            raise


def _text(frame):
    return {"type": "websocket.receive", "text": json.dumps(frame)}


def _types(socket):
    return [json.loads(text)["type"] for text in socket.received]


def _other_tasks():
    return [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]


def _frame(sequence):
    return build_frame("TEST", {"n": sequence}, sequence)


# 6154fe8 abandoned the close of a dropped client after hub.close_timeout
# seconds. The hub no longer has that attribute; the cases that check the
# close is not abandoned still set it short, so that they fail on 6154fe8
# instead of waiting out its 2 second default.
OLD_CLOSE_TIMEOUT = 0.2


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


def test_a_dropped_client_whose_close_also_stalls_gets_it_once_it_reads_again():
    # On uvicorn the close waits for the same full buffer as the frames. The
    # hub used to cancel it after 2 seconds, so a client that read again
    # later never got a close frame and stayed connected with no frames.
    async def scenario():
        stalled, healthy = BufferedSocket(), FakeSocket()
        hub = await _hub_with(stalled, healthy, send_timeout=0.2, close_timeout=OLD_CLOSE_TIMEOUT)
        stalled.pause()
        started = time.monotonic()
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.2 + MARGIN)
        returned_after = time.monotonic() - started
        await asyncio.sleep(OLD_CLOSE_TIMEOUT + 0.4)
        waiting = (list(stalled.closed), stalled.close_cancelled, len(hub._closing))
        stalled.resume()  # the client reads again, long after the drop
        await asyncio.sleep(0.05)
        return returned_after, waiting, stalled, hub, _other_tasks()

    returned_after, waiting, stalled, hub, pending = asyncio.run(scenario())
    assert returned_after < 0.2 + MARGIN
    assert waiting == ([ws_hub.DROPPED_CLIENT_CLOSE_CODE], False, 1)
    assert ws_hub.DROPPED_CLIENT_CLOSE_CODE == 1011
    assert stalled.close_written == [1011]
    assert hub._closing == set()
    assert pending == []
    assert hub.connection_count == 1


def test_the_close_of_a_client_that_never_reads_again_ends_with_its_connection():
    # Guard: 6154fe8 cancelled the close, so nothing was left over there
    # either. The close is no longer cancelled; this checks that it, and the
    # client's handler, end when the connection does, and hold nobody else.
    async def scenario():
        stalled, healthy = BufferedSocket(), FakeSocket()
        hub = await _hub_with(healthy, send_timeout=0.2)
        handler = asyncio.ensure_future(handle_client(stalled, hub))
        while hub.connection_count < 2:
            await asyncio.sleep(0.01)
        stalled.pause()
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.2 + MARGIN)
        started = time.monotonic()
        await asyncio.wait_for(hub.broadcast(_frame(2)), timeout=0.2)
        second = time.monotonic() - started
        await asyncio.sleep(0.3)
        stalled.lose()  # the client goes away without reading again
        await asyncio.wait_for(handler, timeout=MARGIN)
        await asyncio.sleep(0.05)
        return second, stalled, healthy, hub, _other_tasks()

    second, stalled, healthy, hub, pending = asyncio.run(scenario())
    assert second < 0.1
    assert _types(healthy) == ["CONNECTED", "TEST", "TEST"]
    assert stalled.closed == [1011] and stalled.close_written == []
    assert hub._closing == set()
    assert pending == []
    assert hub.connection_count == 1


def test_a_dropped_client_is_no_longer_handled():
    # A dropped client used to stay in its receive loop: what it sent after
    # the drop was still handled, and its OPERATOR_NOTE reached every client.
    async def scenario():
        dropped, healthy = BufferedSocket(), FakeSocket()
        hub = await _hub_with(healthy, send_timeout=0.2, close_timeout=OLD_CLOSE_TIMEOUT)
        handler = asyncio.ensure_future(handle_client(dropped, hub))
        while hub.connection_count < 2:
            await asyncio.sleep(0.01)
        dropped.pause()
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.2 + MARGIN)
        # A note that arrives as the client is dropped, then a PING after it.
        dropped.inbox.put_nowait(_text({"type": "OPERATOR_NOTE", "payload": {"note": "after the drop"}}))
        await asyncio.sleep(0.05)
        dropped.inbox.put_nowait(_text({"type": "PING", "payload": {}}))
        await asyncio.sleep(0.2)
        unread = []
        while not dropped.inbox.empty():
            unread.append(json.loads(dropped.inbox.get_nowait()["text"])["type"])
        dropped.resume()
        returned = True
        try:
            await asyncio.wait_for(handler, timeout=MARGIN)
        except asyncio.TimeoutError:
            returned = False
        return unread, returned, dropped, healthy, hub

    unread, returned, dropped, healthy, hub = asyncio.run(scenario())
    assert _types(healthy) == ["CONNECTED", "TEST"]
    assert "PONG" not in _types(dropped)
    # The receive that was already waiting may take the note before the
    # handler sees the drop (it does on Python 3.13, not on 3.11); the note
    # is then discarded. The next case makes that path deterministic.
    # No receive starts after the drop, so the PING stays unread.
    assert unread in (["OPERATOR_NOTE", "PING"], ["PING"])
    assert dropped.receive_calls == 1
    assert returned is True and dropped.close_written == [1011]
    assert hub.connection_count == 1


class NoteBeforeDropSocket(BufferedSocket):
    """A client whose note is already in its inbox when the hub drops it.

    Once ``fail_sends`` is set, a send puts ``note`` in the inbox and then
    fails. The receive that the handler is waiting on takes the note, and
    the broadcast whose send failed removes the client and resolves its
    departure, both before the handler wakes up. So the handler finds a
    message and the drop together, on every Python version.
    """

    def __init__(self, note):
        super().__init__()
        self.note = note
        self.fail_sends = False

    async def send_text(self, text):
        if not self.fail_sends:
            await super().send_text(text)
            return
        self.send_calls += 1
        self.inbox.put_nowait(self.note)
        raise ConnectionResetError("peer went away")


def test_a_note_already_received_when_its_client_is_dropped_is_discarded():
    # In the previous case, whether the waiting receive takes the note
    # depends on the Python version, so on 3.11 a handler that served a note
    # it found together with the drop went unnoticed. Here the receive has
    # always taken it.
    async def scenario():
        note = _text({"type": "OPERATOR_NOTE", "payload": {"note": "as the drop happens"}})
        dropped, healthy = NoteBeforeDropSocket(note), FakeSocket()
        hub = await _hub_with(healthy, send_timeout=0.2)
        handler = asyncio.ensure_future(handle_client(dropped, hub))
        while hub.connection_count < 2:
            await asyncio.sleep(0.01)
        dropped.fail_sends = True
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.2 + MARGIN)
        returned = True
        try:
            await asyncio.wait_for(handler, timeout=MARGIN)
        except asyncio.TimeoutError:
            returned = False
        await asyncio.sleep(0.05)
        return returned, dropped, healthy, hub, _other_tasks()

    returned, dropped, healthy, hub, pending = asyncio.run(scenario())
    # The receive took the note: it is not left in the inbox, and the
    # receive was not cancelled before it could take it.
    assert dropped.inbox.empty()
    assert dropped.receive_calls == 1 and dropped.receive_cancelled is False
    # The handler discarded it: no client got the note.
    assert _types(healthy) == ["CONNECTED", "TEST"]
    assert returned is True and dropped.close_written == [1011]
    assert hub.connection_count == 1
    assert pending == []


def test_a_client_lost_before_its_connected_frame_leaves_the_hub():
    # connect() adds a client to the hub before it sends CONNECTED, and
    # handle_client's cleanup does not cover that send. A client whose
    # CONNECTED send failed, or whose connect was cancelled during it, used
    # to stay in the hub with its departure until a later broadcast failed
    # on it.
    async def scenario():
        healthy = FakeSocket()
        hub = await _hub_with(healthy, send_timeout=0.2)
        lost = FakeSocket(fail_from=0)
        raised = None
        try:
            await handle_client(lost, hub)
        except ConnectionResetError as exc:
            raised = exc
        after_failure = (hub.connection_count, len(hub._departures))
        stalled = FakeSocket(stall_from=0)
        connecting = asyncio.ensure_future(hub.connect(stalled))
        await asyncio.sleep(0.05)
        connecting.cancel()
        try:
            await connecting
        except asyncio.CancelledError:
            pass
        after_cancel = (hub.connection_count, len(hub._departures))
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.2 + MARGIN)
        return raised, after_failure, after_cancel, lost, stalled, healthy, hub

    raised, after_failure, after_cancel, lost, stalled, healthy, hub = asyncio.run(scenario())
    assert isinstance(raised, ConnectionResetError)
    assert after_failure == (1, 1)
    assert after_cancel == (1, 1)
    assert stalled.send_cancelled is True
    # The broadcast sent nothing to either of them.
    assert (lost.send_calls, stalled.send_calls) == (1, 1)
    assert _types(healthy) == ["CONNECTED", "TEST"]
    assert hub._closing == set()
    assert hub.connection_count == 1


def test_the_handler_of_a_dropped_client_returns_once_its_close_is_written():
    # The handler leaves its receive loop at once, although the client sends
    # nothing, but returns only after the close: uvicorn ends the connection
    # when the handler returns, which would drop a close frame still waiting.
    async def scenario():
        dropped, healthy = BufferedSocket(), FakeSocket()
        hub = await _hub_with(healthy, send_timeout=0.2, close_timeout=OLD_CLOSE_TIMEOUT)
        handler = asyncio.ensure_future(handle_client(dropped, hub))
        while hub.connection_count < 2:
            await asyncio.sleep(0.01)
        dropped.pause()
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=0.2 + MARGIN)
        await asyncio.sleep(OLD_CLOSE_TIMEOUT + 0.4)
        before = (dropped.receive_cancelled, handler.done())
        dropped.resume()
        returned = True
        try:
            await asyncio.wait_for(handler, timeout=MARGIN)
        except asyncio.TimeoutError:
            returned = False
        return before, returned, dropped, hub

    before, returned, dropped, hub = asyncio.run(scenario())
    assert before == (True, False)
    assert returned is True
    assert dropped.close_written == [1011]
    assert hub._closing == set()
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


# ─── Round 7: what one client may send ───────────────────────────────────────


def test_the_message_budget_allows_a_burst_then_refills_at_its_rate():
    now = [100.0]
    budget = ws_hub.MessageBudget(burst=3, per_second=2.0, clock=lambda: now[0])
    assert [budget.take() for _ in range(4)] == [True, True, True, False]
    now[0] += 0.5  # one message's worth
    assert [budget.take(), budget.take()] == [True, False]
    now[0] += 60.0  # never more than the burst
    assert [budget.take() for _ in range(4)] == [True, True, True, False]
    now[0] -= 10.0  # a clock that goes back gives nothing
    assert budget.take() is False


async def _until(condition, timeout=5.0):
    """Wait for ``condition()``; fail after ``timeout`` seconds instead of hanging."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.01)


def _no_refill(monkeypatch):
    real = ws_hub.MessageBudget

    def frozen(burst=ws_hub.CLIENT_MESSAGE_BURST, per_second=None, clock=time.monotonic):
        return real(burst=burst, per_second=0.0, clock=clock)

    monkeypatch.setattr(ws_hub, "MessageBudget", frozen)


def test_a_client_past_its_budget_leaves_the_hub_before_its_close_waits(monkeypatch):
    _no_refill(monkeypatch)

    async def scenario():
        sender, healthy = BufferedSocket(), FakeSocket()
        hub = await _hub_with(healthy)
        handler = asyncio.ensure_future(handle_client(sender, hub))
        await _until(lambda: hub.connection_count == 2)
        for _ in range(ws_hub.CLIENT_MESSAGE_BURST):
            sender.inbox.put_nowait(_text({"type": "PING", "payload": {}}))
        await _until(lambda: _types(sender).count("PONG") == ws_hub.CLIENT_MESSAGE_BURST)
        # The client stops reading, then sends one message too many.
        sender.pause()
        sender.inbox.put_nowait(_text({"type": "PING", "payload": {}}))
        await _until(lambda: bool(sender.closed))
        in_hub_while_close_waits = hub.connection_count
        await asyncio.wait_for(hub.broadcast(_frame(1)), timeout=MARGIN)
        sender.resume()
        await asyncio.wait_for(handler, timeout=MARGIN)
        return in_hub_while_close_waits, sender, healthy, hub

    in_hub, sender, healthy, hub = asyncio.run(scenario())
    assert in_hub == 1
    assert sender.close_written == [ws_hub.TOO_MANY_MESSAGES_CLOSE_CODE] == [1008]
    assert _types(sender).count("PONG") == ws_hub.CLIENT_MESSAGE_BURST
    assert _types(healthy) == ["CONNECTED", "TEST"]
    assert hub.connection_count == 1


def test_a_flood_of_notes_reaches_other_clients_at_most_burst_times(monkeypatch):
    _no_refill(monkeypatch)

    async def scenario():
        sender, healthy = BufferedSocket(), FakeSocket()
        hub = await _hub_with(healthy)
        handler = asyncio.ensure_future(handle_client(sender, hub))
        while hub.connection_count < 2:
            await asyncio.sleep(0.01)
        for n in range(5 * ws_hub.CLIENT_MESSAGE_BURST):
            sender.inbox.put_nowait(_text({"type": "OPERATOR_NOTE", "payload": {"note": f"n{n}"}}))
        await asyncio.wait_for(handler, timeout=MARGIN)
        return sender, healthy, hub

    sender, healthy, hub = asyncio.run(scenario())
    notes = _types(healthy).count("OPERATOR_NOTE_BROADCAST")
    assert notes == ws_hub.CLIENT_MESSAGE_BURST
    assert sender.close_written == [1008]
    assert hub.connection_count == 1


def test_a_message_over_the_size_limit_closes_its_client_with_1009():
    limit = ws_hub.MAX_CLIENT_MESSAGE_SIZE

    async def scenario():
        sender, healthy = BufferedSocket(), FakeSocket()
        hub = await _hub_with(healthy)
        handler = asyncio.ensure_future(handle_client(sender, hub))
        while hub.connection_count < 2:
            await asyncio.sleep(0.01)
        sender.inbox.put_nowait({"type": "websocket.receive", "text": " " * (limit - 2) + "{}"})
        sender.inbox.put_nowait({"type": "websocket.receive", "bytes": b"\x00" * (limit + 1)})
        await asyncio.wait_for(handler, timeout=MARGIN)
        return sender, hub

    sender, hub = asyncio.run(scenario())
    # The message at the limit is handled (an object with no type), the
    # binary one over it is not.
    assert _types(sender) == ["CONNECTED", "ERROR"]
    assert sender.close_written == [ws_hub.MESSAGE_TOO_BIG_CLOSE_CODE] == [1009]
    assert hub.connection_count == 1


def test_notes_from_many_connections_share_one_broadcast_budget():
    # Each connection stays within its own budget; together they used to set
    # the rate of the broadcasts every client receives.
    async def scenario():
        observer = FakeSocket()
        hub = await _hub_with(observer)
        hub.note_budget = ws_hub.MessageBudget(burst=ws_hub.NOTE_BROADCAST_BURST, per_second=0.0)
        senders = [BufferedSocket() for _ in range(5)]
        handlers = [asyncio.ensure_future(handle_client(sender, hub)) for sender in senders]
        await _until(lambda: hub.connection_count == 1 + len(senders))
        for n, sender in enumerate(senders):
            for k in range(ws_hub.CLIENT_MESSAGE_BURST - 1):
                sender.inbox.put_nowait(_text({"type": "OPERATOR_NOTE", "payload": {"note": f"{n}.{k}"}}))
        total = len(senders) * (ws_hub.CLIENT_MESSAGE_BURST - 1)
        await _until(
            lambda: sum(_types(s).count("ERROR") for s in senders)
            + _types(observer).count("OPERATOR_NOTE_BROADCAST") == total
        )
        for sender in senders:
            sender.lose()
        await asyncio.wait_for(asyncio.gather(*handlers), timeout=MARGIN)
        return observer, senders, total

    observer, senders, total = asyncio.run(scenario())
    assert _types(observer).count("OPERATOR_NOTE_BROADCAST") == ws_hub.NOTE_BROADCAST_BURST
    refused = sum(_types(s).count("ERROR") for s in senders)
    assert refused == total - ws_hub.NOTE_BROADCAST_BURST
    # Below its own budget, no sender was closed.
    assert all(s.close_written == [] for s in senders)
