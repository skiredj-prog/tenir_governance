"""
R5 WEBSOCKET: Live Kernel → VPS Streaming Hub
==============================================
Upgrades the VPS engine from a standalone browser simulation to a
live-driven topography controlled entirely by the Python kernel.

Architecture:
  [Python Kernel] → [WebSocket Hub] → [VPS Engine (Three.js)]

Protocol:
  - Server → Client: JSON frames at every kernel event
  - Client → Server: Mode transition requests, operator actions

Frame types (server → client):
  { "type": "TRAJECTORY_UPDATE",  "payload": {...} }
  { "type": "CES_STATE_CHANGE",   "payload": {...} }
  { "type": "LEDGER_APPEND",      "payload": {...} }
  { "type": "MODE_TRANSITION",    "payload": {...} }
  { "type": "SCHIZOPHRENIA_ALERT","payload": {...} }
  { "type": "TAU_BREACH",         "payload": {...} }
  { "type": "WHALE_RESONANCE",    "payload": {...} }    # La Baleine signal

Frame types (client → server):
  { "type": "REQUEST_TRANSITION", "payload": {...} }
  { "type": "OPERATOR_NOTE",      "payload": {...} }
  { "type": "PING",               "payload": {} }
"""

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Set, Dict, Any, Optional
from uuid import uuid4
import hashlib

try:
    from fastapi import WebSocket, WebSocketDisconnect, status
except ModuleNotFoundError:
    class WebSocketDisconnect(Exception):
        """Fallback used when FastAPI is not installed in the local review env."""

    class WebSocket:  # pragma: no cover - typing/runtime shim only
        pass

    class _Status:
        WS_1000_NORMAL_CLOSURE = 1000

    status = _Status()

logger = logging.getLogger("r5.websocket.hub")


# ─── FRAME BUILDER ────────────────────────────────────────────────────────────

def build_frame(
    frame_type: str,
    payload: Dict[str, Any],
    sequence: int = 0,
) -> str:
    """
    Builds a JSON WebSocket frame with metadata for ordering and integrity.
    """
    frame = {
        "frame_id": hashlib.sha256(
            f"{frame_type}{time.time_ns()}".encode()
        ).hexdigest()[:12],
        "type": frame_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "sequence": sequence,
        "payload": payload,
    }
    return json.dumps(frame)


def trajectory_frame(
    s_score: float, ds_de: float, d2s_de2: float,
    horizon: Optional[int], ces_state: str,
    operating_mode: str, membrane_decision: str,
    workflow_id: str, sequence: int,
) -> str:
    return build_frame("TRAJECTORY_UPDATE", {
        "s_score": s_score,
        "ds_de": ds_de,
        "d2s_de2": d2s_de2,
        "horizon_events": horizon,
        "ces_state": ces_state,
        "operating_mode": operating_mode,
        "membrane_decision": membrane_decision,
        "workflow_id": workflow_id,
        # VPS 3D coordinates derived from trajectory
        # Maps (s_score, ds_de) → (x, z) in 3D topography
        "vps": _derive_vps_coords(s_score, ds_de, ces_state),
    }, sequence)


def ces_state_frame(ces_state: str, cp_net_edges: list, conflicts: list, sequence: int) -> str:
    return build_frame("CES_STATE_CHANGE", {
        "ces_state": ces_state,
        "cp_net_edges": cp_net_edges,
        "conflicts": conflicts,
        "schizophrenia_detected": len(conflicts) > 0,
    }, sequence)


def ledger_frame(entry_id: str, entry_hash: str, previous_hash: str,
                 membrane_decision: str, sequence: int) -> str:
    return build_frame("LEDGER_APPEND", {
        "entry_id": entry_id,
        "entry_hash": entry_hash,
        "previous_hash": previous_hash,
        "membrane_decision": membrane_decision,
        "chain_valid": True,
    }, sequence)


def tau_breach_frame(s_score: float, tau_floor: float, sequence: int) -> str:
    return build_frame("TAU_BREACH", {
        "s_score": s_score,
        "tau_floor": tau_floor,
        "deficit": round(tau_floor - s_score, 4),
        "severity": "CRITICAL" if s_score < tau_floor * 0.7 else "WARNING",
    }, sequence)


def whale_frame(sequence: int) -> str:
    """La Baleine — deep resonance signal. Sent when system is in critical state."""
    return build_frame("WHALE_RESONANCE", {
        "frequency": "18hz17",
        "message": "Quelqu'un veille sur toi.",
        "depth": "ABYSSAL",
    }, sequence)


def _derive_vps_coords(s_score: float, ds_de: float, ces_state: str) -> Dict[str, float]:
    """
    Maps scalar kernel outputs to 3D VPS coordinate space.

    Coordinate system:
      x (lateral): ds_de (rate of change) — negative = retreating, positive = advancing
      y (vertical/height): s_score — height of the topographic surface
      z (depth): ces_state severity
      membrane_tension: visual pulsing amplitude for admissibility membrane

    Range contracts:
      x: [-5.0, 5.0]   (clamped ds_de × 20)
      y: [0.0, 5.0]    (s_score × 3)
      z: [0.0, 3.0]    (ces_state ordinal × 0.6)
    """
    ces_depth = {
        "REST": 0.0, "TENSION": 0.6, "METABOLIZING": 1.2,
        "SCHIZOPHRENIA": 2.4, "COLLAPSE": 3.0,
    }.get(ces_state, 1.2)

    x = max(-5.0, min(5.0, ds_de * 20.0))
    y = max(0.0, min(5.0, s_score * 3.0))
    z = ces_depth

    # Membrane tension: higher when s_score < 1.0 (system under stress)
    membrane_tension = max(0.0, min(1.0, 1.0 - (s_score / 1.0))) if s_score < 1.0 else 0.0

    # Color encoding: green → amber → red based on s_score
    if s_score >= 1.5:
        color = "#2dd4bf"  # teal: REST
    elif s_score >= 0.8:
        color = "#d4a845"  # amber: TENSION
    elif s_score >= 0.4:
        color = "#e07840"  # orange: METABOLIZING
    else:
        color = "#e05252"  # red: COLLAPSE

    return {
        "x": round(x, 3),
        "y": round(y, 3),
        "z": round(z, 3),
        "membrane_tension": round(membrane_tension, 3),
        "color": color,
        "particle_count": int(50 + membrane_tension * 200),  # VPS particle density
    }


# ─── CONNECTION MANAGER ───────────────────────────────────────────────────────

# A broadcast gives each client this many seconds to take a frame. A send
# waits only once the client's socket buffers are full, so this clock starts
# when a client that stopped reading has let frames pile up, not when it
# stopped reading. A client that has not taken the frame in time, or whose
# send fails, is dropped: it gets no further broadcast, handle_client stops
# acting on what it sends, and the hub closes it with code 1011 in the
# background. That close is never abandoned. On uvicorn it waits for the same
# full buffer, so the close frame is written once the client reads again;
# a client that never reads again keeps the close waiting until its
# connection is lost. Each broadcast that sends to a client while it is still
# in the hub waits for it this long, counted from its own send: the first
# broadcast after its buffers fill, and any that started during those
# seconds. Broadcasts that start after it is dropped no longer send to it.
BROADCAST_SEND_TIMEOUT_SECONDS = 2.0
# 1011: the server ends the connection because of a condition it met.
DROPPED_CLIENT_CLOSE_CODE = 1011

# What one client may send. The cockpit and the VPS page send nothing over
# the socket; PING, OPERATOR_NOTE and REQUEST_TRANSITION are small JSON
# objects. A message longer than this many characters (or bytes, for a
# binary frame) closes the connection with 1009. uvicorn has already read
# the whole message by then: its own limit (--ws-max-size, 16 MiB by
# default) is what bounds that read.
MAX_CLIENT_MESSAGE_SIZE = 4096
# Each connection's messages are counted against a budget of
# CLIENT_MESSAGE_BURST, refilled at CLIENT_MESSAGES_PER_SECOND. A connection
# that sends faster is closed with 1008.
CLIENT_MESSAGE_BURST = 10
CLIENT_MESSAGES_PER_SECOND = 2.0
# The number of connections is not bounded, so the OPERATOR_NOTE broadcasts
# have one budget for the whole hub: NOTE_BROADCAST_BURST, refilled at
# NOTE_BROADCASTS_PER_SECOND, whatever the number of connections that send
# them. A note past it is not broadcast; its sender gets an ERROR frame.
NOTE_BROADCAST_BURST = 10
NOTE_BROADCASTS_PER_SECOND = 2.0
# 1009: message too big. 1008: policy violation (here, the send rate).
MESSAGE_TOO_BIG_CLOSE_CODE = 1009
TOO_MANY_MESSAGES_CLOSE_CODE = 1008


class MessageBudget:
    """Token bucket for the messages one client sends."""

    def __init__(
        self,
        burst: int = CLIENT_MESSAGE_BURST,
        per_second: float = CLIENT_MESSAGES_PER_SECOND,
        clock=time.monotonic,
    ) -> None:
        self._burst = float(burst)
        self._per_second = per_second
        self._clock = clock
        self._tokens = float(burst)
        self._last = clock()

    def take(self) -> bool:
        """Spend one message; False when the budget is empty."""
        now = self._clock()
        self._tokens = min(self._burst, self._tokens + max(0.0, now - self._last) * self._per_second)
        self._last = now
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True


async def _send_text(ws: WebSocket, frame: str) -> None:
    await ws.send_text(frame)


async def _close(ws: WebSocket) -> None:
    await ws.close(code=DROPPED_CLIENT_CLOSE_CODE, reason="Client did not keep up")


def _retrieve_outcome(task: "asyncio.Future") -> None:
    """Mark a finished send or close as read, so asyncio does not log it."""
    if not task.cancelled():
        task.exception()


class WebSocketHub:
    """
    Manages all active WebSocket connections.
    Implements fan-out broadcasting: one kernel event → all connected clients.
    The connection set is guarded by an asyncio lock that is never held
    while a frame is sent.
    """

    def __init__(self):
        self._connections: Set[WebSocket] = set()
        # One future per client in the hub, resolved when it leaves the hub,
        # however it leaves (see connect).
        self._departures: Dict[WebSocket, "asyncio.Future"] = {}
        self._lock = asyncio.Lock()
        self._sequence = 0
        self._whale_threshold = 0.35   # s_score below which La Baleine is triggered
        self.send_timeout = BROADCAST_SEND_TIMEOUT_SECONDS
        # Shared by every connection (see NOTE_BROADCAST_BURST).
        self.note_budget = MessageBudget(burst=NOTE_BROADCAST_BURST, per_second=NOTE_BROADCASTS_PER_SECOND)
        # Background closes of dropped clients, each kept until it ends.
        self._closing: Set["asyncio.Task"] = set()

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    async def connect(self, ws: WebSocket, subprotocol: Optional[str] = None) -> "asyncio.Future":
        """Accept ``ws`` and add it to the hub.

        Returns a future resolved when ``ws`` leaves the hub. Its result is
        the task that closes ``ws`` when a broadcast dropped it, and None
        when it left otherwise (disconnect).

        If the CONNECTED frame cannot be sent (the client went away, or the
        caller was cancelled), ``ws`` is taken out of the hub before the
        error is raised again: handle_client has not reached its own
        cleanup yet, so nothing else would remove it before a broadcast
        failed on it.
        """
        await ws.accept(subprotocol=subprotocol)
        async with self._lock:
            self._connections.add(ws)
            departure = asyncio.get_running_loop().create_future()
            self._departures[ws] = departure
        logger.info(f"[R5-WS] Client connected. Total: {len(self._connections)}")
        # Send current state snapshot on connect
        try:
            await ws.send_text(build_frame("CONNECTED", {
                "connection_id": str(uuid4()),
                "active_connections": len(self._connections),
                "protocol_version": "R5.1",
            }, self._sequence))
        except BaseException:
            async with self._lock:
                self._remove(ws)
            logger.info(f"[R5-WS] Client lost before CONNECTED. Total: {len(self._connections)}")
            raise
        return departure

    def _remove(self, ws: WebSocket, closing: Optional["asyncio.Task"] = None) -> None:
        """Take ``ws`` out of the hub and resolve its departure. Hold the lock."""
        self._connections.discard(ws)
        departure = self._departures.pop(ws, None)
        if departure is not None and not departure.done():
            departure.set_result(closing)

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            self._remove(ws)
        logger.info(f"[R5-WS] Client disconnected. Total: {len(self._connections)}")

    async def broadcast(self, frame: str) -> None:
        """Fan-out: send frame to all connected clients. Remove stale connections.

        The connections are copied under the lock and the frame is sent to
        all of them at once, outside the lock. A client that has not taken
        the frame within ``send_timeout`` seconds, or whose send fails, is
        removed and closed in the background. The broadcast returns once
        every send has finished or the timeout has passed, whichever is first.
        Sends to one client start in the order the broadcasts were called.
        """
        async with self._lock:
            targets = list(self._connections)
        if not targets:
            return
        sends = {}
        for ws in targets:
            task = asyncio.ensure_future(_send_text(ws, frame))
            task.add_done_callback(_retrieve_outcome)
            sends[task] = ws
        try:
            done, pending = await asyncio.wait(set(sends), timeout=self.send_timeout)
        except BaseException:
            for task in sends:
                task.cancel()
            raise
        # asyncio.wait does not wait for a cancelled send to unwind, so a
        # send that ignores cancellation cannot hold the broadcast either.
        for task in pending:
            task.cancel()
        dead = [sends[task] for task in pending]
        dead += [sends[task] for task in done if task.cancelled() or task.exception() is not None]
        if not dead:
            return
        async with self._lock:
            # Two broadcasts can wait on the same client; only one removes it.
            removed = [ws for ws in dead if ws in self._connections]
            for ws in removed:
                self._remove(ws, self._close_in_background(ws))
        if not removed:
            return
        logger.warning(
            f"[R5-WS] Removed {len(removed)} client(s) that did not take a frame within "
            f"{self.send_timeout}s or failed. Total: {len(self._connections)}"
        )

    def _close_in_background(self, ws: WebSocket) -> "asyncio.Task":
        task = asyncio.ensure_future(self._close_dropped(ws))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        return task

    async def _close_dropped(self, ws: WebSocket) -> None:
        """Close a removed client with code 1011. The close is not abandoned.

        On uvicorn's default WebSocket implementation (websockets-sansio) a
        close waits, like a send, until the client's buffers drain. A client
        that reads again gets its pending frames and then the close frame,
        and uvicorn ends the connection when the client answers or after its
        own close timeout. Cancelling this close would mean no close frame is
        ever written and the client stays connected, unserved. If the client
        never reads again, the close ends when the connection is lost
        (uvicorn then wakes the send and it fails), so this task lives no
        longer than the connection.
        """
        try:
            await _close(ws)
        except Exception as exc:
            # The connection was lost, or uvicorn already closed it (for
            # example after a keepalive timeout).
            logger.debug(f"[R5-WS] Close of a dropped client ended: {exc!r}")

    async def send_to(self, ws: WebSocket, frame: str) -> None:
        """Send frame to a specific client."""
        try:
            await ws.send_text(frame)
        except Exception as e:
            logger.debug(f"[R5-WS] send_to failed: {e}")
            await self.disconnect(ws)

    def next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    # ── Kernel event broadcasts ────────────────────────────────────────────────

    async def broadcast_trajectory(
        self, s_score: float, ds_de: float, d2s_de2: float,
        horizon: Optional[int], ces_state: str, operating_mode: str,
        membrane_decision: str, workflow_id: str,
    ) -> None:
        seq = self.next_sequence()
        frame = trajectory_frame(
            s_score, ds_de, d2s_de2, horizon,
            ces_state, operating_mode, membrane_decision, workflow_id, seq,
        )
        await self.broadcast(frame)

        # Trigger TAU breach alert
        if s_score < 0.42:
            await asyncio.sleep(0.05)
            await self.broadcast(tau_breach_frame(s_score, 0.42, self.next_sequence()))

        # Trigger La Baleine if critically low
        if s_score < self._whale_threshold:
            await asyncio.sleep(0.1)
            await self.broadcast(whale_frame(self.next_sequence()))

    async def broadcast_ces_change(
        self, ces_state: str, cp_net_edges: list, conflicts: list
    ) -> None:
        frame = ces_state_frame(ces_state, cp_net_edges, conflicts, self.next_sequence())
        await self.broadcast(frame)
        if conflicts:
            schiz_frame = build_frame("SCHIZOPHRENIA_ALERT", {
                "conflict_count": len(conflicts),
                "conflicts": conflicts,
            }, self.next_sequence())
            await self.broadcast(schiz_frame)

    async def broadcast_ledger_append(
        self, entry_id: str, entry_hash: str, previous_hash: str, membrane_decision: str
    ) -> None:
        frame = ledger_frame(entry_id, entry_hash, previous_hash, membrane_decision, self.next_sequence())
        await self.broadcast(frame)

    async def broadcast_mode_transition(
        self, from_mode: str, to_mode: str, operator_id: str, transition_id: str
    ) -> None:
        frame = build_frame("MODE_TRANSITION", {
            "from_mode": from_mode,
            "to_mode": to_mode,
            "operator_id": operator_id,
            "transition_id": transition_id,
        }, self.next_sequence())
        await self.broadcast(frame)


# ─── WEBSOCKET ENDPOINT HANDLER ───────────────────────────────────────────────

async def _next_message(ws: WebSocket, departure: "asyncio.Future") -> Optional[Dict[str, Any]]:
    """The next ASGI message from ``ws``, or None once ``ws`` has left the hub.

    The wait ends as soon as the hub drops the client, even if the client
    sends nothing more. A message that arrives at the same moment is
    discarded: a client that is no longer in the hub is not served.
    """
    if departure.done():
        return None
    receiving = asyncio.ensure_future(ws.receive())
    try:
        await asyncio.wait({receiving, departure}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        receiving.cancel()
        receiving.add_done_callback(_retrieve_outcome)
        raise
    if departure.done():
        receiving.cancel()
        receiving.add_done_callback(_retrieve_outcome)
        return None
    return receiving.result()


async def handle_client(
    ws: WebSocket, hub: "WebSocketHub", subprotocol: Optional[str] = None
) -> None:
    """
    Handles the lifecycle of a single WebSocket client connection.
    Attach to FastAPI with: @app.websocket("/ws/vps")

    Once the client is no longer in the hub (a broadcast dropped it, or a
    reply to it failed), nothing it sends is handled: no OPERATOR_NOTE is
    broadcast, no PING is answered, and the loop ends.

    A message over MAX_CLIENT_MESSAGE_SIZE, or one past the client's
    MessageBudget, is not handled: the client leaves the hub and is closed
    with 1009 or 1008.
    """
    departure = await hub.connect(ws, subprotocol=subprotocol)
    budget = MessageBudget()
    refusal: Optional[tuple] = None
    try:
        while True:
            message = await _next_message(ws, departure)
            if message is None:
                break
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(message.get("code", 1000))
            if not budget.take():
                refusal = (TOO_MANY_MESSAGES_CLOSE_CODE, "Too many messages")
                break
            raw = message.get("text")
            size = len(raw) if raw is not None else len(message.get("bytes") or b"")
            if size > MAX_CLIENT_MESSAGE_SIZE:
                refusal = (MESSAGE_TOO_BIG_CLOSE_CODE, "Message too big")
                break
            # Client input never raises out of this loop: a binary frame,
            # invalid or too deeply nested JSON, or a frame that is not an
            # object is answered with ERROR and the socket stays open.
            if raw is None:
                await hub.send_to(ws, build_frame("ERROR", {"detail": "Expected a text frame"}, 0))
                continue
            try:
                msg = json.loads(raw)
            except (json.JSONDecodeError, RecursionError):
                await hub.send_to(ws, build_frame("ERROR", {"detail": "Invalid JSON"}, 0))
                continue
            if not isinstance(msg, dict):
                await hub.send_to(ws, build_frame("ERROR", {"detail": "Expected a JSON object"}, 0))
                continue

            msg_type = msg.get("type", "")
            payload = msg.get("payload", {})

            if msg_type == "PING":
                await hub.send_to(ws, build_frame("PONG", {"ts": time.time()}, 0))

            elif msg_type == "REQUEST_TRANSITION":
                # Client requests mode transition — validated by the API layer
                # Here we just ACK receipt; the API endpoint handles authorization
                await hub.send_to(ws, build_frame("TRANSITION_QUEUED", {
                    "detail": "Transition request received. POST to /api/v1/transition to authorize."
                }, 0))

            elif msg_type == "OPERATOR_NOTE":
                if not isinstance(payload, dict):
                    await hub.send_to(ws, build_frame("ERROR", {"detail": "OPERATOR_NOTE needs an object payload"}, 0))
                    continue
                note = payload.get("note", "")
                author = payload.get("operator_id", "anonymous")
                if not isinstance(author, str) or not author:
                    author = "anonymous"
                if isinstance(note, str) and note:
                    if not hub.note_budget.take():
                        await hub.send_to(ws, build_frame("ERROR", {
                            "detail": "Too many operator notes from all clients; this one was not broadcast."
                        }, 0))
                        continue
                    # "from" is what the client declared, not a verified identity.
                    await hub.broadcast(build_frame("OPERATOR_NOTE_BROADCAST", {
                        "note": note[:500],
                        "from": author[:128],
                    }, hub.next_sequence()))

            else:
                await hub.send_to(ws, build_frame("ERROR", {
                    "detail": f"Unknown message type: {msg_type!r}"
                }, 0))

    except WebSocketDisconnect:
        pass
    finally:
        await hub.disconnect(ws)
    closing = departure.result()
    if closing is not None:
        # The hub dropped this client and its close may still wait for the
        # client to read again. uvicorn ends the connection as soon as this
        # handler returns, before that close frame is written, so return
        # only once the close has ended.
        await asyncio.wait({closing})
    elif refusal is not None:
        # Out of the hub first, so no broadcast waits on this client while
        # the close waits, like any close, for a client that stopped reading.
        try:
            await ws.close(code=refusal[0], reason=refusal[1])
        except Exception as exc:
            logger.debug(f"[R5-WS] Close of a refused client ended: {exc!r}")
        logger.info(f"[R5-WS] Client closed: {refusal[1]}.")


# ─── SINGLETON ────────────────────────────────────────────────────────────────

_hub: Optional[WebSocketHub] = None


def get_hub() -> WebSocketHub:
    global _hub
    if _hub is None:
        _hub = WebSocketHub()
    return _hub
