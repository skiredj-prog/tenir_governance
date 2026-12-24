"""Deterministic simulation of a Raft cluster under faults.

The state machine, the consensus engine, the link rules, the store and the wire
format run here unchanged. The clock, the network, the disks and every random
choice are simulated from one seed: no thread, no socket, no waiting. A failing
run is repeated exactly by its seed.

    python tests/raft_simulation.py --seeds 0:1000 --jobs 4

Faults: delayed, dropped and half-closed connections, partitions, single links
that are down, paused members, killed processes, power losses (also in the
middle of a write, with torn and partly persisted tails) and failing
synchronizations. Any number of members may be down at once: safety may never
depend on how many.

Checked all along:

* committed entries never differ between members, nor over time;
* the same entry has the same result on every member, also after a restart
  from a snapshot and a log;
* the result given to a client is the one of its own command, at a position in
  the log after everything that was answered before the command was issued;
* at most one leader per term;
* what a member has told others about its log, term and vote survives a crash;
* reserved + committed <= capacity (I8);
* honest members never accuse one another of breaking the protocol.

Checked at the end, once faults stop: every member answers again, and all of
them hold the same state, which contains every acknowledged operation.
"""
from __future__ import annotations

import argparse
import collections
import errno
import functools
import heapq
import itertools
import logging
import multiprocessing
import os
import random
import tempfile
import time
import types

from tenir_governance.operations import raft_engine, raft_store
from tenir_governance.operations.raft_backend import _RaftStateMachine
from tenir_governance.operations.raft_codec import RaftProtocolError, encode_command
from tenir_governance.operations.raft_link import RaftLinkRules
from tenir_governance.operations.raft_store import SNAPSHOT_FILE, RaftStoreError

CAPACITY = {"budget-a": "100", "budget-b": "60"}


class Violation(AssertionError):
    """A property that must hold under every fault did not hold."""


class PowerLoss(BaseException):
    """The simulated machine stops in the middle of a file operation."""


# ---------------------------------------------------------------------------
# Disk
# ---------------------------------------------------------------------------

class SimDisk:
    """Files of one member, and how much of them a power loss would leave."""

    def __init__(self, rng: random.Random, directory: str, *, honest: bool = True):
        self.rng = rng
        self.directory = directory
        self.honest = honest
        self.files: dict[str, bytearray] = {}
        self.durable: dict[str, int] = {}
        self.fuse: int | None = None   # file operations left before a power loss
        self.sync_error = False        # the next synchronization fails

    def burns_out(self) -> bool:
        if self.fuse is None:
            return False
        self.fuse -= 1
        return self.fuse < 0

    def store(self, name: str, data: bytes) -> None:
        self.files[name] = bytearray(data)
        self.durable[name] = len(data)
        if name == SNAPSHOT_FILE:  # the engine looks for this one by itself
            open(os.path.join(self.directory, name), "wb").close()

    def lose_power(self) -> None:
        """Keep what was synchronized and an arbitrary part of the rest."""
        for name, content in self.files.items():
            tail = content[self.durable[name]:]
            tail = tail[:self.rng.randint(0, len(tail))]
            if tail and self.rng.random() < 0.5:
                # Blocks can reach the disk out of order: a hole, then data.
                start = self.rng.randrange(len(tail))
                size = self.rng.randint(1, len(tail) - start)
                tail[start:start + size] = bytes(size)
            content[self.durable[name]:] = tail
            self.durable[name] = len(content)


class SimFiles:
    """The file operations of the store, on a simulated disk."""

    def __init__(self, disk: SimDisk):
        self.disk = disk

    def path(self, name: str) -> str:
        return os.path.join(self.disk.directory, name)

    def exists(self, name: str) -> bool:
        return name in self.disk.files

    def read(self, name: str) -> bytes | None:
        content = self.disk.files.get(name)
        return None if content is None else bytes(content)

    def append(self, name: str, data: bytes) -> None:
        if self.disk.burns_out():
            self.disk.files[name] += data[:self.disk.rng.randint(0, len(data))]
            raise PowerLoss
        self.disk.files[name] += data

    def sync(self, name: str) -> None:
        if self.disk.burns_out():
            if self.disk.rng.random() < 0.5:
                self.disk.durable[name] = len(self.disk.files[name])
            raise PowerLoss
        if self.disk.sync_error:
            self.disk.sync_error = False
            raise OSError(errno.EIO, "simulated synchronization failure")
        if self.disk.honest:
            self.disk.durable[name] = len(self.disk.files[name])

    def truncate(self, name: str, size: int) -> None:
        if self.disk.burns_out():
            raise PowerLoss
        del self.disk.files[name][size:]
        self.disk.durable[name] = size

    def replace(self, name: str, data: bytes) -> None:
        if self.disk.burns_out():
            if self.disk.rng.random() < 0.5:
                self.disk.store(name, data)
            raise PowerLoss
        self.disk.store(name, data)

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

class Connection:
    """An ordered connection between two members.

    Each end finds out by itself, and later than the other, that it is gone.
    The first item in each direction is the greeting with the store identity.
    """

    def __init__(self, members, opened_at: float):
        self.opened_at = opened_at
        self.queues = {member.id: collections.deque() for member in members}
        self.arrival = {member.id: 0.0 for member in members}
        self.broken = False


class SimTransport(raft_engine.RaftTransport):
    """Moves frames through the simulation. The base class is the real one."""

    def __init__(self, engine, self_node, other_nodes, *, simulation, member):
        super().__init__(engine, self_node, other_nodes)
        self._rules = simulation.rules(engine, engine.store)
        self._simulation = simulation
        self._member = member
        self._store.transfer_ready = lambda node: (
            member.routes[node.id].random() >= simulation.drop_rate
        )
        self.links: dict[str, Connection] = {}

    def is_connected(self, peer: str) -> bool:
        return peer in self.links

    def transmit(self, peer: str, frame: bytes, *, droppable: bool = False) -> bool:
        connection = self.links.get(peer)
        if connection is None:
            return False
        network = self._member.routes[peer]
        if droppable and network.random() < self._simulation.drop_rate:
            return False  # as under back-pressure
        if network.random() < self._simulation.reset_rate:
            self.lose(peer)  # found out while writing, inside the engine's loop
            return False
        self._member.remember_promise()
        self._simulation.send(connection, self._self_id, peer, frame)
        return True

    def lose(self, peer: str) -> None:
        connection = self.links.pop(peer, None)
        if connection is not None:
            self._simulation.break_connection(connection)
            self.disconnected(peer)


# ---------------------------------------------------------------------------
# Members and clients
# ---------------------------------------------------------------------------

class ObservedNode(_RaftStateMachine):
    """The real state machine, reporting what it applies."""

    def __init__(self, *args, observer, **options):
        self._observer = observer
        super().__init__(*args, **options)

    def _apply(self, command, _doApply: bool = True):
        index = self.raftLastApplied + 1
        result = super()._apply(command, _doApply)
        self._observer(index, command, result)
        return result


class Member:
    def __init__(self, simulation: "Simulation", node_id: str, peers: list[str], directory: str):
        self.id = node_id
        self.rng = random.Random(f"{simulation.seed}/{node_id}")
        # The engine sends to its peers in the order of a set, which changes
        # from one process to the next. One generator per route makes that
        # order irrelevant.
        self.routes = {
            peer: random.Random(f"{simulation.seed}/{node_id}/{peer}") for peer in peers
        }
        self.disk = SimDisk(self.rng, directory, honest=simulation.honest_disks)
        self.node: ObservedNode | None = None
        self.run = 0
        self.ticket = 0
        self.paused_until = 0.0
        self.checked_commit = 0
        self.promise: tuple | None = None

    def remember_promise(self) -> None:
        """What this member has just revealed must survive any crash."""
        store = self.node.store
        self.promise = (
            store.getCurrentTerm(), store.getVotedForNodeId(),
            store.last_index, store.entry_at(store.last_index).term,
        )

    def check_promise(self) -> None:
        if self.promise is None:
            return
        term, vote, last_index, last_term = self.promise
        store = self.node.store
        if store.getCurrentTerm() < term:
            raise Violation(f"{self.id} forgot term {term} in a crash")
        if store.getCurrentTerm() == term and vote not in (None, store.getVotedForNodeId()):
            raise Violation(f"{self.id} forgot its vote of term {term} in a crash")
        entry = store.entry_at(last_index)
        if store.snapshot_index < last_index and (entry is None or entry.term != last_term):
            raise Violation(f"{self.id} forgot log entry {last_index}, which others count on")


class Request:
    """One client operation, from its invocation to its answer or its timeout."""

    def __init__(self, simulation: "Simulation", member: Member, op: str, args: dict[str, str]):
        self.simulation = simulation
        self.member = member
        self.op, self.args = op, args
        self.floor = simulation.answered_index
        self.state = "pending"
        self.on_done = None

    def resolve(self, result, reason) -> None:
        if self.state != "pending":
            return
        simulation = self.simulation
        if reason != raft_engine._ENGINE.FAIL_REASON.SUCCESS:
            self.finish("refused")
            return
        index = self.member.node.raftLastApplied + 1
        if simulation.applied.get(index) != ((self.op, self.args), result):
            raise Violation(f"{self.op} {self.args} was answered with the result of another command")
        if index <= self.floor:
            raise Violation(f"{self.op} took position {index}, before an earlier answer")
        simulation.answered_index = max(simulation.answered_index, index)
        self.finish("answered")

    def finish(self, state: str) -> None:
        if self.state == "pending":
            self.state = state
            self.simulation.stats[state] += 1
            if self.on_done is not None:
                self.on_done()


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------

class Simulation:
    """A cluster, its clients and its faults, driven by one event queue."""

    def __init__(
        self, seed: int, *, members: int = 3, rules=RaftLinkRules, honest_disks: bool = True,
        faults: bool = True, clients: int = 4,
    ):
        self.seed = seed
        self.rng = random.Random(f"{seed}/world")
        self.rules = rules
        self.honest_disks = honest_disks
        self.now = 1000.0
        self.stats = collections.Counter()
        self.applied: dict[int, tuple] = {}
        self.committed: dict[int, tuple] = {}
        self.leaders: dict[int, str] = {}
        self.answered_index = 0
        self.latency = self.rng.choice((0.005, 0.05, 0.3)) if faults else 0.005
        self.drop_rate = self.rng.choice((0.0, 0.0, 0.05)) if faults else 0.0
        self.reset_rate = self.rng.choice((0.0, 0.0, 0.002)) if faults else 0.0
        # Small limits, so that short runs compact logs, cut batches of entries
        # into several messages and transfer snapshots in several parts.
        self.compaction = self.rng.choice((4, 12, 40))
        self.batch_bytes = self.rng.choice((256, 65536))
        self.chunk_bytes = self.rng.choice((200, 65536))
        self.reservations: list[str] = []
        self._faults = faults
        self._clients = clients
        self._events: list = []
        self._order = itertools.count()
        self._blocked: dict[frozenset, float] = {}
        self._attempts: dict[tuple[str, str], Connection] = {}
        self._numbers = itertools.count(1)
        self._folder = tempfile.TemporaryDirectory(prefix="raft_sim_")
        ids = [f"10.0.0.{number}:7000" for number in range(1, members + 1)]
        self.members = {}
        for node_id in ids:
            directory = os.path.join(self._folder.name, node_id.replace(":", "_"))
            os.mkdir(directory)
            peers = [peer for peer in ids if peer != node_id]
            self.members[node_id] = Member(self, node_id, peers, directory)

    # -- running -------------------------------------------------------------

    def __enter__(self) -> "Simulation":
        self._saved = (
            raft_engine._ENGINE.monotonicTime, raft_engine._ENGINE.random, raft_store.time,
            raft_store.MAX_SNAPSHOT_CHUNK_BYTES,
        )
        raft_engine._ENGINE.monotonicTime = lambda: self.now
        raft_engine._ENGINE.random = random.Random(f"{self.seed}/engine")
        raft_store.time = types.SimpleNamespace(monotonic=lambda: self.now)
        raft_store.MAX_SNAPSHOT_CHUNK_BYTES = self.chunk_bytes
        return self

    def __exit__(self, *_exc) -> None:
        (
            raft_engine._ENGINE.monotonicTime, raft_engine._ENGINE.random, raft_store.time,
            raft_store.MAX_SNAPSHOT_CHUNK_BYTES,
        ) = self._saved
        self._folder.cleanup()

    def at(self, delay: float, action, *args) -> None:
        heapq.heappush(self._events, (self.now + delay, next(self._order), action, args))

    def advance(self, seconds: float, until=None) -> bool:
        """Run events for some simulated time, or until a condition holds."""
        end = self.now + seconds
        while self._events and self._events[0][0] <= end:
            self.now, _, action, args = heapq.heappop(self._events)
            action(*args)
            if until is not None and until():
                return True
        self.now = end
        return False

    def start(self) -> None:
        for member in self.members.values():
            self.boot(member)
        for first, second in itertools.combinations(self.members.values(), 2):
            self.at(0.0, self.keep_connected, first, second)

    def run(self, seconds: float = 40.0) -> collections.Counter:
        """Clients and faults for a while, then recovery and the final checks."""
        self.start()
        for resource_id, capacity in CAPACITY.items():
            self.at(0.5, self.ask, None, "register_resource",
                    {"resource_id": resource_id, "capacity": capacity})
        for client in range(self._clients):
            self.at(1.0 + client / 10, self.client)
        if self._faults:
            self.at(2.0, self.fault)
        self.advance(seconds)
        self.recover()
        return self.stats

    def recover(self, patience: float = 60.0) -> None:
        self._faults = False
        self._clients = 0
        self._blocked.clear()
        self.drop_rate = self.reset_rate = 0.0
        self.latency = 0.005
        for member in self.members.values():
            member.paused_until = 0.0
            member.disk.fuse = None
            member.disk.sync_error = False
            if member.node is None:
                self.boot(member)
            self.schedule_tick(member, 0.0)
        confirmed: set[str] = set()

        def confirm(member: Member) -> None:
            if member.id in confirmed:
                return
            request = self.ask(member, "read_barrier", {})
            request.on_done = lambda: (
                confirmed.add(member.id) if request.state == "answered" else None
            )
            self.at(5.0, confirm, member)

        for member in self.members.values():
            confirm(member)
        nodes = [member.node for member in self.members.values()]
        if not self.advance(patience, lambda: len(confirmed) == len(nodes)):
            raise Violation(f"only {sorted(confirmed)} answer after the faults have ended")
        self.advance(2.0)
        self._events.clear()
        final = {(node.raftLastApplied, node.encode_state(node.copy_state())) for node in nodes}
        if len(final) != 1:
            raise Violation("members hold different states after the faults have ended")
        if nodes[0].raftLastApplied < self.answered_index:
            raise Violation("an acknowledged operation is lost")

    # -- members -------------------------------------------------------------

    def boot(self, member: Member) -> None:
        member.run += 1
        size = len(member.disk.files.get(raft_store.LOG_FILE, b""))
        try:
            member.node = ObservedNode(
                member.id, [peer for peer in self.members if peer != member.id],
                cluster_id="simulation", store_dir=member.disk.directory,
                transport=functools.partial(SimTransport, simulation=self, member=member),
                files=SimFiles(member.disk), background_snapshots=False,
                engine_settings={
                    "logCompactionMinEntries": self.compaction,
                    "appendEntriesBatchSizeBytes": self.batch_bytes,
                },
                observer=self.observe_result,
            )
        except PowerLoss:
            self.crash(member, power=True)
            return
        except RaftStoreError as exc:
            raise Violation(f"{member.id} cannot start again: {exc}") from exc
        if len(member.disk.files[raft_store.LOG_FILE]) < size:
            self.stats["torn tails"] += 1
        store = member.node.store
        member.check_promise()
        for name in ("deleteEntriesFrom", "clear"):
            setattr(store, name, functools.partial(self.shorten, member, name, getattr(store, name)))
        member.checked_commit = store.snapshot_index
        self.schedule_tick(member, member.rng.random() * raft_engine.TICK_SECONDS)

    def shorten(self, member: Member, name: str, original, *args) -> None:
        """Entries of a deposed leader may go: they are no longer promised."""
        member.promise = None
        self.stats["snapshots installed" if name == "clear" else "conflicting tails cut"] += 1
        original(*args)

    def crash(self, member: Member, *, power: bool) -> None:
        if power:
            member.disk.lose_power()
        member.disk.fuse = None
        member.disk.sync_error = False
        node, member.node = member.node, None
        self.stats["power losses" if power else "killed processes"] += 1
        if node is not None:
            for connection in node.transport.links.values():
                self.break_connection(connection, notice=3.5 if power else 0.1)
        if self._faults:
            self.at(member.rng.uniform(0.1, 6.0), self.reboot, member, member.run)

    def reboot(self, member: Member, run: int) -> None:
        if member.node is None and member.run == run:
            self.boot(member)

    def schedule_tick(self, member: Member, delay: float) -> None:
        member.ticket += 1
        self.at(delay, self.tick, member, member.ticket)

    def tick(self, member: Member, ticket: int) -> None:
        if member.node is None or ticket != member.ticket:
            return
        if member.paused_until > self.now:
            self.schedule_tick(member, member.paused_until - self.now)
            return
        self.schedule_tick(member, raft_engine.TICK_SECONDS)
        self.act(member, member.node.step)

    def act(self, member: Member, action, *args) -> None:
        """Run a step of one member; decide what its errors mean."""
        faulty = member.disk.sync_error
        try:
            action(*args)
        except PowerLoss:
            self.crash(member, power=True)
            return
        except RaftStoreError as exc:
            if not faulty:
                raise Violation(f"{member.id} stopped without a disk fault: {exc}") from exc
            # After a failed synchronization the written data may be gone.
            self.crash(member, power=True)
            return
        except RaftProtocolError as exc:
            raise Violation(f"{member.id} was accused by an honest member's peer: {exc}") from exc
        self.observe(member)

    # -- network -------------------------------------------------------------

    def keep_connected(self, first: Member, second: Member) -> None:
        """The member with the greater address reconnects about once per second."""
        self.at(self.rng.uniform(0.2, 1.0), self.keep_connected, first, second)
        initiator = max(first, second, key=lambda member: member.id)
        acceptor = min(first, second, key=lambda member: member.id)
        attempt = self._attempts.get((initiator.id, acceptor.id))
        if (
            initiator.node is None or acceptor.node is None
            or max(initiator.paused_until, acceptor.paused_until) > self.now
            or acceptor.id in initiator.node.transport.links
            or self._blocked.get(frozenset((first.id, second.id)), 0.0) > self.now
            or attempt is not None and not attempt.broken and attempt.opened_at + 5.0 > self.now
        ):
            return
        connection = Connection((initiator, acceptor), self.now)
        self._attempts[initiator.id, acceptor.id] = connection
        for sender, receiver in ((initiator, acceptor), (acceptor, initiator)):
            self.send(connection, sender.id, receiver.id, (sender.node.store.store_id, sender.run))

    def send(self, connection: Connection, sender: str, receiver: str, item) -> None:
        if connection.broken:
            return
        delay = self.members[sender].routes[receiver].expovariate(1 / self.latency)
        arrival = max(connection.arrival[receiver], self.now + delay)
        connection.arrival[receiver] = arrival
        connection.queues[receiver].append(item)
        self.at(arrival - self.now, self.deliver, connection, sender, self.members[receiver],
                self.members[receiver].run)

    def deliver(self, connection: Connection, sender: str, member: Member, run: int) -> None:
        if member.run != run or member.node is None:
            return
        if member.paused_until > self.now:
            self.at(member.paused_until - self.now, self.deliver, connection, sender, member, run)
            return
        queue = connection.queues[member.id]
        if not queue:
            return  # lost when the connection broke
        item = queue.popleft()
        transport = member.node.transport
        if isinstance(item, tuple):
            self.act(member, self.greet, connection, transport, sender, item)
        elif transport.links.get(sender) is connection:
            self.stats["frames"] += 1
            self.stats["snapshot parts"] += item.startswith(b'{"data":')
            self.act(member, transport.receive, sender, item)
        if member.node is not None:
            self.schedule_tick(member, 0.0)

    def greet(self, connection: Connection, transport: SimTransport, sender: str, greeting) -> None:
        store_id, run = greeting
        if self.members[sender].run != run or connection.broken:
            return
        if not transport._store.pin_peer(sender, store_id):
            raise Violation(f"{sender} came back with another store")
        transport.lose(sender)
        transport.links[sender] = connection
        transport.connected(sender)

    def break_connection(self, connection: Connection, notice: float = 3.5) -> None:
        """Lose part of what is on the way and tell each end at its own time.

        Until an end is told it goes on receiving what was not lost, and what
        it sends goes nowhere.
        """
        if connection.broken:
            return
        connection.broken = True
        self.stats["connections lost"] += 1
        for node_id, queue in connection.queues.items():
            for _ in range(self.rng.randint(0, len(queue))):
                queue.pop()
            member = self.members[node_id]
            self.at(self.rng.uniform(0.0, notice), self.notice, connection, member, member.run)

    def notice(self, connection: Connection, member: Member, run: int) -> None:
        if member.node is None or member.run != run:
            return
        if member.paused_until > self.now:
            self.at(member.paused_until - self.now, self.notice, connection, member, run)
            return
        for peer, link in list(member.node.transport.links.items()):
            if link is connection:
                self.act(member, member.node.transport.lose, peer)

    # -- faults --------------------------------------------------------------

    def fault(self) -> None:
        if not self._faults:
            return
        self.at(self.rng.expovariate(1 / 1.5), self.fault)
        member = self.rng.choice(list(self.members.values()))
        kind = self.rng.choice((
            "reset", "reset", "partition", "partition", "link", "pause", "kill", "power",
            "fuse", "fuse", "sync",
        ))
        if kind == "partition":
            side = {node_id for node_id in self.members if self.rng.random() < 0.5} or {member.id}
            seconds = self.rng.uniform(0.5, 8.0)
            for first, second in itertools.combinations(self.members, 2):
                if (first in side) != (second in side):
                    self.block(first, second, seconds)
            self.stats["partitions"] += 1
        elif kind == "link":
            if len(self.members) > 1:
                self.block(*self.rng.sample(list(self.members), 2), self.rng.uniform(0.5, 8.0))
                self.stats["links down"] += 1
        elif member.node is None:
            return
        elif kind == "reset":
            self.cut(member.id, self.rng.choice(list(self.members)))
        elif kind == "pause":
            member.paused_until = self.now + self.rng.uniform(0.2, 6.0)
            self.stats["pauses"] += 1
        elif kind == "kill":
            self.crash(member, power=False)
        elif kind == "power":
            self.crash(member, power=True)
        elif kind == "fuse":
            member.disk.fuse = self.rng.randint(0, 25)
        elif kind == "sync":
            member.disk.sync_error = True

    def block(self, first: str, second: str, seconds: float) -> None:
        """Cut the link between two members and keep it down for some time."""
        self._blocked[frozenset((first, second))] = self.now + seconds
        self.cut(first, second)

    def cut(self, first: str, second: str) -> None:
        for one, other in ((first, second), (second, first)):
            node = self.members[one].node
            connection = node and node.transport.links.get(other)
            if connection:
                self.break_connection(connection)

    # -- clients -------------------------------------------------------------

    def ask(self, member: Member | None, op: str, args: dict[str, str]) -> Request | None:
        """Submit one operation to a member, by default any one that runs."""
        if member is None:
            running = [item for item in self.members.values() if item.node is not None]
            if not running:
                return None
            member = self.rng.choice(running)
        request = Request(self, member, op, args)
        if member.node is None:
            request.state = "refused"
            return request
        member.node._applyCommand(encode_command(op, args), request.resolve)
        self.at(5.0, request.finish, "unknown")
        return request

    def client(self) -> None:
        """One client: an operation, its answer or a timeout, a pause, again."""
        if not self._clients:
            return
        request = self.ask(None, *self.operation())
        again = functools.partial(self.at, self.rng.uniform(0.0, 0.4), self.client)
        if request is None:
            again()
        else:
            request.on_done = again

    def operation(self) -> tuple[str, dict[str, str]]:
        rng = self.rng
        if not self.reservations or rng.random() < 0.45:
            reservation_id = f"reservation-{next(self._numbers)}"
            self.reservations.append(reservation_id)
            return "reserve", {
                "key": f"key-{rng.randint(1, 200)}", "amount": str(rng.randint(1, 30)),
                "resource_id": rng.choice(list(CAPACITY)), "reservation_id": reservation_id,
            }
        op = rng.choice((
            "commit", "release", "release", "refund", "refund",
            "reconcile_commit", "reconcile_release", "read_barrier",
        ))
        if op == "read_barrier":
            return op, {}
        return op, {"reservation_id": rng.choice(self.reservations[-12:])}

    # -- properties ----------------------------------------------------------

    def observe_result(self, index: int, command, result) -> None:
        seen = self.applied.setdefault(index, ((command.op, command.args), result))
        if seen != ((command.op, command.args), result):
            raise Violation(f"entry {index} gave {seen} on one member and {command}, {result} on another")

    def observe(self, member: Member) -> None:
        node = member.node
        if node is None:
            return
        term, store = node.raftCurrentTerm, node.store
        if node._isLeader() and self.leaders.setdefault(term, member.id) != member.id:
            raise Violation(f"two leaders in term {term}: {self.leaders[term]} and {member.id}")
        for index in range(max(member.checked_commit + 1, store.first_index), node.raftCommitIndex + 1):
            entry = store.entry_at(index)
            if self.committed.setdefault(index, entry) != entry:
                raise Violation(f"committed entry {index} differs on {member.id}")
        member.checked_commit = max(member.checked_commit, node.raftCommitIndex)
        for name, record in node._resources.items():
            if record["reserved"] + record["committed"] > record["capacity"]:
                raise Violation(f"I8 does not hold for {name} on {member.id}")


class EngineAlone(RaftLinkRules):
    """The rules removed: engine messages pass as the engine would send them.

    Used to verify that the simulation detects what the rules prevent.
    """

    def _append(self, fields, deliver) -> None:
        self._reply = None
        deliver({
            "type": "append_entries", "term": fields["term"], "commit_index": fields["commit"],
            "prevLogIdx": fields["prev_index"], "prevLogTerm": fields["prev_term"],
            "entries": [(entry.payload, entry.index, entry.term) for entry in fields["entries"]],
        })

    def _append_reply(self, fields, deliver) -> None:
        deliver({
            "type": "next_node_idx", "next_node_idx": fields["next"],
            "success": fields["accepted"], "reset": not fields["accepted"],
        })


def simulate(seed: int, *, seconds: float = 40.0, **options) -> collections.Counter:
    """Run one seed. Raises Violation with the seed in the message."""
    try:
        with Simulation(seed, **options) as simulation:
            return simulation.run(seconds)
    except Violation as exc:
        raise Violation(f"seed {seed}: {exc}") from exc


def _simulate_for_campaign(seed: int, seconds: float, options: dict) -> tuple[int, dict, str | None]:
    logging.disable(logging.CRITICAL)
    try:
        return seed, dict(simulate(seed, seconds=seconds, **options)), None
    except Violation as exc:
        return seed, {}, str(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Simulate a Raft cluster under faults")
    parser.add_argument("--seeds", default="0:100", help="first:last (last excluded)")
    parser.add_argument("--seconds", type=float, default=40.0, help="simulated time under faults")
    parser.add_argument("--members", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    parser.add_argument("--without-rules", action="store_true", help="show what the link rules prevent")
    parser.add_argument("--lying-disks", action="store_true", help="synchronizations do nothing")
    arguments = parser.parse_args()
    first, last = (int(part) for part in arguments.seeds.split(":"))
    options = {"members": arguments.members, "honest_disks": not arguments.lying_disks}
    if arguments.without_rules:
        options["rules"] = EngineAlone
    started, total, failures = time.monotonic(), collections.Counter(), []
    with multiprocessing.Pool(arguments.jobs) as pool:
        work = functools.partial(_simulate_for_campaign, seconds=arguments.seconds, options=options)
        for _seed, stats, failure in pool.imap_unordered(work, range(first, last)):
            total.update(stats)
            if failure is not None:
                failures.append(failure)
                print(failure, flush=True)
    print(f"{last - first} runs, {len(failures)} violations, {time.monotonic() - started:.0f} s")
    print(", ".join(f"{name}: {count}" for name, count in sorted(total.items())))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
